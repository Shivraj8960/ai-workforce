"""Emails about finished work and about work that waits for the customer.

The change of the work and the note to tell it are stored in one transaction, so a restart
loses no email. An email names the work, and never contains results or requests.
"""

import json
import os
import time

import mailer
from database.identity import event


PATIENCE = 120  # Seconds to decide in the app before an email asks for it.
LONG_TASK = 120  # A single task runs while its page is open. Only a long one is worth an email.
DISTANCE = 300  # Between two emails to one customer. Later news share the next email.
DAILY = 20  # Emails to one customer in 24 hours.
RETRIES = (60, 300, 1800, 7200, 28800)
LEASE = 600
KEPT = 7 * 86400
ROUND = 20  # Emails in one call of deliver().


def configured():
    return all(os.getenv(name) for name in ("NEX_SMTP_HOST", "NEX_SMTP_FROM", "NEX_PUBLIC_ORIGIN"))


def _wanted(conn, owner):
    row = conn.execute("SELECT work_updates FROM email_settings WHERE owner_id=?", (owner,)).fetchone()
    return row is None or bool(row["work_updates"])


def _address(conn, owner):
    """A confirmed address only. Otherwise a stranger could read about the customer's work."""
    row = conn.execute("""
        SELECT email FROM customers
        WHERE id=? AND is_active=1 AND deleted_at IS NULL AND email_verified_at IS NOT NULL
    """, (owner,)).fetchone()
    return row["email"] if row else None


def status(conn, owner):
    return {"work_updates": _wanted(conn, owner), "available": configured() and _address(conn, owner) is not None}


def choose(conn, owner, wanted):
    conn.execute("""
        INSERT INTO email_settings(owner_id,work_updates) VALUES (?,?)
        ON CONFLICT(owner_id) DO UPDATE SET work_updates=excluded.work_updates,updated_at=unixepoch()
    """, (owner, int(wanted)))


def add(conn, owner, kind, subject_id, *, delay=0):
    """Call this in the transaction that changes the work."""
    if configured() and _wanted(conn, owner) and _address(conn, owner):
        conn.execute("""
            INSERT INTO email_updates(owner_id,kind,subject_id,due_at) VALUES (?,?,?,unixepoch()+?)
            ON CONFLICT(owner_id,kind,subject_id) WHERE state='waiting' DO UPDATE SET due_at=excluded.due_at
        """, (owner, kind, subject_id, delay))


# What an email says.

def _line(text, limit):
    """Customers write these names. In an email each one stays on its line."""
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _count(number, one, many):
    return f"{number} {one if number == 1 else many}"


def _workflow(conn, owner, key):
    row = conn.execute("SELECT objective,status,analysis_json FROM workflows WHERE owner_id=? AND id=?",
                       (owner, key)).fetchone()
    if not row:
        return None
    if row["status"] in ("draft", "needs_clarification"):
        automation = json.loads(row["analysis_json"]).get("automation")
        return automation and ("Waits for you", row["objective"], [
            f"The automation “{_line(automation['name'], 100)}” made a plan. It starts after your approval."], "approvals")
    if row["status"] not in ("queued", "running", "completed", "failed"):
        return None
    requests = conn.execute("""
        SELECT count(*) FROM app_actions
        WHERE owner_id=? AND workflow_id=? AND status='pending' AND expires_at>=unixepoch()
    """, (owner, key)).fetchone()[0]
    steps = conn.execute("""
        SELECT count(*) FROM computer_proposals p JOIN tasks t ON t.owner_id=p.owner_id AND t.id=p.task_id
        WHERE p.owner_id=? AND p.workflow_id=? AND p.status='waiting' AND t.status='pending'
          AND t.control='active' AND t.approval_status='awaiting_approval'
    """, (owner, key)).fetchone()[0]
    asks = [f"{text} for your approval." for number, text in (
        (requests, _count(requests, "request to a connected app waits", "requests to connected apps wait")),
        (steps, _count(steps, "list of steps for your computer waits", "lists of steps for your computer wait")),
    ) if number]
    page = "approvals" if asks else "work"
    if row["status"] == "completed":
        files = conn.execute("SELECT count(*) FROM workflow_deliverables WHERE owner_id=? AND workflow_id=? AND accepted=1",
                             (owner, key)).fetchone()[0]
        ready = [_count(files, "file is ready.", "files are ready.")] if files else []
        return "Finished", row["objective"], ready + asks, page
    if row["status"] == "failed":
        return "Not finished", row["objective"], ["Something went wrong. NEX AI shows what happened.", *asks], page
    return ("Waits for you", row["objective"], asks, page) if asks else None


def _task(conn, owner, key):
    row = conn.execute("SELECT title,status FROM tasks WHERE owner_id=? AND id=?", (owner, key)).fetchone()
    if not row or row["status"] not in ("completed", "failed"):
        return None
    if row["status"] == "completed":
        return "Finished", row["title"], [], "work"
    return "Not finished", row["title"], ["Something went wrong. NEX AI shows what happened."], "work"


