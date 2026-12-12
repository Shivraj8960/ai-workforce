"""Isolated, authenticated end-to-end workforce and tool regressions."""

import json
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

import main
import providers
from database import Database, atomic, schema
from database.maintenance import backup, migrate, rollback, verify
from database.repositories import Customers
from workforce import tools


@pytest.fixture
def team(identity_env, monkeypatch):
    monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
    monkeypatch.delenv("NEX_AI_FALLBACKS", raising=False)
    with TestClient(main.app) as client:
        with main.database().transaction() as conn:
            for owner in ("a", "b"):
                Customers(conn).create(owner, f"{owner}@test.invalid", "unused")
        auth = {owner: {"Authorization": "Bearer " + main.create_access_token(owner)} for owner in ("a", "b")}

        def request(path, body=None, *, owner="a", status=200, method="POST"):
            response = client.request(method, path, json=body, headers=auth.get(owner, {}))
            assert response.status_code == status, (path, response.status_code)
            return response.json()

        request.client = client
        request.get = lambda path, **kwargs: request(path, method="GET", **kwargs)
        request.snapshot = lambda **kwargs: request.get("/workforce/status", **kwargs)
        request.job = lambda title, **kwargs: request("/tasks", {"title": title, **kwargs}, status=201)["task"]
        request.run = lambda task, **kwargs: request(f"/tasks/{task['id']}/execute", **kwargs)
        yield request


def profile(team, name):
    return next(a for a in team.snapshot()["agents"] if a["name"] == name)


def result(response):
    return json.loads(response["result"])["result"]


def test_profiles_settings_load_balancing_and_isolation(team, monkeypatch):
    team.get("/agents", owner=None, status=401)
    agents = team.get("/agents")["agents"]
    assert {a["specialty"] for a in agents} == {
        "researcher", "analyst", "writer", "designer", "executor", "reviewer"
    }
    assert all(a["state"] == "idle" and a["available"] and a["base_instructions"] for a in agents)
    assert [a["name"] for a in agents if "code" in a["permissions"]] == ["Executor"]
    settings = {"name": "Data lead", "role": "Quant", "goal": "Find anomalies", "specialty": "analyst"}
    team("/agents", settings, status=201)
    team("/agents", settings, status=409)
    team("/agents", {**settings, "owner_id": "b"}, status=422)
    team("/agents/Data%20lead/configure", {"provider": "openai"}, status=403)
    team("/agents/Data%20lead/configure", {"retries": 3}, status=422)
    team("/agents/Data%20lead/configure", {"permissions": ["code"]}, status=422)
    team("/agents/Data%20lead/configure", {"retries": 0}, owner="b", status=404)
    team("/agents/Data%20lead/configure", {"instructions": "Use quartiles", "provider": "ollama"})
    first, second = team.job("Analyze data"), team.job("Analyze metrics")
    assert {first["assigned_to"], second["assigned_to"]} == {"Data lead", "Analyst"}
    assert profile(team, "Analyst")["state"] == "assigned"
    team("/agents/Analyst/pause")
    team("/agents/Analyst/pause", status=409)
    assert not profile(team, "Analyst")["available"]
    paused_work = next(task for task in team.snapshot()["tasks"] if task["assigned_to"] == "Analyst")
    assert paused_work["state"] == "waiting"
    seen = []

    def generate(prompt, **options):
        seen.append(prompt)
        return {"result": "Report", "provider": "ollama"}

    monkeypatch.setattr(providers, "generate", generate)
    assert team.run(first)["task"]["assigned_to"] == "Data lead"
    assert "Use quartiles" in seen[0] and "Find anomalies" in seen[0]
    team("/agents/Analyst/resume")
    team(f"/tasks/{second['id']}/assign", {"assigned_to": "Designer"})
    assert team.get(f"/tasks/{second['id']}")["assigned_to"] == "Designer"
    assert team.snapshot(owner="b")["tasks"] == []
    assert len(team.snapshot(owner="b")["agents"]) == 6
    for action in ("pause", "cancel", "assign", "execute", "approve"):
        team(f"/tasks/{second['id']}/{action}", {} if action == "assign" else None, owner="b", status=404)
    team.get(f"/tasks/{first['id']}/messages", owner="b", status=404)
    team("/tasks", {"title": "Other", "dependencies": [first["id"]]}, owner="b", status=404)
    team("/tasks", {"title": "Owner", "owner_id": "b"}, status=422)


