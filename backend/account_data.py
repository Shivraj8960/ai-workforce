"""A customer's copy of everything stored about them, and the permanent end of an account."""

import json
import logging
import re
import tempfile
import time
import zipfile
from contextlib import closing

from fastapi import HTTPException

from database import atomic
from database.identity import event
from database.schema import ACCOUNTING_TABLES, OWNED_TABLES

log = logging.getLogger("nex.accounts")
OWNED = frozenset(name for names in OWNED_TABLES.values() for name in names)
# Sign-in grants and work lists of the server, and what it can compute again from other tables.
NOT_EXPORTED = frozenset({
    "account_tokens", "refresh_tokens", "pairing_codes", "app_sign_ins", "agent_approvals",
    "workflow_queue", "knowledge_jobs", "memory_index_jobs", "agent_rate_events",
    "knowledge_chunks", "knowledge_embeddings", "memory_embeddings", "ai_response_cache",
    "billing_synthetic_provider_intents", "email_updates", "two_step_recovery_codes",
})
# Credentials are stored under names with these endings, as digests or encrypted.
_PRIVATE = re.compile(r"(?:^|_)(?:hash|sha256|digest|ciphertext|key_version|fingerprint|access_id|lease_token)$")
_README = """Your NEX AI data, exported on {when} (UTC)

account.json   Your account and the teams you belong to.
data/          One file for each kind of record, for example data/tasks.json.
               Empty kinds are left out.
files/         Your files, including finished work. The folder is the number of the file.

Times are in UTC. A plain number is the count of seconds since 1 January 1970.

Left out on purpose: your password, sign-in tokens, and the keys and sign-ins of
connected apps and AI providers. They are secret and would be unsafe in a file.
Also left out: search indexes and waiting lists that are made from the data above.
Website sign-ins of the Computer Agent are kept only on your own computer.
"""


def _columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})") if not _PRIVATE.search(row[1])]


def _record(row):
    result = {}
    for name in row.keys():
        value = row[name]
        if name == "owner_id":
            continue
        if name.endswith("_json") and value is not None:
            name, value = name.removesuffix("_json"), json.loads(value)
        result[name] = value
    return result


def _file_name(name):
    # The name is the customer's. It must not lead out of the folder where the archive is opened.
    return re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', "_", name).strip(" .") or "file"


def export(db, owner):
    """An open temporary file with a ZIP archive. The caller closes it."""
    stream = tempfile.TemporaryFile()
    try:
        with db.read() as conn, zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            account = conn.execute("""
                SELECT id,email,role,created_at,email_verified_at FROM customers WHERE id=?
            """, (owner,)).fetchone()
            archive.writestr("README.txt", _README.format(when=time.strftime("%Y-%m-%d %H:%M", time.gmtime())))
            archive.writestr("account.json", json.dumps({**dict(account), "teams": [dict(row) for row in conn.execute("""
                SELECT o.name,m.role,m.created_at AS joined_at FROM organization_members m
                JOIN organizations o ON o.owner_id=m.owner_id AND o.id=m.organization_id
                WHERE m.member_id=? ORDER BY m.created_at
            """, (owner,))]}, ensure_ascii=False, indent=1))
            for table in sorted(OWNED - NOT_EXPORTED):
                # Names of tables and columns come from the schema only.
                fields = [name for name in _columns(conn, table)
                          if (table, name) != ("customer_files", "content")]
                rows = conn.execute(
                    f"SELECT {','.join(fields)} FROM {table} WHERE owner_id=? ORDER BY rowid"
                    if table != "billing_notifications" else
                    f"SELECT {','.join(fields)} FROM {table} WHERE recipient_id=? ORDER BY rowid", (owner,))
                row = rows.fetchone()
                if not row:
                    continue
                with archive.open(f"data/{table}.json", "w") as output:
                    start = "[\n"
                    while row:
                        output.write((start + json.dumps(_record(row), ensure_ascii=False)).encode())
                        start, row = ",\n", rows.fetchone()
                    output.write(b"\n]\n")
            for file_id, name in conn.execute(
                    "SELECT id,name FROM customer_files WHERE owner_id=? ORDER BY rowid", (owner,)).fetchall():
                content = conn.execute("SELECT content FROM customer_files WHERE id=?", (file_id,)).fetchone()[0]
                archive.writestr(f"files/{file_id}/{_file_name(name)}", content)
        stream.seek(0)
        return stream
    except BaseException:
        stream.close()
        raise