def _automation(conn, owner, key):
    row = conn.execute("""
        SELECT name,paused_reason FROM automations
        WHERE owner_id=? AND id=? AND enabled=0 AND paused_reason IS NOT NULL
    """, (owner, key)).fetchone()
    return row and ("Paused", row["name"], [_line(row["paused_reason"], 300)], "automations")


_DESCRIBE = {"workflow": _workflow, "task": _task, "automation": _automation}


def _write(items):
    origin = mailer.trusted_origin(os.environ["NEX_PUBLIC_ORIGIN"])
    pages = [page for *_, page in items]
    page = next((name for name in ("approvals", "automations") if name in pages), "work")
    subject = (f"{items[0][0]}: {_line(items[0][1], 80)}" if len(items) == 1
               else f"NEX AI: {len(items)} updates on your work")
    paragraphs = ["\n".join([f"{label}: {_line(title, 150)}", *details]) for label, title, details, _ in items]
    return subject, "\n\n".join([
        *paragraphs, f"Open NEX AI:\n{origin}/#open={page}",
        "You get this email because emails about your work are turned on.\n"
        "You can turn them off in NEX AI under Account."])


# Sending. SMTP is slow, so it never runs inside a transaction.

def _claim(conn):
    """The next customer with news, as (owner, IDs of the news, address, subject, text)."""
    # The server stopped in the middle. The email may have been sent, and one too many is better than none.
    for row in conn.execute("SELECT id FROM email_updates WHERE state='sending' AND due_at<=unixepoch()").fetchall():
        _return(conn, [row["id"]], 0)
    while row := conn.execute("""
        SELECT u.owner_id FROM email_updates u WHERE u.state='waiting' AND u.due_at<=unixepoch()
          AND NOT EXISTS (SELECT 1 FROM email_updates s
                          WHERE s.owner_id=u.owner_id AND s.sent_at>unixepoch()-?)
          AND (SELECT count(DISTINCT s.sent_at) FROM email_updates s
               WHERE s.owner_id=u.owner_id AND s.sent_at>unixepoch()-86400) < ?
        ORDER BY u.due_at,u.id LIMIT 1
    """, (DISTANCE, DAILY)).fetchone():
        owner = row["owner_id"]
        address = _address(conn, owner) if configured() and _wanted(conn, owner) else None
        ids, items = [], []
        for update in conn.execute("""
            SELECT id,kind,subject_id FROM email_updates WHERE owner_id=? AND state='waiting' ORDER BY id LIMIT 50
        """, (owner,)).fetchall():
            item = address and _DESCRIBE[update["kind"]](conn, owner, update["subject_id"])
            if item:
                ids.append(update["id"])
                items.append(item)
            else:
                conn.execute("DELETE FROM email_updates WHERE id=?", (update["id"],))
        if items:
            conn.execute(f"""
                UPDATE email_updates SET state='sending',attempts=attempts+1,due_at=unixepoch()+?
                WHERE id IN ({','.join('?' * len(ids))})
            """, (LEASE, *ids))
            return owner, ids, address, *_write(items)
    return None


def _return(conn, ids, delay):
    for key in ids:
        # The same work may have changed again in the meantime, and then has a newer note.
        conn.execute("""
            DELETE FROM email_updates WHERE id=? AND EXISTS (SELECT 1 FROM email_updates n
                WHERE n.owner_id=email_updates.owner_id AND n.kind=email_updates.kind
                  AND n.subject_id=email_updates.subject_id AND n.state='waiting')
        """, (key,))
        conn.execute("UPDATE email_updates SET state='waiting',due_at=unixepoch()+? WHERE id=?", (delay, key))


def _failed(conn, owner, ids):
    attempts = conn.execute(f"SELECT max(attempts) FROM email_updates WHERE id IN ({','.join('?' * len(ids))})",
                            ids).fetchone()[0]
    if attempts is None:
        return  # The account was deleted meanwhile.
    if attempts <= len(RETRIES):
        _return(conn, ids, RETRIES[attempts - 1])
        return
    conn.executemany("UPDATE email_updates SET state='failed' WHERE id=?", [(key,) for key in ids])
    event(conn, "work_update.delivery_failed", owner)


def deliver(db):
    """Send what is due. Ends at the first failure, because the mail server is probably down."""
    with db.read() as conn:
        if not conn.execute("SELECT 1 FROM email_updates LIMIT 1").fetchone():
            return
    with db.transaction() as conn:
        conn.execute("DELETE FROM email_updates WHERE state IN ('sent','failed') AND created_at<unixepoch()-?", (KEPT,))
    for _ in range(ROUND):
        with db.transaction() as conn:
            claimed = _claim(conn)
        if not claimed:
            return
        owner, ids, address, subject, text = claimed
        sent = mailer.send_work_update(address, subject, text) == "sent"
        with db.transaction() as conn:
            if not sent:
                _failed(conn, owner, ids)
                return
            now = int(time.time())
            conn.executemany("UPDATE email_updates SET state='sent',sent_at=? WHERE id=?", [(now, key) for key in ids])
