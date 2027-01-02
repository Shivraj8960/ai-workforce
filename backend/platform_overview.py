"""What the operator sees of the whole platform: numbers, unusual use, and the state of one account.

Everything here is counted from records that exist anyway. It shows how much was done and what
failed, and never what customers wrote, asked for or stored. Unusual use is only pointed out.
Limiting or deactivating an account stays a decision of the operator.
"""

import logging
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field

import spending
import support
from accounts import Input, require_admin

log = logging.getLogger("nex.platform")
DAY = 86400
# What counts as unusual within 24 hours.
WRONG_PASSWORDS = 20
WRONG_CODES = 5
WRONG_CONFIRMATIONS = 10
REUSED_SIGN_INS = 5
INVITATIONS = 20
AI_CALLS = 200
NEW_ACCOUNTS = 30
BLOCKED_ATTEMPTS = 100
TIMES_USUAL = 10  # For AI calls, against the daily average of the two weeks before.
TIMES_USUAL_ACCOUNTS = 5

_ACCOUNT_EVENTS = (
    ("wrong_passwords", ("login.failed",), WRONG_PASSWORDS,
     "Many sign-ins with a wrong password. Somebody may be guessing it."),
    ("wrong_codes", ("login.code_failed",), WRONG_CODES,
     "The password was right and the second step was wrong, several times. Somebody else may know the password."),
    ("wrong_confirmations", ("reauth.failed", "two_step.code_failed"), WRONG_CONFIRMATIONS,
     "Somebody who is signed in often enters a wrong password. The session may be in the wrong hands."),
    ("reused_sign_ins", ("refresh.replay",), REUSED_SIGN_INS,
     "Old sign-in tokens came back. They may have been copied."),
    ("invitations", ("organization_invite.delivery_sent", "organization_invite.delivery_failed"), INVITATIONS,
     "Many team invitations. The emails may be unwanted."),
)
# Fixed texts for the log and the alert email. They name no account.
_ALERTS = {
    "wrong_passwords": "Unusual use: many wrong passwords for one account. See Platform",
    "wrong_codes": "Unusual use: a right password with wrong codes. See Platform",
    "wrong_confirmations": "Unusual use: many wrong passwords inside one account. See Platform",
    "reused_sign_ins": "Unusual use: old sign-in tokens came back. See Platform",
    "invitations": "Unusual use: many team invitations from one account. See Platform",
    "ai_calls": "Unusual use: far more AI calls than usual from one account. See Platform",
    "new_accounts": "Unusual use: far more new accounts than usual. See Platform",
    "blocked_attempts": "Unusual use: many blocked attempts. See Platform",
}


class Search(Input):
    text: str = Field(min_length=1, max_length=254, pattern=r"\S")


def unusual(conn):
    """Signs of misuse in the last 24 hours, the most frequent first."""
    now = int(time.time())
    since, found = now - DAY, []

    def add(kind, text, count, row=None):
        found.append({"kind": kind, "text": text, "count": count,
                      "customer_id": row["id"] if row else None, "email": row["email"] if row else None})

    for kind, events, limit, text in _ACCOUNT_EVENTS:
        for row in conn.execute(f"""
            SELECT c.id,c.email,count(*) AS number FROM security_events e JOIN customers c ON c.id=e.owner_id
            WHERE e.created_at>? AND e.event IN ({','.join('?' * len(events))})
            GROUP BY c.id HAVING number>=?
        """, (since, *events, limit)):
            add(kind, text, row["number"], row)
    for row in conn.execute("""
        SELECT c.id,c.email,t.number,(SELECT count(*) FROM ai_spending b WHERE b.member_id=c.id
            AND b.created_at>? AND b.created_at<=?)/14.0 AS usual
        FROM (SELECT member_id,count(*) AS number FROM ai_spending WHERE created_at>?
              GROUP BY member_id HAVING number>=?) t JOIN customers c ON c.id=t.member_id
    """, (since - 14 * DAY, since, since, AI_CALLS)):
        if row["number"] > TIMES_USUAL * row["usual"]:
            add("ai_calls", f"Far more AI calls than usual. The usual number is {round(row['usual'])} a day.",
                row["number"], row)
    new, usual = conn.execute("""
        SELECT coalesce(sum(unixepoch(created_at)>?1),0),
               coalesce(sum(unixepoch(created_at)<=?1),0)/14.0
        FROM customers WHERE unixepoch(created_at)>?2
    """, (since, since - 14 * DAY)).fetchone()
    if new >= NEW_ACCOUNTS and new > TIMES_USUAL_ACCOUNTS * usual:
        add("new_accounts", f"Far more new accounts than usual. The usual number is {round(usual)} a day.", new)
    for row in conn.execute("""
        SELECT event,count(*) AS number FROM security_events
        WHERE created_at>? AND event LIKE '%.throttled' GROUP BY event HAVING number>=?
    """, (since, BLOCKED_ATTEMPTS)):
        action = row["event"].removesuffix(".throttled").replace("_", " ")
        add("blocked_attempts", f"Too many attempts in a short time were blocked ({action}).", row["number"])
    return sorted(found, key=lambda item: -item["count"])


