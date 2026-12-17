"""Offline, out-of-place backup, migration, rollback and recovery."""

import hashlib
import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from . import Database, atomic
from .repositories import Agents
from .schema import APP_ID, OWNED_TABLES, VERSION, install, verify_integrity


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _manifest(path):
    return path.with_name(path.name + ".sha256")


def _readonly(path):
    return sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)


@contextmanager
def _destination(path):
    """Publish a fully closed, verified file without overwriting any artifact."""
    path = Path(path)
    if any(os.path.lexists(str(path) + ext) for ext in ("", "-wal", "-shm", "-journal", ".sha256")):
        raise FileExistsError("Destination already exists")
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        candidate = Path(directory) / "candidate.db"
        candidate.touch(mode=0o600, exist_ok=False)
        yield candidate
        with closing(_readonly(candidate)) as conn:
            verify_integrity(conn)
        os.link(candidate, path)


def _copy(source, destination):
    with closing(_readonly(source)) as reader, closing(sqlite3.connect(destination)) as writer:
        if not reader.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            raise ValueError("Cannot back up an empty database")
        reader.backup(writer)
        writer.execute("PRAGMA journal_mode = DELETE")
        verify_integrity(writer)


def backup(source, snapshot):
    snapshot = Path(snapshot)
    with _destination(snapshot) as candidate:
        _copy(Path(source), candidate)
        digest = _digest(candidate)
    fd = os.open(_manifest(snapshot), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(digest + "\n")
    verify(snapshot)


def verify(snapshot):
    snapshot = Path(snapshot)
    if any(os.path.lexists(str(snapshot) + ext) for ext in ("-wal", "-journal", "-shm")):
        raise ValueError("Backup must be a self-contained snapshot")
    if _manifest(snapshot).read_text().strip() != _digest(snapshot):
        raise ValueError("Backup checksum mismatch")
    with closing(_readonly(snapshot)) as conn:
        verify_integrity(conn)


def rollback(snapshot, destination):
    """Reconstitute the exact pre-cutover schema in a new file."""
    verify(snapshot)
    with closing(_readonly(Path(snapshot))) as source:
        if Database._identity(source) == (APP_ID, VERSION):
            raise ValueError("Use restore for a current-version snapshot")
    with _destination(destination) as candidate:
        _copy(Path(snapshot), candidate)


def restore(snapshot, destination):
    """A historical grant may have been consumed since backup. Fail closed."""
    verify(snapshot)
    with _destination(destination) as candidate:
        _copy(Path(snapshot), candidate)
        db = Database(candidate)
        db.initialize()
        with db.transaction() as conn:
            conn.execute("UPDATE sessions SET revoked_at=unixepoch() WHERE revoked_at IS NULL")
            conn.execute("UPDATE account_tokens SET used_at=unixepoch() WHERE used_at IS NULL")
            conn.execute("""
                INSERT INTO approval_audit(request_id, owner_id, action, event, created_at)
                SELECT request_id, owner_id, action, 'expired', unixepoch()
                FROM approval_requests WHERE status IN ('pending','approved')
            """)
            conn.execute("UPDATE approval_requests SET status='expired' WHERE status IN ('pending','approved')")
            conn.execute("UPDATE pairing_codes SET used_at=unixepoch() WHERE used_at IS NULL")
            conn.execute("UPDATE devices SET status='revoked', revoked_at=unixepoch() WHERE status='active'")
            conn.execute("UPDATE agent_devices SET status='revoked' WHERE status<>'revoked'")
            conn.execute("""
                UPDATE tasks SET approval_status='awaiting_approval'
                WHERE approval_status='approved' AND status <> 'completed'
            """)


# Exact columns supported by this checkout's unversioned stores. Never
# silently discard extra columns, tables, views or triggers from another fork.
WORKFORCE = {
    "customers": "id,email,password_hash,role,is_active,created_at",
    "projects": "id,name,goal,status,created_at,updated_at,owner_id",
    "tasks": "id,title,description,assigned_to,status,priority,dependencies,result,project_id,owner_id,approval_status,provider",
    "execution_history": "id,task_id,agent,attempt,provider,status,result,failure_analysis,recovery,created_at",
    "agent_memory": "id,agent,task_id,memory,created_at",
}
DEVICES = {
    "pairing_codes": "code_hash,owner_id,created_at,expires_at,used_at",
    "devices": "id,owner_id,device_id,device_name,token_hash,status,created_at,last_seen,revoked_at",
    "rate_limit_events": "id,scope,identifier_hash,attempted_at",
}
APPROVALS = {
    "approval_requests": "request_id,owner_id,action,category,fingerprint,status,created_at,expires_at",
    "approval_audit": "id,request_id,owner_id,action,event,created_at",
}


def _import_legacy(conn, path, layout):
    with closing(_readonly(Path(path))) as source:
        objects = {r[0] for r in source.execute("""
            SELECT name FROM sqlite_schema WHERE type <> 'index' AND name NOT GLOB 'sqlite_*'
        """)}
        targets = {}
        if layout is WORKFORCE and "schema_migrations" in objects:
            # Only a complete Phase 4 store is a supported unversioned source.
            # Derive identifiers from our installed schema, never the snapshot.
            layout = dict(WORKFORCE)
            for target in ("agent_schema_migrations", *OWNED_TABLES[11]):
                table = {"agent_browser_sessions": "browser_sessions",
                         "agent_schema_migrations": "schema_migrations"}.get(target, target)
                targets[table] = target
                layout[table] = ",".join(row[1] for row in conn.execute(
                    "SELECT * FROM pragma_table_xinfo(?) ORDER BY cid", (target,)
                ))
        if Database._identity(source) != (0, 0) or objects != set(layout):
            raise ValueError("Unexpected legacy database layout")
        if targets and [r[0] for r in source.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        )] != list(range(1, 9)):
            raise ValueError("Unsupported Phase 4 migration ledger")
        for table, fields in layout.items():
            actual = {r[1] for r in source.execute("SELECT * FROM pragma_table_xinfo(?)", (table,))}
            if actual != set(fields.split(",")):
                raise ValueError("Unexpected legacy table layout")
            # Only the fixed layouts above supply identifiers. A missing task
            # yields a NULL owner and aborts the entire migration.
            if targets and table == "tasks":
                for owner, name in source.execute("""
                    SELECT DISTINCT owner_id,assigned_to FROM tasks
                    WHERE assigned_to IN ('Planner','Computer Agent')
                """):
                    Agents(conn, owner).ensure_planning_role(name)
            select = fields
            if table in ("execution_history", "agent_memory"):
                fields += ",owner_id"
                select += f",(SELECT owner_id FROM tasks WHERE id = {table}.task_id)"
            rows = source.execute(f"SELECT {select} FROM {table} ORDER BY rowid")
            params = ",".join("?" for _ in fields.split(","))
            target = targets.get(table, table)
            conn.executemany(f"INSERT INTO {target} ({fields}) VALUES ({params})", rows)
        if targets:
            conn.execute("""
                UPDATE agent_devices SET status='revoked'
                WHERE owner_id IN (SELECT id FROM customers WHERE is_active=0)
            """)


