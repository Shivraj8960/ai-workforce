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
from migrations import apply_migrations
from research_report import build_research_task_plan
from verify_release_staging import _check_storage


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


def test_release_staging_checks_current_recovery_and_requires_new_migration_proofs(tmp_path, monkeypatch):
    # Exercise the release checks in CI without requiring an Nginx installation.
    db = Database(tmp_path / "fresh.db")
    db.initialize()

    def check(condition, name):
        assert condition, name

    _check_storage(tmp_path, db.path, check)
    monkeypatch.setattr(schema, "REVISIONS", (*schema.REVISIONS, "future.sql"))
    monkeypatch.setattr(schema, "VERSION", len(schema.REVISIONS))
    with pytest.raises(AssertionError, match="migration assertions"):
        _check_storage(tmp_path, db.path, check)


def test_revision10_upgrade_preserves_custom_roles_and_workflow_guards(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v10.db", tmp_path / "v10.snapshot"
    triggers = """SELECT name,sql FROM sqlite_schema WHERE type='trigger' AND
        name IN ('specialize_builtin','immutable_approved_workflow_task') ORDER BY name"""
    with monkeypatch.context() as v10:
        v10.setattr(schema, "REVISIONS", schema.REVISIONS[:10])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            Customers(conn).create("a", "a@test.invalid", "unused")
            conn.execute("""
                INSERT INTO agents(owner_id,name,role,goal,specialty)
                VALUES ('a','Custom','Numbers','Count','analyst')
            """)
            guards = conn.execute(triggers).fetchall()
            assert len(guards) == 2
    backup(source, snapshot)
    candidate = tmp_path / "v11.db"
    migrate(snapshot, candidate, approved=True)
    with Database(candidate).read() as conn:
        assert [tuple(row) for row in conn.execute(triggers)] == guards
        assert conn.execute("SELECT specialty FROM agents WHERE name='Custom'").fetchone()[0] == "analyst"
        assert conn.execute("SELECT COUNT(*) FROM agent_devices").fetchone()[0] == 0
    with closing(sqlite3.connect(source)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 10


def test_phase4_offline_import_preserves_sessions_and_restore_revokes_grants(tmp_path):
    source, snapshot = tmp_path / "phase4.db", tmp_path / "phase4.snapshot"
    legacy_workforce(source)
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.row_factory = sqlite3.Row
        apply_migrations(conn)
        conn.execute("UPDATE tasks SET assigned_to='Computer Agent' WHERE id='TASK-021'")
        conn.execute("""
            INSERT INTO agent_devices(id,owner_id,name,credential_hash)
            VALUES('device','a','Synthetic','unused')
        """)
        conn.execute("""
            INSERT INTO browser_sessions(id,owner_id,device_id,status,created_at,expires_at)
            VALUES('session','a','device','active','2025','2099')
        """)
        conn.execute("""
            INSERT INTO agent_commands(id,owner_id,device_id,client_request_id,action,payload,
                                       status,created_at,updated_at,deadline_at)
            VALUES('cmd','a','device','client','capture_screen','{}','pending_approval','2025','2025','2099')
        """)
        conn.execute("""
            INSERT INTO agent_approvals(id,owner_id,command_id,token_hash,payload_hash,expires_at,created_at)
            VALUES('grant','a','cmd','unused','unused','2099','2025')
        """)
    backup(source, snapshot)
    candidate = tmp_path / "integrated.db"
    migrate(snapshot, candidate, approved=True)
    with Database(candidate).read() as conn:
        assert conn.execute("SELECT count(*) FROM agent_schema_migrations").fetchone()[0] == 8
        assert conn.execute("SELECT count(*) FROM browser_sessions").fetchone()[0] == 0
        assert conn.execute("SELECT id FROM agent_browser_sessions").fetchone()[0] == "session"
        assert conn.execute("SELECT status FROM agent_approvals").fetchone()[0] == "pending"
        assert conn.execute("SELECT specialty FROM agents WHERE name='Computer Agent'").fetchone()[0] == "computer_agent"
        with pytest.raises(RuntimeError, match="offline"):
            apply_migrations(conn)
    integrated, recovered = tmp_path / "integrated.snapshot", tmp_path / "restored.db"
    backup(candidate, integrated)
    restore(integrated, recovered)
    with Database(recovered).read() as conn:
        assert conn.execute("SELECT status FROM agent_devices").fetchone()[0] == "revoked"
        assert conn.execute("SELECT status FROM agent_commands").fetchone()[0] == "cancelled"
        assert conn.execute("SELECT status FROM agent_approvals").fetchone()[0] == "cancelled"
        assert conn.execute("SELECT status FROM agent_browser_sessions").fetchone()[0] == "expired"
    verify(snapshot)
    with closing(sqlite3.connect(source)) as conn, conn:
        conn.execute("DELETE FROM schema_migrations WHERE version=8")
    partial = tmp_path / "partial.snapshot"
    backup(source, partial)
    with pytest.raises(ValueError, match="ledger"):
        migrate(partial, tmp_path / "rejected.db", approved=True)
    assert not (tmp_path / "rejected.db").exists()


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
        assert len(Agents(conn, "a").list()) == 11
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
        assert len(Agents(conn, "a").list()) == 11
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


def test_schema14_upgrade_backup_restore_and_v7_rollback_are_isolated(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "synthetic-v7.db", tmp_path / "synthetic-v7.snapshot"
    with monkeypatch.context() as v7:
        v7.setattr(schema, "REVISIONS", schema.REVISIONS[:7])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            conn.execute("""
                INSERT INTO customers(id,email,password_hash)
                VALUES ('synthetic-owner','owner@test.invalid','synthetic-hash')
            """)
    backup(source, snapshot)
    verify(snapshot)

    rolled_back = tmp_path / "rollback-v7.db"
    rollback(snapshot, rolled_back)
    with closing(sqlite3.connect(rolled_back)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
        assert conn.execute("SELECT id FROM customers").fetchone()[0] == "synthetic-owner"

    upgraded = tmp_path / "synthetic-v14.db"
    migrate(snapshot, upgraded, approved=True)
    db = Database(upgraded)
    with db.transaction() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == schema.VERSION == 27
        conn.execute("""
            INSERT INTO ai_model_preferences(owner_id,execution_mode)
            VALUES ('synthetic-owner','local_only')
        """)
        conn.execute("""
            INSERT INTO ai_models(owner_id,provider,model,availability,source)
            VALUES ('synthetic-owner','ollama','synthetic-local','unverified','discovered')
        """)
        conn.execute("""
            INSERT INTO ai_provider_credentials(owner_id,provider,key_version,ciphertext)
            VALUES ('synthetic-owner','openai',1,?)
        """, (b"x" * 29,))
        conn.execute("""
            INSERT INTO ai_response_cache(
                owner_id,cache_key,provider,model,configuration_version,response,expires_at
            ) VALUES ('synthetic-owner',?,'ollama','synthetic-local','test-v1','synthetic response',
                      unixepoch()+60)
        """, (b"k" * 32,))
        conn.execute("""
            INSERT INTO billing_subscriptions(
                id,owner_id,plan_id,status,payment_provider,current_period_start,current_period_end
            ) VALUES('synthetic-subscription','synthetic-owner','plan_free','active','disabled',
                     unixepoch(),unixepoch()+2592000)
        """)
        conn.execute("""
            INSERT INTO billing_credit_journals(
                id,owner_id,idempotency_key,event_type,description
            ) VALUES('synthetic-journal','synthetic-owner','restore-test','operator_adjustment',
                     'synthetic restore entry')
        """)
        conn.execute("""
            INSERT INTO billing_credit_entries(
                owner_id,journal_id,debit_account,credit_account,amount
            ) VALUES('synthetic-owner','synthetic-journal','operator_adjustment',
                      'customer_wallet',11)
        """)
        conn.execute("""
            INSERT INTO billing_synthetic_provider_intents(
                id,owner_id,provider,operation,idempotency_key,request_sha256
            ) VALUES('0123456789abcdef0123456789abcdef','synthetic-owner','stripe','checkout',
                     'synthetic-checkout-idempotency','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa')
        """)
        schema.verify_integrity(conn)

    snapshot14, restored14 = tmp_path / "synthetic-v14.snapshot", tmp_path / "restored-v14.db"
    backup(upgraded, snapshot14)
    verify(snapshot14)
    with pytest.raises(ValueError, match="restore"):
        rollback(snapshot14, tmp_path / "unsafe-v14-rollback.db")
    restore(snapshot14, restored14)
    with Database(restored14).read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 27
        assert conn.execute("""
            SELECT execution_mode FROM ai_model_preferences WHERE owner_id='synthetic-owner'
        """).fetchone()[0] == "local_only"
        assert conn.execute("""
            SELECT availability FROM ai_models
            WHERE owner_id='synthetic-owner' AND model='synthetic-local'
        """).fetchone()[0] == "unverified"
        assert conn.execute("""
            SELECT length(ciphertext) FROM ai_provider_credentials
            WHERE owner_id='synthetic-owner' AND provider='openai'
        """).fetchone()[0] == 29
        assert conn.execute("""
            SELECT response FROM ai_response_cache WHERE owner_id='synthetic-owner'
        """).fetchone()[0] == "synthetic response"
        assert conn.execute("""
            SELECT amount FROM billing_credit_entries
            WHERE owner_id='synthetic-owner' AND journal_id='synthetic-journal'
        """).fetchone()[0] == 11
        assert conn.execute("""
            SELECT status FROM billing_subscriptions
            WHERE owner_id='synthetic-owner' AND id='synthetic-subscription'
        """).fetchone()[0] == "active"
        assert tuple(conn.execute("""
            SELECT provider,state,network_attempts
            FROM billing_synthetic_provider_intents
            WHERE owner_id='synthetic-owner'
        """).fetchone()) == ("stripe", "not_submitted", 0)
        assert conn.execute("""
            SELECT count(*) FROM billing_provider_operation_events
        """).fetchone()[0] == 0
        schema.verify_integrity(conn)
    verify(snapshot14)


def test_schema8_snapshot_rolls_back_and_upgrades_to_schema14_in_isolation(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "synthetic-v8.db", tmp_path / "synthetic-v8.snapshot"
    with monkeypatch.context() as v8:
        v8.setattr(schema, "REVISIONS", schema.REVISIONS[:8])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            conn.execute("""
                INSERT INTO customers(id,email,password_hash)
                VALUES('synthetic-v8-owner','v8@test.invalid','synthetic-hash')
            """)
    backup(source, snapshot)
    verify(snapshot)

    rolled_back = tmp_path / "rolled-back-v8.db"
    rollback(snapshot, rolled_back)
    with closing(sqlite3.connect(rolled_back)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 8
        assert conn.execute("""
            SELECT id FROM customers WHERE id='synthetic-v8-owner'
        """).fetchone()[0] == "synthetic-v8-owner"
        assert conn.execute("""
            SELECT count(*) FROM sqlite_schema
            WHERE type='table' AND name='billing_plans'
        """).fetchone()[0] == 0

    upgraded = tmp_path / "synthetic-v14-from-v8.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 27
        assert conn.execute("""
            SELECT id FROM billing_plans WHERE slug='free'
        """).fetchone()[0] == "plan_free"
        assert conn.execute("""
            SELECT id FROM customers WHERE id='synthetic-v8-owner'
        """).fetchone()[0] == "synthetic-v8-owner"
        schema.verify_integrity(conn)


def test_revision13_keeps_existing_deliverables_and_their_guards(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v12.db", tmp_path / "v12.snapshot"
    guards = """SELECT type,name,replace(sql,'"','') FROM sqlite_schema
        WHERE tbl_name='workflow_deliverables' AND type IN ('index','trigger') AND sql IS NOT NULL
        ORDER BY name"""
    insert = """INSERT INTO workflow_deliverables(
            id,owner_id,workflow_id,task_id,file_id,agent,format,content_type,size,sha256,criteria_json,accepted
        ) VALUES (?,?,'w','t','f','Writer',?,'text/plain',4,?,'["Clear"]',1)"""
    with monkeypatch.context() as v12:
        v12.setattr(schema, "REVISIONS", schema.REVISIONS[:12])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            for owner in ("a", "b"):
                Customers(conn).create(owner, f"{owner}@test.invalid", "unused")
            conn.execute("""INSERT INTO workflows(id,owner_id,objective,analysis_json,plan_json,deadline_at)
                VALUES ('w','a','Objective','{}','{}',unixepoch()+60)""")
            Tasks(conn, "a").create(Task(id="t", title="T", owner_id="a", assigned_to="Writer"), workflow_id="w")
            conn.execute("INSERT INTO customer_files(id,owner_id,name,content) VALUES ('f','a','a.md',?)", (b"text",))
            conn.execute(insert, ("d", "a", "md", "0" * 64))
            before = conn.execute("SELECT * FROM workflow_deliverables").fetchall()
            rules = conn.execute(guards).fetchall()
    backup(source, snapshot)
    upgraded = tmp_path / "v13.db"
    migrate(snapshot, upgraded, approved=True)
    db = Database(upgraded)
    with db.transaction() as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM workflow_deliverables")] == before
        assert [tuple(row) for row in conn.execute(guards) if row[1] != "workflow_deliverables_closed"] == rules
        assert len(rules) == 3
        conn.execute("UPDATE workflow_deliverables SET format='html'")
    with pytest.raises(sqlite3.IntegrityError, match="Owner cannot change"), db.transaction() as conn:
        conn.execute("UPDATE workflow_deliverables SET owner_id='b'")
    with pytest.raises(sqlite3.IntegrityError, match="Invalid deliverable owner"), db.transaction() as conn:
        conn.execute(insert, ("x", "b", "md", "0" * 64))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"), db.transaction() as conn:
        conn.execute("UPDATE workflow_deliverables SET format='exe'")
    with db.transaction() as conn:
        conn.execute("DELETE FROM customer_files WHERE id='f'")
        assert conn.execute("SELECT count(*) FROM workflow_deliverables").fetchone()[0] == 0


def test_revision14_adds_employees_without_touching_custom_ones(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v13.db", tmp_path / "v13.snapshot"
    rows = "SELECT owner_id,name,role,goal,instructions,provider,timeout_seconds,paused,specialty FROM agents"
    with monkeypatch.context() as v13:
        v13.setattr(schema, "REVISIONS", schema.REVISIONS[:13])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            for owner in ("a", "b"):
                Customers(conn).create(owner, f"{owner}@test.invalid", "unused")
            # Customer a already has an employee whose name a new one would use.
            conn.execute("""INSERT INTO agents(owner_id,name,role,goal,specialty,instructions)
                VALUES ('a','developer','My own','Keep me','analyst','Private notes')""")
            conn.execute("UPDATE agents SET paused=1,timeout_seconds=200 WHERE owner_id='b' AND name='Writer'")
            Tasks(conn, "a").create(Task(id="t", title="T", owner_id="a", assigned_to="developer"))
            before = {tuple(row) for row in conn.execute(rows)}
    backup(source, snapshot)
    upgraded = tmp_path / "v14.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        after = {tuple(row) for row in conn.execute(rows)}
        assert before <= after
        assert {(row[0], row[1], row[8]) for row in after - before} == {
            *((owner, name, specialty) for owner in ("a", "b") for name, specialty in (
                ("QA Engineer", "qa"), ("Project Manager", "project_manager"),
                ("Marketer", "marketer"), ("Sales", "sales"))),
            ("b", "Developer", "developer"),
        }
        assert conn.execute("SELECT state FROM agent_status WHERE owner_id='a' AND name='Developer'").fetchone()[0] == "assigned"
        # A workspace made after the upgrade matches one that was upgraded.
        Customers(conn).create("c", "c@test.invalid", "unused")
        profile = "SELECT name,role,goal,specialty FROM agents WHERE owner_id=? ORDER BY name"
        conn.execute("UPDATE agents SET paused=0,timeout_seconds=90 WHERE owner_id='b'")
        assert [tuple(r) for r in conn.execute(profile, ("c",))] == [tuple(r) for r in conn.execute(profile, ("b",))]
    for value in ("", "Developer", "x; drop", "a" * 33):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"), Database(upgraded).transaction() as conn:
            conn.execute("UPDATE agents SET specialty=? WHERE owner_id='c' AND name='Writer'", (value,))


def test_revision15_raises_the_file_limit_and_keeps_linked_files(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v14.db", tmp_path / "v14.snapshot"
    with monkeypatch.context() as v14:
        v14.setattr(schema, "REVISIONS", schema.REVISIONS[:14])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            Customers(conn).create("a", "a@test.invalid", "unused")
            for name, content in (("one.bin", bytes(range(256))), ("full.bin", b"x" * 1048576)):
                conn.execute("INSERT INTO customer_files(id,owner_id,name,content) VALUES (?,'a',?,?)",
                             (name, name, content))
            conn.execute("""INSERT INTO workflows(id,owner_id,objective,analysis_json,plan_json,deadline_at)
                VALUES ('w','a','x','{}','{}',1)""")
            Tasks(conn, "a").create(Task(id="t", title="T", owner_id="a"))
            conn.execute("""INSERT INTO workflow_deliverables(
                    id,owner_id,workflow_id,task_id,file_id,agent,format,content_type,size,sha256,criteria_json)
                VALUES ('d','a','w','t','one.bin','Writer','zip','application/zip',256,?,'[]')""", ("0" * 64,))
            rows = "SELECT id,owner_id,name,content,created_at FROM customer_files ORDER BY id"
            before = [tuple(row) for row in conn.execute(rows)]
    backup(source, snapshot)
    upgraded = tmp_path / "v15.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        assert [tuple(row) for row in conn.execute(rows)] == before
        assert conn.execute("SELECT file_id FROM workflow_deliverables").fetchone()[0] == "one.bin"
        conn.execute("UPDATE customer_files SET content=zeroblob(10485760) WHERE id='one.bin'")
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    for value in ("zeroblob(10485761)", "'text'"):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"), Database(upgraded).transaction() as conn:
            conn.execute(f"UPDATE customer_files SET content={value}")


def test_revision16_adds_connected_apps_and_keeps_everything_else(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v15.db", tmp_path / "v15.snapshot"
    with monkeypatch.context() as v15:
        v15.setattr(schema, "REVISIONS", schema.REVISIONS[:15])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            Customers(conn).create("a", "a@test.invalid", "unused")
            conn.execute("INSERT INTO customer_files(id,owner_id,name,content) VALUES ('f','a','f.txt',?)", (b"kept",))
            old = {row[0]: row[1] for row in conn.execute(
                "SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name<>'customers'")}
    backup(source, snapshot)
    upgraded = tmp_path / "v16.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        new = {row[0]: row[1] for row in conn.execute(
            "SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name<>'customers'")}
        assert old.items() <= new.items()
        assert {"app_connections", "app_tools", "app_sign_ins", "app_actions"} <= set(new)
        assert conn.execute("SELECT content FROM customer_files").fetchone()[0] == b"kept"
        conn.execute("""INSERT INTO app_connections(id,owner_id,name,host,auth,key_version,ciphertext)
            VALUES (?,'a','crm','crm.example.com','none',1,zeroblob(40))""", ("CON-" + "0" * 32,))
        schema.verify_integrity(conn)


def test_revision17_adds_automations_and_keeps_connected_apps(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v16.db", tmp_path / "v16.snapshot"
    with monkeypatch.context() as v16:
        v16.setattr(schema, "REVISIONS", schema.REVISIONS[:16])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            Customers(conn).create("a", "a@test.invalid", "unused")
            conn.execute("""INSERT INTO app_connections(id,owner_id,name,host,auth,key_version,ciphertext)
                VALUES (?,'a','crm','crm.example.com','none',1,zeroblob(40))""", ("CON-" + "0" * 32,))
    backup(source, snapshot)
    upgraded = tmp_path / "v17.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).read() as conn:
        assert conn.execute("SELECT name FROM app_connections").fetchone()[0] == "crm"
        assert not conn.execute("SELECT count(*) FROM automations").fetchone()[0]
        schema.verify_integrity(conn)


def test_revision18_adds_computer_proposals_and_keeps_automations(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v17.db", tmp_path / "v17.snapshot"
    with monkeypatch.context() as v17:
        v17.setattr(schema, "REVISIONS", schema.REVISIONS[:17])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            Customers(conn).create("a", "a@test.invalid", "unused")
            old = {row[0]: row[1] for row in conn.execute(
                "SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name<>'customers'")}
    backup(source, snapshot)
    upgraded = tmp_path / "v18.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).read() as conn:
        new = {row[0]: row[1] for row in conn.execute(
            "SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name<>'customers'")}
        assert old.items() <= new.items() and "computer_proposals" in new
        assert conn.execute("SELECT id FROM customers").fetchone()[0] == "a"
        schema.verify_integrity(conn)


def test_revision19_keeps_step_lists_and_adds_recordings_and_rules(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v18.db", tmp_path / "v18.snapshot"
    with monkeypatch.context() as v18:
        v18.setattr(schema, "REVISIONS", schema.REVISIONS[:18])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            Customers(conn).create("a", "a@test.invalid", "unused")
            # The task and the device are not part of this check.
            conn.execute("PRAGMA defer_foreign_keys=ON")
            conn.execute("""
                INSERT INTO devices(id,owner_id,device_id,device_name,token_hash,status,created_at)
                VALUES ('d','a','11111111-1111-4111-8111-111111111111','Laptop',?,'active',1)
            """, ("0" * 64,))
            conn.execute("""
                INSERT INTO workflows(id,owner_id,objective,analysis_json,plan_json,deadline_at)
                VALUES ('WF-1','a','o','{}','{"tasks":[]}',1)
            """)
            conn.execute("""
                INSERT INTO tasks(id,owner_id,title,description,assigned_to,workflow_id,idempotency_key)
                VALUES ('TASK-1','a','t','d','Writer','WF-1','k')
            """)
            conn.execute("""
                INSERT INTO computer_proposals(id,owner_id,workflow_id,task_id,device_record_id,round,goal,steps_json,digest)
                VALUES (?,'a','WF-1','TASK-1','d',1,'g','[]',?)
            """, ("CMP-" + "0" * 32, "0" * 64))
    backup(source, snapshot)
    upgraded = tmp_path / "v19.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        assert tuple(conn.execute("SELECT goal,status,rule_id FROM computer_proposals").fetchone()) == ("g", "waiting", None)
        assert conn.execute("SELECT count(*) FROM computer_recordings").fetchone()[0] == 0
        conn.execute("""INSERT INTO computer_rules(id,owner_id,device_record_id,kind,label,hosts_json,created_at,expires_at)
            VALUES (?,'a','d','looking','g','[]',1,2)""", ("RUL-" + "0" * 32,))
        for change in ("expires_at=expires_at+1", "kind='exact'", "hosts_json='[1]'", "owner_id='b'"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE computer_rules SET " + change)
        schema.verify_integrity(conn)


def test_revision20_adds_account_deletion_and_keeps_accounts(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v19.db", tmp_path / "v19.snapshot"
    with monkeypatch.context() as v19:
        v19.setattr(schema, "REVISIONS", schema.REVISIONS[:19])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            for owner in "ab":
                Customers(conn).create(owner, owner + "@test.invalid", "unused")
    backup(source, snapshot)
    upgraded = tmp_path / "v20.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        assert [tuple(row) for row in conn.execute("SELECT id,is_active,deleted_at FROM customers ORDER BY id")] == [
            ("a", 1, None), ("b", 1, None)]
        conn.execute("UPDATE customers SET deleted_at=1,is_active=0 WHERE id='a'")
        for change in ("is_active=1", "email='x@test.invalid'", "deleted_at=NULL"):
            with pytest.raises(sqlite3.IntegrityError, match="Account is deleted"):
                conn.execute(f"UPDATE customers SET {change} WHERE id='a'")
        # Work that ends late cannot bring data back into the account.
        for owner in "ab":
            conn.execute("INSERT INTO projects(id,owner_id,name,goal) VALUES (?,?,'n','g')", ("P-" + owner, owner))
        assert [row[0] for row in conn.execute("SELECT id FROM projects")] == ["P-b"]
        schema.verify_integrity(conn)


def test_revision21_adds_spending_limits_and_protects_them(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v20.db", tmp_path / "v20.snapshot"
    with monkeypatch.context() as v20:
        v20.setattr(schema, "REVISIONS", schema.REVISIONS[:20])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            for owner in "ab":
                Customers(conn).create(owner, owner + "@test.invalid", "unused")
    backup(source, snapshot)
    upgraded = tmp_path / "v21.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        conn.execute("INSERT INTO ai_spending_limits(owner_id,customer_micros) VALUES ('a',5)")
        add = "INSERT INTO ai_spending(owner_id,member_id,month,kind,cost_micros) VALUES (?,?,'2027-01','Writer',?)"
        conn.execute(add, ("a", "a", 3))
        for change in ("INSERT INTO ai_spending_limits(owner_id,customer_micros) VALUES ('b',-1)",
                       "UPDATE ai_spending SET cost_micros=-1", "UPDATE ai_spending SET owner_id='b'"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(change)
        conn.execute("UPDATE customers SET deleted_at=1,is_active=0 WHERE id='b'")
        conn.execute(add, ("b", "b", 3))
        assert [tuple(row) for row in conn.execute("SELECT owner_id,cost_micros FROM ai_spending")] == [("a", 3)]
        schema.verify_integrity(conn)


def test_revision22_adds_emails_about_work(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v21.db", tmp_path / "v21.snapshot"
    with monkeypatch.context() as v21:
        v21.setattr(schema, "REVISIONS", schema.REVISIONS[:21])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            for owner in "ab":
                Customers(conn).create(owner, owner + "@test.invalid", "unused")
    backup(source, snapshot)
    upgraded = tmp_path / "v22.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        conn.execute("INSERT INTO email_settings(owner_id) VALUES ('a')")
        add = "INSERT INTO email_updates(owner_id,kind,subject_id,due_at) VALUES (?,'workflow','w',1)"
        conn.execute(add, ("a",))
        for change in ("UPDATE email_settings SET work_updates=2", "UPDATE email_updates SET state='sent'",
                       "UPDATE email_updates SET owner_id='b'", add.replace("?", "'a'")):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(change)
        conn.execute("UPDATE customers SET deleted_at=1,is_active=0 WHERE id='b'")
        conn.execute(add, ("b",))
        assert [row[0] for row in conn.execute("SELECT owner_id FROM email_updates")] == ["a"]
        schema.verify_integrity(conn)


def test_revision23_adds_two_step_sign_in_and_leaves_it_off(tmp_path, monkeypatch):
    import two_step
    source, snapshot = tmp_path / "v22.db", tmp_path / "v22.snapshot"
    with monkeypatch.context() as v22:
        v22.setattr(schema, "REVISIONS", schema.REVISIONS[:22])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            for owner in "ab":
                Customers(conn).create(owner, owner + "@test.invalid", "unused")
    backup(source, snapshot)
    upgraded = tmp_path / "v23.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        assert not two_step.enabled(conn, "a")
        secret = two_step.start(conn, "a", "a@test.invalid")["secret"]
        codes = two_step.confirm(conn, "a", two_step._code(secret, int(time.time()) // 30))
        assert two_step.enabled(conn, "a") and two_step.check(conn, "a", codes[0]) == "recovery"
        for change in ("UPDATE two_step_sign_in SET last_step=1", "UPDATE two_step_sign_in SET owner_id='b'",
                       "UPDATE two_step_recovery_codes SET used_at=NULL"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(change)
        schema.verify_integrity(conn)


def test_revision24_shares_nothing_of_existing_teams(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v23.db", tmp_path / "v23.snapshot"
    with monkeypatch.context() as v23:
        v23.setattr(schema, "REVISIONS", schema.REVISIONS[:23])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            for owner in "ab":
                Customers(conn).create(owner, owner + "@test.invalid", "unused")
            conn.execute("INSERT INTO organizations(id,owner_id,name) VALUES ('o','a','Team')")
            conn.execute("INSERT INTO organization_members(owner_id,organization_id,member_id,role) "
                         "VALUES ('a','o','a','owner'),('a','o','b','member')")
            conn.execute("INSERT INTO customer_files(id,owner_id,name) VALUES ('f','b','note')")
    backup(source, snapshot)
    upgraded = tmp_path / "v24.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        assert conn.execute("SELECT count(*) FROM team_shares").fetchone()[0] == 0
        conn.execute("INSERT INTO team_shares(id,owner_id,team_owner_id,organization_id,file_id) "
                     "VALUES (?,'b','a','o','f')", ("1" * 32,))
        conn.execute("DELETE FROM organization_members WHERE member_id='b'")
        assert conn.execute("SELECT count(*) FROM team_shares").fetchone()[0] == 0
        schema.verify_integrity(conn)


def test_revision25_records_no_consent_for_existing_customers(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v24.db", tmp_path / "v24.snapshot"
    with monkeypatch.context() as v24:
        v24.setattr(schema, "REVISIONS", schema.REVISIONS[:24])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            Customers(conn).create("a", "a@test.invalid", "unused")
    backup(source, snapshot)
    upgraded = tmp_path / "v25.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        assert conn.execute("SELECT count(*) FROM legal_acceptances").fetchone()[0] == 0
        conn.execute("INSERT INTO legal_acceptances(owner_id,version) VALUES ('a',?)", ("1" * 32,))
        schema.verify_integrity(conn)


def test_revision26_adds_support_requests(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v25.db", tmp_path / "v25.snapshot"
    with monkeypatch.context() as v25:
        v25.setattr(schema, "REVISIONS", schema.REVISIONS[:25])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            for owner in "ab":
                Customers(conn).create(owner, owner + "@test.invalid", "unused")
    backup(source, snapshot)
    upgraded = tmp_path / "v26.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        conn.execute("INSERT INTO support_requests(id,owner_id,subject) VALUES (?,'a','Help')", ("1" * 32,))
        add = "INSERT INTO support_messages(owner_id,request_id,author,body) VALUES (?,?,'customer','Hello')"
        conn.execute(add, ("a", "1" * 32))
        for change, values in ((add, ("b", "1" * 32)), ("UPDATE support_messages SET body='x'", ()),
                               ("UPDATE support_requests SET owner_id='b'", ())):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(change, values)
        schema.verify_integrity(conn)


def test_revision27_adds_ratings_of_finished_work(tmp_path, monkeypatch):
    source, snapshot = tmp_path / "v26.db", tmp_path / "v26.snapshot"
    with monkeypatch.context() as v26:
        v26.setattr(schema, "REVISIONS", schema.REVISIONS[:26])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            for owner in "ab":
                Customers(conn).create(owner, owner + "@test.invalid", "unused")
            conn.execute("INSERT INTO tasks(id,title,owner_id) VALUES ('t','Report','a')")
    backup(source, snapshot)
    upgraded = tmp_path / "v27.db"
    migrate(snapshot, upgraded, approved=True)
    with Database(upgraded).transaction() as conn:
        add = "INSERT INTO task_ratings(owner_id,task_id,agent,good) VALUES (?,?,?,?)"
        for values in (("b", "t", "Writer", 1), ("a", "t", "Nobody", 1), ("a", "t", "Writer", 2)):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(add, values)
        conn.execute(add, ("a", "t", "Writer", 1))
        conn.execute("DELETE FROM tasks WHERE id='t'")
        assert conn.execute("SELECT count(*) FROM task_ratings").fetchone()[0] == 0
        schema.verify_integrity(conn)
