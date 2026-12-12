"""Migration rehearsal. Every source, snapshot and destination is synthetic."""

import hashlib
import secrets
import sqlite3
import time
import uuid
from contextlib import closing

import bcrypt
import pytest

from auth import verify_password
from computer_agent.approval_store import PersistentApprovalManager
from computer_agent.device_registry import DeviceRegistry, DeviceRegistryError
from computer_agent.permissions import ActionCategory, PolicyError
from database import Database, atomic
from database import schema
from database.maintenance import backup, migrate, restore, rollback, verify
from database.repositories import Agents, Customers, History, Memory, Projects
from database.tasks import Tasks
from models import Task
from research_report import build_research_task_plan


def legacy_workforce(path, owner="a"):
    password = secrets.token_urlsafe(18)
    digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE customers(id TEXT PRIMARY KEY, email, password_hash, role, is_active, created_at);
            CREATE TABLE projects(id TEXT PRIMARY KEY, name, goal, status, created_at, updated_at, owner_id);
            CREATE TABLE tasks(id TEXT PRIMARY KEY, title, description, assigned_to, status, priority,
                               dependencies, result, project_id, owner_id, approval_status, provider);
            CREATE TABLE execution_history(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id, agent, attempt,
                               provider, status, result, failure_analysis, recovery, created_at);
            CREATE TABLE agent_memory(id INTEGER PRIMARY KEY AUTOINCREMENT, agent, task_id, memory, created_at);
            INSERT INTO projects VALUES('p','Sample','Review','active',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,'a');
            INSERT INTO tasks VALUES('TASK-021','Dependent','','Analyst','pending','medium','["TASK-022"]',
                                     NULL,'p','a','not_required',NULL);
            INSERT INTO execution_history VALUES(9,'TASK-022','writer',1,NULL,'completed','Text',NULL,NULL,CURRENT_TIMESTAMP);
            INSERT INTO agent_memory VALUES(12,'writer','TASK-022','Text',CURRENT_TIMESTAMP);
        """)
        conn.execute("INSERT INTO customers VALUES('a','a@test.invalid',?,'customer',1,CURRENT_TIMESTAMP)", (digest,))
        conn.execute("""
            INSERT INTO tasks VALUES('TASK-022','First','','Writer','completed','medium','[]',
                                     'Text','p',?,'not_required',NULL)
        """, (owner,))
    return password


def legacy_devices(path):
    token = secrets.token_urlsafe(32)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE pairing_codes(code_hash TEXT PRIMARY KEY, owner_id, created_at, expires_at, used_at);
            CREATE TABLE devices(id TEXT PRIMARY KEY, owner_id, device_id, device_name,
                                 token_hash, status, created_at, last_seen, revoked_at);
            CREATE TABLE rate_limit_events(id INTEGER PRIMARY KEY, scope, identifier_hash, attempted_at);
        """)
        conn.execute("INSERT INTO devices VALUES('record','a',?,'Desktop',?,'active',?,NULL,NULL)",
                     (str(uuid.uuid4()), hashlib.sha256(token.encode()).hexdigest(), time.time()))
    return token