def test_parallel_dependency_join_and_project_context(team, monkeypatch):
    project = team("/projects", {"name": "Campaign", "goal": "Unique shared goal"})["project"]["id"]
    left = team.job("Research sources", project_id=project)
    right = team.job("Design UI", project_id=project)
    joined = team.job("Write report", dependencies=[left["id"], right["id"]], project_id=project)
    other = team.job("Unrelated", assigned_to="Writer")
    team.run(joined, status=409)
    team("/tasks", {"title": "Cross-project", "dependencies": [left["id"]]}, status=409)
    team("/workforce/run", {"project_id": project}, owner="b", status=404)
    team("/workforce/run", {"parallelism": 7}, status=422)
    assert profile(team, "Writer")["workload"] == 2
    assert team.snapshot()["tasks"][2]["state"] == "waiting"
    barrier = threading.Barrier(2, timeout=4)
    contexts = {}

    def collaborate(agent, title, description, context, options):
        contexts[agent] = context
        if agent != "Writer":
            barrier.wait()
        return {"status": "completed", "result": f"Draft\nNEXT AGENT CONTEXT\n{agent} handoff"}

    monkeypatch.setattr(main, "execute_agent", collaborate)
    data = team("/workforce/run", {"parallelism": 2, "project_id": project})
    assert data["executed"] == [left["id"], right["id"], joined["id"]]
    assert [r["agent"] for r in data["results"]] == ["Researcher", "Designer", "Writer"]
    assert "Researcher handoff" in contexts["Writer"] and "Designer handoff" in contexts["Writer"]
    assert all("Unique shared goal" in c for c in contexts.values())
    assert team.get("/tasks/" + other["id"])["status"] == "pending"
    messages = team.get(f"/tasks/{joined['id']}/messages")["messages"]
    assert [m["kind"] for m in messages] == ["assignment", "handoff", "handoff", "context", "result"]
    assert profile(team, "Researcher")["state"] == "completed"
    assert team.snapshot()["statistics"]["progress"] == 75


def test_sequential_run_prevents_double_booking_and_cross_project_memory(team, monkeypatch):
    project = team("/projects", {"name": "Private project", "goal": "Keep separate"})["project"]["id"]
    team.job("One", assigned_to="Writer", project_id=project)
    team.job("Two", assigned_to="Designer")
    team.job("Three", assigned_to="Writer")
    calls = []
    busy = threading.Lock()

    def serial(agent, title, description, context, options):
        assert busy.acquire(blocking=False)
        try:
            calls.append((title, context))
            time.sleep(0.03)
            return {"status": "completed", "result": "Isolated project content"}
        finally:
            busy.release()

    monkeypatch.setattr(main, "execute_agent", serial)
    assert len(team("/workforce/run", {"parallelism": 1})["executed"]) == 3
    assert [title for title, _ in calls] == ["One", "Two", "Three"]
    assert calls[-1][1] == ""


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_live_control_fences_late_completion(team, monkeypatch, action):
    task = team.job("Make draft", assigned_to="Writer", review=True)
    another = team.job("Second", assigned_to="Writer")
    review = team.job("Review", assigned_to="Reviewer")
    started, release, ended = threading.Event(), threading.Event(), threading.Event()

    def slow(*args):
        started.set()
        release.wait(5)
        ended.set()
        return {"status": "completed", "result": "Discarded"}

    monkeypatch.setattr(main, "execute_agent", slow)
    route = f"/tasks/{task['id']}"
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(team.run, task, status=409)
        try:
            assert started.wait(3)
            assert profile(team, "Writer")["state"] == "running"
            assert not profile(team, "Reviewer")["available"]
            assert 0 < team.snapshot()["tasks"][0]["progress"] < 100
            team.run(another, status=409)
            team.run(review, status=409)
            team("/agents/Writer/configure", {"retries": 2}, status=409)
            team(route + "/" + action)
            pending.result(timeout=2)
        finally:
            release.set()
        assert ended.wait(1)
    state = "paused" if action == "pause" else "cancelled"
    assert team.snapshot()["tasks"][0]["state"] == state
    assert team.get(route + "/history")["history"][0]["status"] == state
    assert not team.get("/agents/Writer/memory")["memories"]
    assert "Discarded" not in str(team.get(route + "/messages"))
    team.run(task, status=409)
    if action == "pause":
        team(route + "/resume")
        team(route + "/cancel")
    team(route + "/resume", status=409)
    team(route + "/cancel", status=409)


