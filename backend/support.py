"""Help for customers: they write to the operator inside NEX AI, and the operator answers there.

A request belongs to its customer like everything else. Only the routes under /admin/support
read across customers. Emails say that there is news and never repeat a message.
"""

import logging
import os
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import Field, field_validator

import mailer
import work_updates
from accounts import Input, recheck, require_admin
from database.repositories import audit

log = logging.getLogger("nex.support")
MAX_OPEN = 10
DAILY_MESSAGES = 30


class Message(Input):
    message: str = Field(min_length=1, max_length=4000)

    @field_validator("message", "subject", check_fields=False)
    @classmethod
    def not_blank(cls, value):
        value = value.strip()
        if not value or "\0" in value:
            raise ValueError("Text is required")
        return value


class Request(Message):
    subject: str = Field(min_length=1, max_length=150)


def waiting(conn):
    return conn.execute("SELECT count(*) FROM support_requests WHERE status='waiting'").fetchone()[0]


def _messages(conn, owner, request_id):
    return [dict(row) for row in conn.execute("""
        SELECT author,body,created_at FROM support_messages WHERE owner_id=? AND request_id=? ORDER BY id
    """, (owner, request_id))]


def _add(conn, owner, request_id, author, body):
    conn.execute("INSERT INTO support_messages(owner_id,request_id,author,body) VALUES (?,?,?,?)",
                 (owner, request_id, author, body))
    conn.execute("UPDATE support_requests SET status=?,updated_at=unixepoch() WHERE owner_id=? AND id=?",
                 ("answered" if author == "operator" else "waiting", owner, request_id))


def _own(conn, owner, request_id):
    row = conn.execute("SELECT * FROM support_requests WHERE owner_id=? AND id=?", (owner, request_id)).fetchone()
    if not row:
        raise HTTPException(404, "Request not found")
    return row