_told = {}


def watch(db):
    """Called every hour by the worker. Each sign reaches the error list and its email once in 24 hours."""
    with db.read() as conn:
        found = unusual(conn)
    now = time.time()
    for key in [key for key, at in _told.items() if at <= now - DAY]:
        del _told[key]
    for item in found:
        key = (item["kind"], item["customer_id"] or item["text"])
        if key not in _told:
            _told[key] = now
            log.error(_ALERTS[item["kind"]])


def _numbers(conn, days):
    today = datetime.now(timezone.utc).date()
    names = [(today - timedelta(days=back)).isoformat() for back in reversed(range(days))]
    first = names[0]
    start = int(datetime.fromisoformat(first).replace(tzinfo=timezone.utc).timestamp())
    rows = {name: {"day": name, "active": 0, "registered": 0, "completed": 0, "failed": 0, "ai_calls": 0,
                   "cost_micros": 0} for name in names}

    def fill(sql, value, *columns):
        for row in conn.execute(sql, (value,)):
            if row["day"] in rows:
                rows[row["day"]].update({column: row[column] for column in columns})

    fill("SELECT day,count(DISTINCT owner_id) AS active FROM api_usage WHERE day>=? GROUP BY day", first, "active")
    fill("""SELECT date(created_at) AS day,count(*) AS registered FROM customers
            WHERE created_at>=? AND deleted_at IS NULL GROUP BY 1""", first, "registered")
    fill("""SELECT date(completed_at,'unixepoch') AS day,sum(status='completed') AS completed,
                sum(status='failed') AS failed
            FROM workflows WHERE completed_at>=? GROUP BY 1""", start, "completed", "failed")
    fill("""SELECT date(created_at,'unixepoch') AS day,count(*) AS ai_calls,
                coalesce(sum(platform_micros),0) AS cost_micros
            FROM ai_spending WHERE created_at>=? GROUP BY 1""", start, "ai_calls", "cost_micros")
    listed = list(rows.values())
    totals = {name: sum(row[name] for row in listed) for name in listed[0] if name not in ("day", "active")}
    # A customer who comes every day is one customer.
    totals["active"] = conn.execute(
        "SELECT count(DISTINCT owner_id) FROM api_usage WHERE day>=?", (first,)).fetchone()[0]
    totals["without_price"] = conn.execute("""
        SELECT count(*) FROM ai_spending WHERE created_at>=? AND settled=1 AND cost_micros IS NULL
    """, (start,)).fetchone()[0]
    return listed, totals, first


