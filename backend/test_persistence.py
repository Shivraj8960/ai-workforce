"""Functional tests using real on-disk SQLite, FastAPI and password verifiers."""

import json
import os
import secrets
import sqlite3
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import bcrypt
import pytest
from fastapi.testclient import TestClient

import agent_executor
import main
import providers
from auth import verify_password
from computer_agent.approval_store import PersistentApprovalManager
from computer_agent.permissions import ActionCategory, PolicyError
from database import Database
from database.repositories import Agents, Conflict, Customers, History, Memory, NotFound, Projects
from database.schema import VERSION, verify_integrity
from database.tasks import Tasks
from models import Task
from research_report import build_research_task_plan


@pytest.fixture
def app_env(monkeypatch):
    monkeypatch.setenv("NEX_ENV", "production")
    monkeypatch.setenv("NEX_ALLOW_PUBLIC_REGISTRATION", "true")
    for key in ("NEX_API_KEY", "NEX_JWT_SECRET", "NEX_RATE_LIMIT_SECRET"):
        monkeypatch.setenv(key, secrets.token_hex(32))
    monkeypatch.setenv("NEX_SMTP_HOST", "smtp.synthetic.invalid")
    monkeypatch.setenv("NEX_SMTP_PORT", "587")
    monkeypatch.setenv("NEX_SMTP_SECURITY", "starttls")
    monkeypatch.delenv("NEX_SMTP_USER", raising=False)
    monkeypatch.delenv("NEX_SMTP_PASSWORD", raising=False)
    monkeypatch.setenv("NEX_SMTP_FROM", "nex-test@test.invalid")
    monkeypatch.setenv("NEX_AI_PROVIDER", "compatible")
    monkeypatch.setenv(
        "NEX_AI_OPENAI_COMPAT_BASE_URL", "https://model.synthetic.invalid/v1",
    )
    monkeypatch.setenv(
        "NEX_AI_OPENAI_COMPAT_API_KEY", "synthetic-compatible-key-never-contacted",
    )
    monkeypatch.setenv("NEX_AI_OPENAI_COMPAT_MODEL", "synthetic-model")


@pytest.fixture
def store(app_env):
    main.init_db()
    db = main.database()
    with db.transaction() as conn:
        for owner in ("a", "b"):
            Customers(conn).create(owner, f"{owner}@test.invalid", "unused")
    return db


def headers(owner):
    return {"Authorization": "Bearer " + main.create_access_token(owner)}


def test_registration_projects_workforce_and_restart(app_env, monkeypatch):
    monkeypatch.setenv("NEX_REQUIRE_EMAIL_VERIFICATION", "false")
    credentials = {"email": "New@Test.invalid", "password": secrets.token_urlsafe(24)}
    with TestClient(main.app) as client:
        registered = client.post("/auth/register", json=credentials)
        assert registered.status_code == 201
        data = registered.json()
        assert data.keys() == {"customer", "access_token", "token_type", "expires_in", "status",
                               "refresh_token", "session_expires_at"}
        assert data["customer"].keys() == {"email", "id"}
        assert data["expires_in"] == 1800 and data["token_type"] == "bearer"
        assert client.post("/auth/register", json=credentials).status_code == 409
        auth = {"Authorization": "Bearer " + data["access_token"]}
        assert client.get("/employees", headers=auth).json()["total_employees"] == 11
        agent = {"name": "Archivist", "role": "keeper", "goal": "Organize"}
        assert client.post("/employees", headers=auth, json=agent).json()["employee"] == agent
        assert client.post("/employees", headers=auth, json={**agent, "name": "ARCHIVIST"}).status_code == 409
        project = client.post("/projects", headers=auth, json={
            "name": "A project", "goal": "A goal", "owner_id": "another",
        }).json()["project"]
        assert project["owner_id"] == data["customer"]["id"]
        report = client.post("/research/report-plan", headers=auth, json={
            "goal": "Review", "project_id": project["id"],
        }).json()
        tasks = report["plan"]["tasks"]
        assert tasks[2]["dependencies"] == [tasks[0]["id"], tasks[1]["id"]]
        assert client.post(f"/tasks/{tasks[2]['id']}/execute", headers=auth).status_code == 409
        assert client.get("/tasks", headers={"X-API-Key": os.environ["NEX_API_KEY"]}).status_code == 401
        assert client.get("/tasks", headers={"Authorization": "Bearer invalid"}).status_code == 401

    with TestClient(main.app) as restarted:
        assert restarted.post("/auth/login", json=credentials).status_code == 200
        assert restarted.get("/employees", headers=auth).json()["employees"][-1] == agent
        assert restarted.get("/workforce", headers=auth).json() == {
            "employees": 12, "database": "SQLite",
            "tasks": {"total": 3, "pending": 3, "running": 0, "completed": 0},
        }
        response = restarted.get("/projects/" + project["id"], headers=auth).json()
        assert response["tasks"] == tasks and response["progress_percent"] == 0
        assert restarted.get("/projects", headers=auth).json()["projects"][0]["total_tasks"] == 3
        assert restarted.get("/tasks", headers=auth).json()["tasks"] == tasks
        assert all("run_id" not in task and "approval_consumed_at" not in task for task in tasks)