def legacy_approvals(path):
    category = ActionCategory.LOCAL
    fingerprint = PersistentApprovalManager._fingerprint("a", "open_app", category, {"app": "firefox"})
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE approval_requests(request_id TEXT PRIMARY KEY, owner_id, action, category,
                                           fingerprint, status, created_at, expires_at);
            CREATE TABLE approval_audit(id INTEGER PRIMARY KEY, request_id, owner_id, action, event, created_at);
        """)
        now = time.time()
        conn.execute("INSERT INTO approval_requests VALUES('r','a','open_app','local',?,'consumed',?,?)",
                     (fingerprint, now, now + 300))
        conn.executemany("INSERT INTO approval_audit VALUES(NULL,'r','a','open_app',?,?)",
                         [(event, now) for event in ("pending", "approved", "consumed")])


def test_legacy_migration_requires_approval_and_verified_backups(tmp_path):
    workforce, devices, approvals = [tmp_path / name for name in ("work.db", "devices.db", "actions.db")]
    password = legacy_workforce(workforce)
    token = legacy_devices(devices)
    legacy_approvals(approvals)
    sources = [workforce, devices, approvals]
    originals = [path.read_bytes() for path in sources]
    for path in sources:
        with pytest.raises(RuntimeError, match="offline migration"):
            Database(path).initialize()
        backup(path, path.with_suffix(".snapshot"))
    snapshot = workforce.with_suffix(".snapshot")
    verify(snapshot)
    rollback(snapshot, tmp_path / "previous.db")
    with closing(sqlite3.connect(tmp_path / "previous.db")) as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 0
        assert old.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2
        assert "owner_id" not in {row[1] for row in old.execute("PRAGMA table_info(agent_memory)")}
    candidate = tmp_path / "new.db"
    with pytest.raises(PermissionError):
        migrate(snapshot, candidate)
    with pytest.raises(FileNotFoundError):
        migrate(workforce, candidate, approved=True)
    assert not candidate.exists()
    migrate(snapshot, candidate, approved=True, devices=devices.with_suffix(".snapshot"),
            approvals=approvals.with_suffix(".snapshot"))
    assert [path.read_bytes() for path in sources] == originals
    db = Database(candidate)
    with db.transaction() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == schema.VERSION
        assert verify_password(password, Customers(conn).for_login("a@test.invalid")["password_hash"])
        assert len(Agents(conn, "a").list()) == 6
        assert Projects(conn, "a").list()[0]["completed_tasks"] == 1
        assert History(conn, "a").for_task("TASK-022")[0]["id"] == 9
        assert Memory(conn, "a").get(12)["memory"] == "Text"
        assert Tasks(conn, "a").claim("TASK-021").dependencies[0].id == "TASK-022"
        plan = Tasks(conn, "a").create_plan(build_research_task_plan("Next"), "p")
        assert plan[0].id == "TASK-023"
        schema.verify_integrity(conn)
    assert DeviceRegistry(database=db).authenticate_device(token)["id"] == "record"
    manager = PersistentApprovalManager(database=db)
    assert len(manager.audit_events("a")) == 3
    with pytest.raises(PolicyError):
        manager.consume("r", "a", "open_app", ActionCategory.LOCAL, {"app": "firefox"})


@pytest.mark.parametrize("owner", [None, "unrecognized"])
def test_invalid_legacy_ownership_aborts_without_adoption(tmp_path, owner):
    source, snapshot, candidate = [tmp_path / name for name in ("old.db", "snap", "new.db")]
    legacy_workforce(source, owner)
    backup(source, snapshot)
    with pytest.raises(sqlite3.IntegrityError):
        migrate(snapshot, candidate, approved=True)
    assert not candidate.exists()
    verify(snapshot)
    with closing(sqlite3.connect(source)) as conn:
        assert conn.execute("SELECT owner_id FROM tasks WHERE id='TASK-022'").fetchone()[0] == owner
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0


def test_version_upgrade_and_failure_rollback(tmp_path, monkeypatch):
    source, snapshot, candidate = [tmp_path / name for name in ("v1.db", "snap", "v2.db")]
    with monkeypatch.context() as version_one:
        version_one.setattr(schema, "REVISIONS", schema.REVISIONS[:1])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            conn.execute("INSERT INTO customers(id, email, password_hash) VALUES('a','a@test.invalid','unused')")
    backup(source, snapshot)
    with pytest.raises(RuntimeError):
        Database(source).initialize()
    migrate(snapshot, candidate, approved=True)
    with Database(candidate).read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == schema.VERSION
        assert len(Agents(conn, "a").list()) == 6
        assert conn.execute("SELECT count(*) FROM approval_requests").fetchone()[0] == 0
    # A later DDL error must undo both earlier DDL and version markers.
    with closing(sqlite3.connect(tmp_path / "fail.db")) as conn:
        conn.execute("CREATE TABLE devices(id)")
        with pytest.raises(sqlite3.OperationalError), atomic(conn):
            schema.install(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert [r[0] for r in conn.execute("SELECT name FROM sqlite_schema")] == ["devices"]


def test_backup_with_uncheckpointed_wal_and_restore_cannot_replay(tmp_path):
    db = Database(tmp_path / "original.db")
    db.initialize()
    snapshot, restored = tmp_path / "verified.db", tmp_path / "restored.db"
    with closing(db.connect()) as keeper:
        keeper.execute("PRAGMA wal_autocheckpoint=0")
        with atomic(keeper):
            Customers(keeper).create("a", "a@test.invalid", "unused")
            Tasks(keeper, "a").create(Task(id="work", title="Example", owner_id="a", approval_status="approved"))
        registry = DeviceRegistry(database=db)
        code = registry.create_pairing_code("a")["pairing_code"]
        device = registry.exchange_pairing_code(code, str(uuid.uuid4()), "Test")
        outstanding = registry.create_pairing_code("a")["pairing_code"]
        manager = PersistentApprovalManager(database=db)
        category, payload = ActionCategory.LOCAL, {"app": "firefox"}
        request = manager.create_request("a", "open_app", category, payload, manager.policy.check("open_app", category))
        manager.approve(request.request_id, "a")
        assert (tmp_path / "original.db-wal").stat().st_size > 0
        backup(db.path, snapshot)
        manager.consume(request.request_id, "a", "open_app", category, payload)
    with pytest.raises(FileExistsError):
        restore(snapshot, db.path)
    with pytest.raises(FileExistsError):
        backup(db.path, snapshot)
    with pytest.raises(ValueError, match="restore"):
        rollback(snapshot, tmp_path / "unsafe.db")
    restore(snapshot, restored)
    copy = Database(restored)
    assert restored.stat().st_mode & 0o077 == 0
    with copy.read() as conn:
        assert Tasks(conn, "a").get("work").approval_status == "awaiting_approval"
        schema.verify_integrity(conn)
    with pytest.raises(PolicyError):
        PersistentApprovalManager(database=copy).consume(request.request_id, "a", "open_app", category, payload)
    assert DeviceRegistry(database=copy).authenticate_device(device["device_token"]) is None
    with pytest.raises(DeviceRegistryError):
        DeviceRegistry(database=copy).exchange_pairing_code(outstanding, str(uuid.uuid4()), "Test")
    with snapshot.open("ab") as stream:
        stream.write(b"corruption")
    with pytest.raises(ValueError, match="checksum"):
        rollback(snapshot, tmp_path / "invalid.db")
    assert not (tmp_path / "invalid.db").exists()