def migrate(snapshot, destination, *, approved=False, devices=None, approvals=None):
    if approved is not True:
        raise PermissionError("Explicit migration approval required")
    for path in (snapshot, devices, approvals):
        if path is not None:
            verify(path)
    with closing(_readonly(Path(snapshot))) as source:
        app_id, version = Database._identity(source)
    if (app_id, version) != (0, 0) and not (app_id == APP_ID and 0 < version < VERSION):
        raise ValueError("Unsupported migration source")

    with _destination(destination) as candidate:
        if version:
            _copy(Path(snapshot), candidate)
        db = Database(candidate)
        with closing(db._open()) as conn, atomic(conn):
            install(conn, current=version)
            if not version:
                _import_legacy(conn, snapshot, WORKFORCE)
                # An approved legacy failure may already have run.
                conn.execute("""
                    UPDATE tasks SET approval_status='awaiting_approval'
                    WHERE status='failed' AND approval_status='approved'
                """)
            # Pre-RBAC role labels were not grants. Never turn a legacy label
            # into an administrator credential during an unattended upgrade.
            if version < 3 and conn.execute("SELECT 1 FROM customers WHERE role <> 'customer'").fetchone():
                raise ValueError("Legacy account role requires review before migration")
            if devices is not None:
                _import_legacy(conn, devices, DEVICES)
            if approvals is not None:
                _import_legacy(conn, approvals, APPROVALS)
                if conn.execute("""
                    SELECT 1 FROM approval_requests r JOIN approval_audit a
                    ON r.owner_id=a.owner_id AND r.request_id=a.request_id
                    WHERE a.event='consumed' AND r.status <> 'consumed'
                """).fetchone():
                    raise ValueError("Inconsistent consumed approval")
            verify_integrity(conn)
        db.initialize()