def _any(conn, request_id):
    row = conn.execute("""
        SELECT r.*,c.email,c.is_active,c.email_verified_at FROM support_requests r JOIN customers c ON c.id=r.owner_id
        WHERE r.id=?
    """, (request_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Request not found")
    return row


def _limit(conn, owner):
    if conn.execute("""
        SELECT count(*) FROM support_messages WHERE owner_id=? AND author='customer' AND created_at>unixepoch()-86400
    """, (owner,)).fetchone()[0] >= DAILY_MESSAGES:
        raise HTTPException(429, "That is a lot of messages for one day. Please continue tomorrow.")


def _tell(recipient, subject, text, page):
    origin = mailer.trusted_origin(os.environ["NEX_PUBLIC_ORIGIN"])
    if mailer.send_work_update(recipient, subject, f"{text}\n\nOpen NEX AI:\n{origin}/#open={page}") != "sent":
        log.warning("An email about a support request could not be sent")


def _tell_operator(background):
    """Once when the list stops being empty. Further requests wait in the same place."""
    recipient = os.getenv("NEX_ALERT_EMAIL", "").strip()
    if recipient and work_updates.configured():
        background.add_task(_tell, recipient, "NEX AI: a customer asks for help",
                            "A support request waits for your answer. You find it under Platform.", "platform")


def _tell_customer(background, request):
    if request["is_active"] and request["email_verified_at"] is not None and work_updates.configured():
        background.add_task(_tell, request["email"], "NEX AI: an answer to your request",
                            f"We answered your request “{work_updates._line(request['subject'], 150)}”. "
                            "Read it under Help, where you can also write back.", "help")


def router(database, current_customer):
    api = APIRouter()
    current = Depends(current_customer)

    def public(conn, row):
        return {**{key: row[key] for key in ("id", "subject", "status", "created_at", "updated_at")},
                "messages": _messages(conn, row["owner_id"], row["id"])}

    @api.get("/support/requests")
    def requests(customer=current):
        with database().read() as conn:
            rows = conn.execute("""
                SELECT * FROM support_requests WHERE owner_id=? ORDER BY updated_at DESC,rowid DESC LIMIT 50
            """, (customer["id"],)).fetchall()
            return {"requests": [public(conn, row) for row in rows]}

    @api.post("/support/requests", status_code=201)
    def ask(body: Request, background: BackgroundTasks, customer=current):
        with database().transaction() as conn:
            recheck(conn, customer)
            _limit(conn, customer["id"])
            if conn.execute("SELECT count(*) FROM support_requests WHERE owner_id=? AND status<>'closed'",
                            (customer["id"],)).fetchone()[0] >= MAX_OPEN:
                raise HTTPException(409, "You have many open requests. Close one first, or write in one of them.")
            first = not waiting(conn)
            request_id = uuid.uuid4().hex
            conn.execute("INSERT INTO support_requests(id,owner_id,subject) VALUES (?,?,?)",
                         (request_id, customer["id"], body.subject))
            _add(conn, customer["id"], request_id, "customer", body.message)
            result = public(conn, _own(conn, customer["id"], request_id))
        if first:
            _tell_operator(background)
        return result

    @api.post("/support/requests/{request_id}/messages")
    def write(request_id: str, body: Message, background: BackgroundTasks, customer=current):
        """Writing in a closed request opens it again."""
        with database().transaction() as conn:
            recheck(conn, customer)
            _own(conn, customer["id"], request_id)
            _limit(conn, customer["id"])
            first = not waiting(conn)
            _add(conn, customer["id"], request_id, "customer", body.message)
            result = public(conn, _own(conn, customer["id"], request_id))
        if first:
            _tell_operator(background)
        return result

    @api.post("/support/requests/{request_id}/close")
    def close(request_id: str, customer=current):
        with database().transaction() as conn:
            recheck(conn, customer)
            _own(conn, customer["id"], request_id)
            conn.execute("UPDATE support_requests SET status='closed' WHERE owner_id=? AND id=?",
                         (customer["id"], request_id))
            return public(conn, _own(conn, customer["id"], request_id))

    def for_operator(conn, row):
        return {**public(conn, row), "customer_id": row["owner_id"], "email": row["email"]}

    @api.get("/admin/support")
    def queue(customer=current, closed: bool = False, offset: int = Query(default=0, ge=0, le=2147483647)):
        """Waiting requests first, and among them the oldest first."""
        require_admin(customer, platform=True)
        with database().read() as conn:
            rows = conn.execute(f"""
                SELECT r.*,c.email FROM support_requests r JOIN customers c ON c.id=r.owner_id
                WHERE r.status {'=' if closed else '<>'} 'closed'
                ORDER BY r.status='waiting' DESC,
                    CASE WHEN r.status='waiting' THEN r.updated_at ELSE -r.updated_at END,r.rowid LIMIT 21 OFFSET ?
            """, (offset,)).fetchall()
            return {"requests": [for_operator(conn, row) for row in rows[:20]], "has_more": len(rows) > 20,
                    "waiting": waiting(conn)}

    @api.post("/admin/support/{request_id}/messages")
    def answer(request_id: str, body: Message, background: BackgroundTasks, customer=current):
        require_admin(customer, platform=True)
        with database().transaction() as conn:
            require_admin(recheck(conn, customer), platform=True)
            request = _any(conn, request_id)
            _add(conn, request["owner_id"], request_id, "operator", body.message)
            audit(conn, customer["id"], "admin.support_answered", request_id)
            result = for_operator(conn, _any(conn, request_id))
        _tell_customer(background, request)
        return result

    @api.post("/admin/support/{request_id}/close")
    def finish(request_id: str, customer=current):
        require_admin(customer, platform=True)
        with database().transaction() as conn:
            require_admin(recheck(conn, customer), platform=True)
            request = _any(conn, request_id)
            conn.execute("UPDATE support_requests SET status='closed' WHERE owner_id=? AND id=?",
                         (request["owner_id"], request_id))
            audit(conn, customer["id"], "admin.support_closed", request_id)
            return for_operator(conn, _any(conn, request_id))

    return api