def test_bcrypt_login_inactive_accounts_and_redaction(store):
    password = secrets.token_urlsafe(20)
    digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()
    for prefix in ("$2a$", "$2b$", "$2y$"):
        assert verify_password(password, prefix + digest[4:])
    assert not verify_password(password, "malformed")
    assert not verify_password("a" * 73, bcrypt.hashpw(b"a" * 72, bcrypt.gensalt(4)).decode())
    with store.transaction() as conn:
        Customers(conn).update("a", password_hash=digest)
    with TestClient(main.app) as client:
        body = {"email": "A@test.invalid", "password": password}
        assert client.post("/auth/login", json={**body, "password": password + "x"}).status_code == 401
        invalid = client.post("/auth/register", json={**body, "password": password[:8]})
        assert invalid.status_code == 422 and "input" not in invalid.json()["detail"][0]
        response = client.post("/auth/login", json=body)
        assert response.status_code == 200
        auth = {"Authorization": "Bearer " + response.json()["access_token"]}
        assert client.get("/tasks", headers=auth).status_code == 200
        with store.transaction() as conn:
            Customers(conn).deactivate("a")
        assert client.get("/tasks", headers=auth).status_code == 401
        assert client.post("/auth/login", json=body).status_code == 401


def test_integrated_security_stores_and_account_revocation(store, monkeypatch):
    with TestClient(main.app) as client:
        auth = headers("a")
        code = client.post("/computer/agent/pairing-codes", headers=auth).json()["pairing_code"]
        pair = {"pairing_code": code, "device_id": str(uuid.uuid4()), "device_name": "Synthetic"}
        device = client.post("/computer/agent/pair", json=pair).json()
        assert client.post("/computer/agent/pair", json=pair).status_code == 401
        assert client.get("/computer/agent/devices", headers=headers("b")).json() == {"devices": []}
        assert client.get("/tasks", headers={"Authorization": "Bearer " + device["device_token"]}).status_code == 401
        action = client.post("/computer/actions/request", headers=auth, json={"app": "firefox"}).json()
        route = "/computer/actions/" + action["request_id"]
        assert client.post(route + "/approve", headers=headers("b")).status_code == 404
        assert client.post(route + "/approve", headers=auth).status_code == 200
        assert client.post(route + "/execute", headers=auth, json={"app": "firefox"}).status_code == 409

    with TestClient(main.app) as client:
        registry = main.get_device_registry()
        assert registry.authenticate_device(device["device_token"])["owner_id"] == "a"
        events = client.get("/computer/audit", headers=auth).json()["events"]
        assert [e["event"] for e in events] == ["pending", "approved"]
        assert client.get("/computer/audit", headers=headers("b")).json()["events"] == []
        with store.transaction() as conn:
            Customers(conn).deactivate("a")
        assert registry.authenticate_device(device["device_token"]) is None
        manager = PersistentApprovalManager(database=store)
        assert manager.audit_events("a")[-1]["event"] == "expired"
        with pytest.raises(PolicyError):
            manager.consume(action["request_id"], "a", "open_app", ActionCategory.LOCAL, {"app": "firefox"})