def router(database, current_customer):
    """For platform administrators only."""
    api = APIRouter(prefix="/admin")
    current = Depends(current_customer)

    @api.get("/overview")
    def overview(customer=current, days: int = Query(default=30, ge=7, le=90)):
        require_admin(customer, platform=True)
        with database().read() as conn:
            listed, totals, first = _numbers(conn, days)
            accounts = conn.execute("""
                SELECT count(*) AS total,coalesce(sum(is_active=1 AND email_verified_at IS NOT NULL),0) AS confirmed
                FROM customers WHERE deleted_at IS NULL
            """).fetchone()
            providers = [dict(row) for row in conn.execute("""
                SELECT provider,count(*) AS calls,sum(outcome<>'completed') AS failed,
                    cast(round(avg(CASE WHEN outcome='completed' AND cache_hit=0 THEN duration_ms END)) AS INTEGER)
                        AS average_ms
                FROM agent_calls WHERE created_at>=? AND provider IS NOT NULL GROUP BY provider ORDER BY calls DESC
            """, (first,))]
            return {"days": listed, "totals": totals, "accounts": dict(accounts), "providers": providers,
                    "unusual": unusual(conn), "support_waiting": support.waiting(conn)}

    @api.post("/customers/search")
    def search(body: Search, customer=current):
        """Not in the address of a GET request, because web servers log those."""
        require_admin(customer, platform=True)
        with database().read() as conn:
            rows = conn.execute("""
                SELECT id,email FROM customers
                WHERE deleted_at IS NULL AND (id=?1 OR instr(lower(email),lower(?1))>0) ORDER BY email LIMIT 21
            """, (body.text.strip(),)).fetchall()
            return {"customers": [dict(row) for row in rows[:20]], "has_more": len(rows) > 20}

    @api.get("/customers/{target}")
    def account(target: str, customer=current):
        """Enough to help, without any content: what was done, what failed, and what is set up."""
        require_admin(customer, platform=True)
        month_ago = int(time.time()) - 30 * DAY
        with database().read() as conn:
            row = conn.execute("""
                SELECT id,email,role,is_active,unixepoch(created_at) AS created_at,
                    email_verified_at IS NOT NULL AS email_verified,
                    (SELECT max(last_seen) FROM sessions WHERE owner_id=c.id) AS last_seen,
                    EXISTS(SELECT 1 FROM two_step_sign_in WHERE owner_id=c.id AND enabled_at IS NOT NULL) AS two_step,
                    (SELECT count(*) FROM devices WHERE owner_id=c.id AND status='active') AS computers,
                    (SELECT count(*) FROM app_connections WHERE owner_id=c.id) AS connected_apps,
                    (SELECT count(*) FROM automations WHERE owner_id=c.id AND enabled=1) AS automations,
                    (SELECT count(*) FROM customer_files WHERE owner_id=c.id) AS files,
                    (SELECT coalesce(sum(length(content)),0) FROM customer_files WHERE owner_id=c.id) AS file_bytes,
                    coalesce((SELECT external_context_allowed FROM knowledge_settings WHERE owner_id=c.id),0)
                        AS outside_models_allowed,
                    (SELECT p.name FROM billing_subscriptions s JOIN billing_plans p ON p.id=s.plan_id
                     WHERE s.owner_id=c.id AND s.status IN ('active','trialing','past_due')
                     ORDER BY s.created_at DESC LIMIT 1) AS plan
                FROM customers c WHERE id=? AND deleted_at IS NULL
            """, (target,)).fetchone()
            if not row:
                raise HTTPException(404, "Account not found")
            limit = conn.execute("SELECT platform_micros FROM ai_spending_limits WHERE owner_id=?", (target,)).fetchone()
            return {
                **dict(row),
                "ai_limit_micros": limit["platform_micros"] if limit and limit["platform_micros"] is not None
                else spending.default_limit(),
                "ai_spent_micros": conn.execute("""
                    SELECT coalesce(sum(platform_micros),0) FROM ai_spending
                    WHERE owner_id=? AND month=strftime('%Y-%m','now')
                """, (target,)).fetchone()[0],
                "workflows": dict(conn.execute("""
                    SELECT status,count(*) FROM workflows WHERE owner_id=? AND updated_at>=? GROUP BY status
                """, (target, month_ago)).fetchall()),
                "ai_failures": [dict(item) for item in conn.execute("""
                    SELECT coalesce(provider,'') AS provider,outcome,count(*) AS count,unixepoch(max(created_at)) AS last
                    FROM agent_calls WHERE owner_id=? AND outcome<>'completed' AND created_at>=datetime(?,'unixepoch')
                    GROUP BY provider,outcome ORDER BY last DESC LIMIT 20
                """, (target, month_ago))],
                "events": [dict(item) for item in conn.execute("""
                    SELECT event,count(*) AS count,max(created_at) AS last FROM security_events
                    WHERE owner_id=? AND event<>'session.refreshed' AND created_at>=?
                    GROUP BY event ORDER BY max(id) DESC
                """, (target, month_ago))],
            }

    return api