@pytest.mark.parametrize("accept_after,expected_calls", [(1, 4), (10, 6), (None, 2)])
def test_bounded_review_and_feedback(team, monkeypatch, accept_after, expected_calls):
    task = team.job("Write a proposal", review=True)
    calls = []

    def invoke(agent, title, description, context, options):
        calls.append((agent, context))
        if agent == "Reviewer":
            assert "Draft number" in context and options["review"]
            if accept_after is None:
                return {"status": "completed", "result": "bogus"}
            verdict = "accept" if len(calls) // 2 > accept_after else "revise"
            text = json.dumps({"verdict": verdict, "feedback": "Add a concrete example"})
        else:
            text = f"Draft number {len(calls)}"
        return {"status": "completed", "result": text}

    monkeypatch.setattr(main, "execute_agent", invoke)
    data = team.run(task)
    assert len(calls) == expected_calls
    assert data["task"]["status"] == ("completed" if accept_after == 1 else "failed")
    assert profile(team, "Reviewer")["metrics"]["calls"] == expected_calls // 2
    if accept_after is not None:
        assert "Add a concrete example" in calls[2][1]
        assert any(m["kind"] == "feedback" for m in team.get(f"/tasks/{task['id']}/messages")["messages"])
    if accept_after == 1:
        assert json.loads(data["result"])["corrections"] == 1
        assert result(data) == "Draft number 3"
    else:
        assert not team.get("/agents/Writer/memory")["memories"]


def test_provider_retries_token_metrics_and_persisted_history(team, monkeypatch):
    task = team.job("Draft copy")
    attempts = []

    def transient(*args):
        attempts.append(1)
        if len(attempts) == 1:
            raise providers.ProviderError("temporary")
        return {"result": "Done", "input_tokens": 44, "output_tokens": 5}

    monkeypatch.setattr(providers, "_request", transient)
    data = team.run(task)
    assert result(data) == "Done" and json.loads(data["result"])["attempts"] == 2
    assert profile(team, "Writer")["metrics"]["input_tokens"] == 44
    calls = team.get("/agents/Writer/activity")["calls"]
    assert [c["outcome"] for c in calls] == ["completed", "temporary"]
    assert team.get("/agents/Writer/activity", owner="b")["calls"] == []
    assert "retry" in {m["kind"] for m in team.get(f"/tasks/{task['id']}/messages")["messages"]}
    with Database(main.DATABASE).read() as conn:
        assert conn.execute("SELECT result,attempt FROM execution_history").fetchone()[:] == ("Done", 2)
        assert conn.execute("SELECT sum(output_tokens) FROM agent_calls").fetchone()[0] == 5
    attempts.clear()

    def down(*args):
        attempts.append(1)
        raise TimeoutError("private provider failure")

    monkeypatch.setattr(providers, "_request", down)
    broken = team.job("Write again")
    data = team.run(broken)
    assert data["task"]["status"] == "failed" and len(attempts) == 2
    assert "private provider failure" not in str(data)
    assert profile(team, "Writer")["state"] == "failed"
    monkeypatch.setattr(providers, "_request", transient)
    assert result(team.run(broken)) == "Done"


def test_task_deadline_discards_stalled_call(team, monkeypatch):
    team("/agents/Analyst/configure", {"timeout_seconds": 1, "retries": 2})
    task = team.job("Analyze data")
    release = threading.Event()

    def stall(*args):
        release.wait(5)
        return {"status": "completed", "result": "Too late"}

    monkeypatch.setattr(main, "execute_agent", stall)
    start = time.monotonic()
    try:
        data = team.run(task)
        assert time.monotonic() - start < 3
        assert data["task"]["status"] == "failed" and "timed out" in result(data)
        assert json.loads(data["result"])["attempts"] == 1
    finally:
        release.set()
    assert not team.get("/agents/Analyst/memory")["memories"]