def test_cross_tenant_writes_and_constraints(store):
    with store.transaction() as conn:
        Projects(conn, "a").create("p", "One", "Goal")
        Agents(conn, "a").create("Private", "Research", "Goal")
        Tasks(conn, "a").create(Task(id="t", title="One", owner_id="a", assigned_to="Writer"))
        assert len(Agents(conn, "b").list()) == 11
    for query in (
        "INSERT INTO tasks(id, title, owner_id, project_id) VALUES('other','X','b','p')",
        "INSERT INTO tasks(id, title, owner_id, assigned_to) VALUES('other','X','b','Private')",
        """INSERT INTO tasks(id, title, owner_id, dependencies) VALUES('other','X','b','["t"]')""",
        """UPDATE tasks SET dependencies='["t"]' WHERE id='t'""",
        """UPDATE tasks SET dependencies='[42]' WHERE id='t'""",
        "UPDATE tasks SET owner_id='b' WHERE id='t'",
        "UPDATE projects SET owner_id='b' WHERE id='p'",
        "INSERT INTO agent_memory(owner_id,task_id,agent,memory) VALUES('b','t','Writer','x')",
        "INSERT INTO execution_history(owner_id,task_id,attempt,status) VALUES('b','t',1,'failed')",
        "INSERT INTO audit_events(owner_id,event,resource_id) VALUES('missing','x','x')",
    ):
        with pytest.raises(sqlite3.IntegrityError), store.transaction() as conn:
            conn.execute(query)
    with store.read() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == VERSION
        assert not Tasks(conn, "b").list()
        assert not Projects(conn, "b").list()
        assert not History(conn, "b").for_agent("Writer")
        verify_integrity(conn)


def test_repository_edits_and_deletes_respect_owner(store):
    with store.transaction() as conn:
        agents = Agents(conn, "a")
        agents.create("Custom", "Role", "Goal")
        assert agents.update("custom", "Revised", "Goal")["role"] == "Revised"
        projects = Projects(conn, "a")
        projects.create("p", "Project", "Goal")
        assert projects.update("p", "Edited", "Goal", "active")["name"] == "Edited"
        tasks = Tasks(conn, "a")
        for name in ("first", "second", "last"):
            tasks.create(Task(id=name, title=name, project_id="p", owner_id="a", assigned_to="Custom"))
        last = tasks.get("last")
        last.dependencies = ["first", "second"]
        tasks.update(last)
        last.dependencies = ["second", "first"]
        tasks.update(last)
        last.dependencies = ["second"]
        tasks.update(last)
        assert [r[0] for r in conn.execute("SELECT depends_on FROM task_dependencies")] == ["second"]
        history, memory = History(conn, "a"), Memory(conn, "a")
        h = history.append("first", {"agent": "Custom", "status": "failed"})
        m = memory.append("Custom", "first", "remember")
        assert history.update_analysis(h, {"reason": "retry"}, "retry")
        assert memory.update(m, "new")
        assert memory.get(m)["memory"] == "new"
        assert history.get(h)["recovery"] == "retry"
        assert not History(conn, "b").delete(h)
        assert not Memory(conn, "b").update(m, "invalid")
        for repo, key in ((Tasks, "first"), (Projects, "p"), (Agents, "Custom")):
            with pytest.raises(NotFound):
                repo(conn, "b").delete(key)
        assert history.delete(h) and memory.delete(m)
        for name in ("last", "second", "first"):
            tasks.delete(name)
        agents.delete("Custom")
        projects.delete("p")
        verify_integrity(conn)


