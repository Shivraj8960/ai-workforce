"""Identity operations. Callers commit denials (especially refresh replay)."""

import hashlib
import secrets
import time
import uuid

from auth import ACCESS_SECONDS, sign_access_token
from .repositories import Customers


SESSION_SECONDS = 7 * 86400
IDLE_SECONDS = 86400
ROLES = {"customer", "workspace_admin", "platform_admin"}


def event(conn, name, owner=None):
    conn.execute("INSERT INTO security_events(owner_id,event) VALUES (?,?)", (owner, name))


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def enabled(account):
    return bool(account and account["is_active"] and account["role"] in ROLES
                and (not account["verification_required"] or account["email_verified_at"] is not None))


def _issue(conn, account, sid, access_id, now, deadline):
    token = secrets.token_urlsafe(48)
    conn.execute("""
        INSERT INTO refresh_tokens(digest,owner_id,session_id,issued_at) VALUES (?,?,?,?)
    """, (digest(token), account["id"], sid, now))
    return {
        "customer": {"id": account["id"], "email": account["email"]},
        "access_token": sign_access_token(account["id"], sid, access_id, deadline),
        "token_type": "bearer",
        "expires_in": min(ACCESS_SECONDS, deadline - now),
        "refresh_token": token,
        "session_expires_at": deadline,
    }


def start_session(conn, owner):
    account = Customers(conn).get(owner)
    if not enabled(account):
        raise ValueError("Account is not active")
    now = int(time.time())
    sid, access_id = uuid.uuid4().hex, uuid.uuid4().hex
    deadline = now + SESSION_SECONDS
    conn.execute("DELETE FROM sessions WHERE expires_at<=?", (now,))
    conn.execute("""
        INSERT INTO sessions(id,owner_id,access_id,created_at,last_seen,expires_at)
        VALUES (?,?,?,?,?,?)
    """, (sid, owner, access_id, now, now, deadline))
    event(conn, "session.started", owner)
    return _issue(conn, account, sid, access_id, now, deadline)


def valid(conn, claims, *, touch=False):
    """The customer of a session that may be used now. Touching it keeps it from expiring."""
    now = int(time.time())
    if claims["exp"] <= now:
        return None
    row = conn.execute("""
        SELECT c.id,c.email,c.role,c.is_active,c.verification_required,c.email_verified_at,
               s.id AS session_id,s.access_id,s.expires_at
        FROM sessions s JOIN customers c ON s.owner_id=c.id
        WHERE s.owner_id=? AND s.id=? AND s.access_id=? AND s.revoked_at IS NULL
          AND s.expires_at>? AND s.last_seen>?
    """, (claims["sub"], claims["sid"], claims["jti"], now, now-IDLE_SECONDS)).fetchone()
    if not enabled(row):
        return None
    if touch:
        conn.execute("UPDATE sessions SET last_seen=? WHERE owner_id=? AND id=? AND last_seen<?",
                     (now, row["id"], row["session_id"], now - 15))
    return dict(row, access_expires_at=claims["exp"])


def authenticate(conn, claims):
    return valid(conn, claims, touch=True)


def revalidate(conn, customer, *, touch=True):
    return valid(conn, {
        "sub": customer["id"], "sid": customer["session_id"], "jti": customer["access_id"],
        "exp": customer["access_expires_at"],
    }, touch=touch)


def revoke(conn, owner, session_id=None):
    if session_id is None:
        changed = conn.execute("""
            UPDATE sessions SET revoked_at=unixepoch() WHERE owner_id=? AND revoked_at IS NULL
        """, (owner,)).rowcount
    else:
        changed = conn.execute("""
            UPDATE sessions SET revoked_at=unixepoch()
            WHERE owner_id=? AND id=? AND revoked_at IS NULL
        """, (owner, session_id)).rowcount
    if changed:
        event(conn, "session.revoked", owner)
    return changed


def rotate(conn, token):
    now = int(time.time())
    key = digest(token)
    row = conn.execute("""
        SELECT t.used_at,s.id,s.owner_id,s.expires_at,s.last_seen,s.revoked_at
        FROM refresh_tokens t JOIN sessions s ON s.owner_id=t.owner_id AND s.id=t.session_id
        WHERE t.digest=?
    """, (key,)).fetchone()
    if not row:
        event(conn, "refresh.invalid")
        return None
    owner, sid = row["owner_id"], row["id"]
    if row["used_at"] is not None:
        revoke(conn, owner, sid)
        event(conn, "refresh.replay", owner)
        return None
    account = Customers(conn).get(owner)
    if (not enabled(account) or row["revoked_at"] is not None or
            row["expires_at"] <= now or row["last_seen"] <= now-IDLE_SECONDS):
        revoke(conn, owner, sid)
        return None
    conn.execute("UPDATE refresh_tokens SET used_at=? WHERE owner_id=? AND digest=? AND used_at IS NULL",
                 (now, owner, key))
    access_id = uuid.uuid4().hex
    conn.execute("UPDATE sessions SET access_id=?, last_seen=? WHERE owner_id=? AND id=?",
                 (access_id, now, owner, sid))
    event(conn, "session.refreshed", owner)
    return _issue(conn, account, sid, access_id, now, row["expires_at"])


def challenge(conn, owner, purpose):
    token = secrets.token_urlsafe(48)
    ttl = 1800 if purpose == "reset" else 86400
    conn.execute("DELETE FROM account_tokens WHERE expires_at<=unixepoch()")
    conn.execute("""
        UPDATE account_tokens SET used_at=unixepoch()
        WHERE owner_id=? AND purpose=? AND used_at IS NULL
    """, (owner, purpose))
    conn.execute("""
        INSERT INTO account_tokens(digest,owner_id,purpose,expires_at) VALUES (?,?,?,unixepoch()+?)
    """, (digest(token), owner, purpose, ttl))
    event(conn, f"{purpose}.requested", owner)
    return token


def consume_challenge(conn, token, purpose):
    row = conn.execute("""
        UPDATE account_tokens SET used_at=unixepoch()
        WHERE digest=? AND purpose=? AND used_at IS NULL AND expires_at>unixepoch()
          AND EXISTS (SELECT 1 FROM customers c WHERE c.id=owner_id AND c.is_active=1)
        RETURNING owner_id
    """, (digest(token), purpose)).fetchone()
    if not row:
        event(conn, f"{purpose}.invalid")
        return None
    event(conn, f"{purpose}.completed", row["owner_id"])
    return row["owner_id"]