def test_tool_permissions_immutable_grant_expiry_and_single_use(team):
    args = {"title": "Calculate", "assigned_to": "Executor", "tool": "code",
            "arguments": {"code": "subtotal = 6 * 5\nsubtotal + 12"}}
    team("/tasks", {**args, "assigned_to": "Writer"}, status=403)
    team("/tasks", {**args, "tool": "shell"}, status=403)
    team("/tasks", {**args, "approval_status": "approved"}, status=422)
    team("/tasks", {**args, "review": True}, status=422)
    for code in ("print(1)", "import os\n3", "10**10", "x = [1]\nx[0]", "1e400", "1+" * 150 + "1"):
        team("/tasks", {**args, "arguments": {"code": code}}, status=422)
    task = team("/tasks", args, status=201)["task"]
    route = "/tasks/" + task["id"]
    assert team.get(route + "/messages")["arguments"] == args["arguments"]
    team.run(task, status=409)
    assert team("/workforce/run")["blocked"] == [task["id"]]
    team(route + "/approve", owner="b", status=404)
    team(route + "/approve")
    team(route + "/assign", {"assigned_to": "Executor"}, status=409)
    with pytest.raises(sqlite3.IntegrityError), main.database().transaction() as conn:
        conn.execute("UPDATE tasks SET arguments='{}'")
    with main.database().transaction() as conn:
        conn.execute("UPDATE tasks SET grant_until=1")
    team.run(task, status=409)
    assert team.snapshot()["tasks"][0]["approval_status"] == "awaiting_approval"
    team(route + "/approve")
    team(route + "/pause")
    team(route + "/resume")
    team.run(task, status=409)
    team(route + "/approve")
    assert result(team.run(task)) == "42"
    team.run(task, status=409)
    team(route + "/approve", status=409)
    assert team.get(route + "/history")["total_executions"] == 1
    denied = team("/tasks", args, status=201)["task"]
    team(f"/tasks/{denied['id']}/reject")
    team.run(denied, status=409)


def test_tools_analyze_read_and_atomic_document(team):
    task = team.job("Analyze data", tool="analyze", arguments={"values": [10, 1, 2]})
    assert json.loads(result(team.run(task)))["median"] == 2
    tool = {"title": "Save notes", "tool": "document", "arguments": {"name": "Notes.md", "text": "Owner only"}}
    task = team("/tasks", tool, status=201)["task"]
    team("/tasks/" + task["id"] + "/approve")
    file_id = json.loads(team.run(task)["result"])["file_id"]
    assert team.get("/files")["files"][0]["id"] == file_id
    read = {"title": "Read file", "tool": "file_read", "arguments": {"file_id": file_id}}
    team("/tasks", read, owner="b", status=404)
    assert result(team.run(team("/tasks", read, status=201)["task"])) == "Owner only"
    duplicate = team("/tasks", tool, status=201)["task"]
    team("/tasks/" + duplicate["id"] + "/approve")
    team.run(duplicate, status=409)
    assert len(team.get("/files")["files"]) == 1
    assert team.get("/tasks/" + duplicate["id"])["approval_status"] == "awaiting_approval"
    team("/tasks", {**tool, "arguments": {"name": "../Notes.md", "text": "test"}}, status=422)