def test_plan_concurrency_cycle_and_transaction_rollback(store):
    def create(index):
        owner = "ab"[index % 2]
        with store.transaction() as conn:
            return Tasks(conn, owner).create_plan(build_research_task_plan("Test"), None)

    with ThreadPoolExecutor(max_workers=6) as pool:
        plans = list(pool.map(create, range(12)))
    assert len({t.id for plan in plans for t in plan}) == 36
    for plan in plans:
        assert plan[2].dependencies == [plan[0].id, plan[1].id]
    with pytest.raises(sqlite3.IntegrityError), store.transaction() as conn:
        items = build_research_task_plan("cycle")
        items[0]["dependencies"] = [3]
        Tasks(conn, "a").create_plan(items, None)
    with store.read() as conn:
        assert conn.execute("SELECT last_number FROM task_sequence").fetchone()[0] == 36
        assert conn.execute("SELECT count(*) FROM task_dependencies").fetchone()[0] == 36
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 36
        verify_integrity(conn)


def test_atomic_result_failure_and_fresh_decision(store, monkeypatch):
    with store.transaction() as conn:
        Tasks(conn, "a").create(Task(id="once", owner_id="a", title="Approved",
                                     assigned_to="Writer", approval_status="approved"))
        conn.execute("""
            CREATE TRIGGER fail_memory BEFORE INSERT ON agent_memory BEGIN
                SELECT RAISE(ABORT, 'synthetic write failure');
            END
        """)
    calls = []

    def provider(*args):
        calls.append(args)
        return {"status": "completed", "agent": "writer", "result": "Finished"}

    monkeypatch.setattr(main, "execute_agent", provider)
    with TestClient(main.app) as client:
        route = "/tasks/once"
        auth = headers("a")
        assert client.post(route + "/execute", headers=auth).status_code == 500
        assert client.post(route + "/execute", headers=auth).status_code == 409
        assert len(calls) == 1
        with store.transaction() as conn:
            assert Tasks(conn, "a").get("once").status == "failed"
            assert not Memory(conn, "a").recent("writer")
            assert [e["status"] for e in History(conn, "a").for_task("once")] == ["failed"]
            conn.execute("DROP TRIGGER fail_memory")
        assert client.post(route + "/approve", headers=auth).status_code == 200
        response = client.post(route + "/execute", headers=auth).json()
        assert json.loads(response["result"])["result"] == "Finished"
        assert client.post(route + "/execute", headers=auth).status_code == 409
        assert client.get(route + "/history", headers=auth).json()["total_executions"] == 2
        assert client.get("/agents/Writer/memory", headers=auth).json()["total_memories"] == 1
        assert client.get("/agents/Writer/history", headers=headers("b")).json()["history"] == []
        assert len(calls) == 2