def _erase_order(conn):
    """Every table with personal data, each one before the tables that its rows point to."""
    waiting = {table: {row[2] for row in conn.execute(f"PRAGMA foreign_key_list({table})")} - {table}
               for table in OWNED - ACCOUNTING_TABLES}
    order = []
    while waiting:
        free = sorted(set(waiting) - set().union(*waiting.values()))
        if not free:
            raise RuntimeError("Tables point to each other")
        order += free
        for table in free:
            del waiting[table]
    # Dependencies go with their task. The database refuses to remove them on their own.
    order.remove("task_dependencies")
    return order


def _check_money_and_team(conn, owner):
    """Nobody may be charged for an account that is gone, or lose a shared plan without a word."""
    if conn.execute("""
        SELECT 1 FROM organization_members WHERE owner_id=? AND member_id<>?
    """, (owner, owner)).fetchone():
        raise HTTPException(409, "Other people use this account's team. Remove them under Billing & Team first.")
    if conn.execute("""
        SELECT 1 FROM billing_checkout_sessions WHERE owner_id=? AND status='pending' AND expires_at>unixepoch()
    """, (owner,)).fetchone():
        raise HTTPException(409, "A payment is still open. Finish it, or try again when it has expired.")
    # A plan at a payment provider runs to the end of its period. Its end must have reached the provider.
    if conn.execute("""
        SELECT 1 FROM billing_subscriptions s WHERE s.owner_id=? AND s.status IN ('active','trialing','past_due')
          AND NOT (s.cancel_at_period_end=1 AND coalesce((
            SELECT e.status FROM billing_provider_operation_events e
            WHERE e.owner_id=s.owner_id AND e.subscription_id=s.id AND e.operation='subscription_cancel'
            ORDER BY e.sequence DESC LIMIT 1),'') IN ('pending','succeeded'))
    """, (owner,)).fetchone():
        raise HTTPException(409, "Cancel the plan under Billing & Team first.")


def delete(db, owner, email, authorize):
    """Erase an account for good. Returns the devices that must be disconnected.

    authorize(conn, account) runs in the same transaction and refuses by raising.
    """
    with closing(db.connect()) as conn:
        with atomic(conn):
            account = conn.execute("""
                SELECT id,email,role,is_active FROM customers WHERE id=? AND deleted_at IS NULL
            """, (owner,)).fetchone()
            if not account:
                raise HTTPException(404, "Account not found")
            authorize(conn, account)
            if account["role"] == "platform_admin":
                raise HTTPException(403, "Platform administrators cannot be deleted")
            if account["email"].casefold() != email.casefold():
                raise HTTPException(409, "The email address does not belong to this account")
            _check_money_and_team(conn, owner)
            devices = [row[0] for row in conn.execute("SELECT id FROM devices WHERE owner_id=?", (owner,))]
            for table in _erase_order(conn):
                conn.execute(f"DELETE FROM {table} WHERE owner_id=?", (owner,))
            # Traces in the teams of other customers.
            conn.execute("DELETE FROM organization_members WHERE member_id=?", (owner,))
            conn.execute("DELETE FROM billing_notifications WHERE recipient_id=?", (owner,))
            # The team still paid for these calls, so its total stays.
            conn.execute("UPDATE ai_spending SET member_id=owner_id WHERE member_id=?", (owner,))
            conn.execute("DELETE FROM organization_invites WHERE email=? COLLATE NOCASE OR accepted_by=?",
                         (account["email"], owner))
            conn.execute("""
                UPDATE customers SET email='deleted-'||id,password_hash='',role='customer',is_active=0 WHERE id=?
            """, (owner,))
            conn.execute("UPDATE customers SET deleted_at=unixepoch() WHERE id=?", (owner,))
            for index in ("knowledge_chunks_fts", "memory_records_fts"):
                # A search index keeps deleted words until its parts are merged.
                conn.execute(f"INSERT INTO {index}({index}) VALUES('optimize')")
            event(conn, "account.deleted")
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        except Exception:
            log.warning("The write-ahead log could not be emptied after an account was deleted")
    # Needed to delete the account again if an older backup has to be restored.
    log.warning("Account deleted: %s", owner)
    return devices