def test_approved_sources_api_and_offline_browser_only(team, monkeypatch):
    monkeypatch.setenv("NEX_RESEARCH_HOSTS", "docs.test.invalid")
    monkeypatch.setenv("NEX_API_INTEGRATIONS", '{"feed":"https://feed.test.invalid/latest"}')
    requests = []

    def response(target, address, port, *, read_body):
        assert port == 443 and read_body and address == "pinned"
        requests.append(target.hostname)
        return '{"value": 9}' if target.path == "/latest" else "<p>Page</p><script>hidden</script>"

    monkeypatch.setattr(tools, "_request_once", response)
    monkeypatch.setattr(tools, "_resolve_public_address", lambda *args: "pinned")
    base = {"title": "Research", "tool": "web_research"}
    for url in ("http://docs.test.invalid", "https://unknown.invalid/", "https://docs.test.invalid:444/",
                "https://docs.test.invalid@elsewhere.invalid/", "https://docs.test.invalid/?private=text"):
        team("/tasks", {**base, "arguments": {"url": url}}, status=422)
    args = {"url": "https://docs.test.invalid/path"}
    task = team.job(**base, arguments=args)
    team.run(task, status=409)
    assert not requests
    team("/tasks/" + task["id"] + "/approve")
    output = json.loads(team.run(task)["result"])
    assert "Page" in output["result"] and "hidden" not in output["result"]
    assert output["source_validation"]["sources"] == [{"url": args["url"], "status": "accessible"}]
    team("/tasks", {"title": "Browser", "tool": "browser", "arguments": args}, status=503)
    monkeypatch.setenv("NEX_BROWSER_ENABLED", "true")
    monkeypatch.setattr(tools, "browser_snapshot", lambda html: "Rendered" if "Page" in html else "")
    browser = team.job("Browser", tool="browser", arguments=args)
    team("/tasks/" + browser["id"] + "/approve")
    assert result(team.run(browser)) == "Rendered"
    api = team.job("Get JSON", tool="api_get", arguments={"endpoint": "feed"})
    team("/tasks/" + api["id"] + "/approve")
    assert json.loads(result(team.run(api))) == {"value": 9}
    changed = team.job("Get JSON", tool="api_get", arguments={"endpoint": "feed"})
    team("/tasks/" + changed["id"] + "/approve")
    monkeypatch.setenv("NEX_API_INTEGRATIONS", '{"feed":"https://new.test.invalid/latest"}')
    team.run(changed, status=409)
    assert requests == ["docs.test.invalid", "docs.test.invalid", "feed.test.invalid"]


def test_local_agent_presence_uses_owned_authenticated_socket(team):
    pairing = team("/computer/agent/pairing-codes", status=201)
    device = team("/computer/agent/pair", {
        "device_id": str(uuid.uuid4()), "device_name": "Test device", "pairing_code": pairing["pairing_code"],
    }, owner=None, status=201)
    record = device["device_record_id"]
    body = {"title": "Check device", "tool": "local_agent", "arguments": {"device_record_id": record}}
    team("/tasks", body, owner="b", status=404)
    team("/tasks", {**body, "arguments": {**body["arguments"], "action": "open_app"}}, status=422)
    token = device["device_token"]
    with team.client.websocket_connect("/computer/agent/ws", headers={"Authorization": "Bearer " + token}) as ws:
        ws.send_json({"type": "agent_hello", "protocol_version": 1, "device_id": device["device_id"],
                      "capabilities": {}})
        assert ws.receive_json()["status"] == "connected"
        task = team("/tasks", body, status=201)["task"]
        team.run(task, status=409)
        team("/tasks/" + task["id"] + "/approve")
        info = json.loads(result(team.run(task)))
        assert info["connected"] and set(info) == {"device_name", "status", "last_seen", "connected"}


def test_revision_three_offline_upgrade_retains_roles_and_records(monkeypatch, tmp_path):
    source, snapshot, candidate = [tmp_path / n for n in ("old.db", "verified", "candidate.db")]
    with monkeypatch.context() as previous:
        previous.setattr(schema, "REVISIONS", schema.REVISIONS[:3])
        with closing(sqlite3.connect(source)) as conn, atomic(conn):
            schema.install(conn)
            Customers(conn).create("a", "admin@test.invalid", "unused")
            conn.execute("UPDATE customers SET role='platform_admin',email_verified_at=1")
            conn.execute("INSERT INTO tasks(id,title,owner_id,assigned_to) VALUES ('t','Legacy','a','Designer')")
    with pytest.raises(RuntimeError):
        Database(source).initialize()
    backup(source, snapshot)
    verify(snapshot)
    rollback(snapshot, tmp_path / "rollback.db")
    migrate(snapshot, candidate, approved=True)
    with Database(candidate).read() as conn:
        assert Customers(conn).get("a")["role"] == "platform_admin"
        assert conn.execute("SELECT specialty,state FROM agent_status WHERE name='Designer'").fetchone()[:] == (
            "designer", "assigned")
        schema.verify_integrity(conn)
    with closing(sqlite3.connect(source)) as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 3