def test_provider_exceptions_do_not_leak_or_strand_claims(store, monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("sensitive provider detail")

    # execute_agent now invokes providers.generate directly; patching the old
    # provider-specific compatibility helpers never reached the request path.
    monkeypatch.setattr(providers, "generate", unavailable)
    with store.transaction() as conn:
        Tasks(conn, "a").create(Task(id="io", title="IO", owner_id="a", assigned_to="Writer"))
    with TestClient(main.app) as client:
        response = client.post("/tasks/io/execute", headers=headers("a"))
        assert response.status_code == 200
        assert response.json()["task"]["status"] == "failed"
        assert "sensitive" not in response.text
        assert json.loads(response.json()["result"])["result"].startswith("No enabled AI model")

        monkeypatch.setattr(agent_executor, "_execute_agent_once", unavailable)
        assert client.post("/tasks/io/execute", headers=headers("a")).status_code == 200
        monkeypatch.setattr(main, "execute_agent", unavailable)
        assert client.post("/tasks/io/execute", headers=headers("a")).status_code == 500
        history = client.get("/tasks/io/history", headers=headers("a"))
        assert history.json()["total_executions"] == 3
        assert "sensitive provider detail" not in history.text
        assert client.get("/tasks/io", headers=headers("a")).json()["status"] == "failed"


def test_approval_audit_failure_rolls_back_consumption(store):
    manager = PersistentApprovalManager(database=store)
    category, payload = ActionCategory.LOCAL, {"app": "firefox"}
    request = manager.create_request("a", "open_app", category, payload, manager.policy.check("open_app", category))
    manager.approve(request.request_id, "a")
    with store.transaction() as conn:
        conn.execute("""
            CREATE TRIGGER fail_audit BEFORE INSERT ON approval_audit BEGIN
                SELECT RAISE(ABORT, 'synthetic audit failure');
            END
        """)
    with pytest.raises(sqlite3.IntegrityError):
        manager.consume(request.request_id, "a", "open_app", category, payload)
    with store.transaction() as conn:
        assert conn.execute("SELECT status FROM approval_requests").fetchone()[0] == "approved"
        conn.execute("DROP TRIGGER fail_audit")
    assert manager.consume(request.request_id, "a", "open_app", category, payload)
    assert [e["event"] for e in manager.audit_events("a")] == ["pending", "approved", "consumed"]


def test_real_process_exit_recovery_and_stale_completion(store):
    # Leave a committed claim behind with no Python cleanup or shutdown hook.
    subprocess.run([sys.executable, "-c", """
import os, sys
from database import Database
from database.tasks import Tasks
from models import Task
db = Database(sys.argv[1])
with db.exclusive():
    with db.transaction() as conn:
        tasks = Tasks(conn, 'a')
        tasks.create(Task(id='work', title='Run', owner_id='a', assigned_to='Writer',
                          approval_status='approved'))
        tasks.claim('work')
    os._exit(0)
""", str(store.path)], check=True, cwd=Path(__file__).parent)
    with store.read() as conn:
        old_run = conn.execute("SELECT run_id FROM tasks WHERE id='work'").fetchone()[0]
    with TestClient(main.app) as client:
        auth = headers("a")
        task = client.get("/tasks/work", headers=auth).json()
        assert task["status"] == "failed" and task["approval_status"] == "awaiting_approval"
        assert client.post("/tasks/work/execute", headers=auth).status_code == 409
        with store.transaction() as conn:
            repo = Tasks(conn, "a")
            repo.decide("work", True)
            claim = repo.claim("work")
        with pytest.raises(RuntimeError, match="Another worker"):
            main.init_db()
        with pytest.raises(Conflict), store.transaction() as conn:
            Tasks(conn, "a").finish("work", old_run, {"status": "completed", "result": "Late"})
        with store.transaction() as conn:
            Tasks(conn, "a").finish("work", claim.run_id, {"status": "completed", "result": "Final"})
    assert main.init_db() == 0
    with store.read() as conn:
        history = History(conn, "a").for_task("work")
        assert len(history) == 2 and history[-1]["recovery"] == "interrupted"
        assert Memory(conn, "a").recent("Writer")[0]["memory"] == "Final"


def test_concurrent_claim_and_approval_consumption_on_independent_connections(store):
    with store.transaction() as conn:
        Tasks(conn, "a").create(Task(id="work", title="Work", owner_id="a", assigned_to="Writer"))
    category = ActionCategory.LOCAL
    payload = {"app": "firefox"}
    manager = PersistentApprovalManager(database=store)
    request = manager.create_request("a", "open_app", category, payload, manager.policy.check("open_app", category))
    manager.approve(request.request_id, "a")
    barrier = Barrier(8)

    def race(index):
        db = Database(store.path)
        barrier.wait(timeout=10)
        try:
            if index % 2:
                with db.transaction() as conn:
                    Tasks(conn, "a").claim("work")
                return "claimed"
            PersistentApprovalManager(database=db).consume(request.request_id, "a", "open_app", category, payload)
            return "consumed"
        except (PolicyError, Conflict):
            return "denied"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(race, range(8)))
    assert results.count("claimed") == results.count("consumed") == 1
    assert results.count("denied") == 6
    main.init_db()
    restarted = PersistentApprovalManager(database=Database(store.path))
    with pytest.raises(PolicyError):
        restarted.consume(request.request_id, "a", "open_app", category, payload)
    assert [e["event"] for e in restarted.audit_events("a")] == ["pending", "approved", "consumed"]
    with pytest.raises(sqlite3.IntegrityError), store.transaction() as conn:
        conn.execute("UPDATE approval_requests SET status='approved'")
    with pytest.raises(sqlite3.IntegrityError), store.transaction() as conn:
        conn.execute("""
            INSERT INTO approval_audit(request_id, owner_id, action, event, created_at)
            VALUES (?, 'b', 'open_app', 'consumed', unixepoch())
        """, (request.request_id,))
