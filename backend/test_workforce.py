"""Isolated, authenticated end-to-end workforce and tool regressions."""

import base64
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
from workforce import planning, tools


@pytest.fixture
def team(identity_env, monkeypatch):
    monkeypatch.setenv("NEX_ENV", "staging")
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
        request.auth = auth
        request.get = lambda path, **kwargs: request(path, method="GET", **kwargs)
        request.snapshot = lambda **kwargs: request.get("/workforce/status", **kwargs)
        request.job = lambda title, **kwargs: request("/tasks", {"title": title, **kwargs}, status=201)["task"]
        request.run = lambda task, **kwargs: request(f"/tasks/{task['id']}/execute", **kwargs)
        yield request


def profile(team, name):
    return next(a for a in team.snapshot()["agents"] if a["name"] == name)


def result(response):
    return json.loads(response["result"])["result"]


def wait_for_workflow(team, workflow_id, status, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        workflow = team.get(f"/workflows/{workflow_id}")["workflow"]
        if workflow["status"] == status:
            return workflow
        time.sleep(0.05)
    if workflow["status"] != status:
        with main.database().read() as conn:
            tasks = [dict(row) for row in conn.execute("""
                SELECT id,status,control,phase,approval_status,run_id,assigned_to,workflow_id
                FROM tasks WHERE owner_id='a' AND workflow_id=?
            """, (workflow_id,))]
            queue = [dict(row) for row in conn.execute("""
                SELECT task_id,state,available_at,attempts,last_error
                FROM workflow_queue WHERE owner_id='a' AND workflow_id=?
            """, (workflow_id,))]
        assert workflow["status"] == status, {
            "workflow": workflow, "tasks": tasks, "queue": queue,
            "worker_alive": main._workflow_worker.thread.is_alive() if main._workflow_worker else False,
        }
    return workflow


def fake_workflow_provider(prompt, **options):
    observe = options.get("observe")
    if observe:
        observe({
            "provider": "ollama", "model": "test-model", "outcome": "completed",
            "duration_ms": 1, "input_tokens": 100, "output_tokens": 25, "estimated": False,
        })
    if "For this verification step" in prompt:
        return {
            "result": json.dumps({"verdict": "accept", "feedback": "Meets the stated criteria."}),
            "provider": "ollama", "model": "test-model", "input_tokens": 20, "output_tokens": 10,
        }
    if "market report" in prompt.lower() or "requested deliverable" in prompt.lower():
        return {
            "result": "# Market report\n\nA concise reviewed report.\n\nNEXT AGENT CONTEXT\nFinal report ready.",
            "provider": "ollama", "model": "test-model", "input_tokens": 100, "output_tokens": 40,
        }
    return {
        "result": "Requirements and assumptions are documented.\n\nNEXT AGENT CONTEXT\nProceed to the report.",
        "provider": "ollama", "model": "test-model", "input_tokens": 50, "output_tokens": 20,
    }


def test_autonomous_plan_review_execution_artifact_and_tenant_isolation(team, monkeypatch):
    monkeypatch.setattr(providers, "generate", fake_workflow_provider)
    # Synthetic model verification for this offline provider stub. Product
    # metadata remains unverified unless a live evaluation establishes it.
    with main.database().transaction() as conn:
        for owner in ("a", "b"):
            conn.execute("""
                INSERT INTO ai_models(owner_id,provider,model,availability,
                    capabilities_json,source)
                VALUES (?, 'ollama', ?, 'available',
                        '[\"text_generation\",\"structured_output\"]', 'verification')
            """, (owner, providers.model_for("ollama")))
    created = team("/workflows/analyze", {
        "objective": "Write a market report for investors with competitive analysis",
        "token_budget": 20000, "parallelism": 2, "max_replans": 2,
        "deadline_seconds": 3600,
    }, status=201)["workflow"]
    workflow_id = created["id"]
    assert created["status"] == "draft"
    assert created["analysis"]["requirements"]
    assert created["plan"]["tasks"]
    assert team.get("/workflows")["workflows"][0]["id"] == workflow_id
    assert team.get("/workflows", owner="b")["workflows"] == []
    team.get(f"/workflows/{workflow_id}", owner="b", status=404)
    assert team.snapshot()["tasks"] == []
    invalid = json.loads(json.dumps(created["plan"]))
    invalid["tasks"][0]["dependencies"] = [invalid["tasks"][0]["key"]]
    team(f"/workflows/{workflow_id}/plan", invalid, method="PUT", status=422)
    edited = json.loads(json.dumps(created["plan"]))
    edited["tasks"][0]["title"] = "Confirm the report requirements"
    team(f"/workflows/{workflow_id}/plan", edited, method="PUT")
    approved = team(f"/workflows/{workflow_id}/approve")
    assert approved["workflow"]["status"] == "approved"
    queued = team(f"/workflows/{workflow_id}/start")
    assert queued["workflow"]["status"] == "queued"

    finished = wait_for_workflow(team, workflow_id, "completed")
    assert finished["task_counts"]["completed"] == len(finished["plan"]["tasks"])
    assert 0 < finished["tokens_used"] <= finished["token_budget"]
    artifacts = team.get(f"/workflows/{workflow_id}/deliverables")["deliverables"]
    assert len(artifacts) == 1
    artifact = artifacts[0]
    assert artifact["accepted"] == 1 and artifact["size"] > 0
    assert artifact["qa"] and all(check["passed"] for check in artifact["qa"])
    downloaded = team.client.get(artifact["download"], headers=team.auth["a"])
    assert downloaded.status_code == 200
    assert downloaded.content.startswith(b"# Market report")
    other = team.client.get(artifact["download"], headers=team.auth["b"])
    assert other.status_code == 404
    team.get(f"/workflows/{workflow_id}/deliverables", owner="b", status=404)
    events = team.get(f"/workflows/{workflow_id}/events/after/0")["events"]
    assert any(item["kind"] == "workflow.completed" for item in events)
    assert any(item["kind"] == "deliverable.created" for item in events)
    stream = team.client.get(
        f"/workflows/{workflow_id}/events/stream", headers=team.auth["a"]
    )
    assert stream.status_code == 200
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert "event: workflow.completed" in stream.text


def test_command_center_agent_and_planner_provider_selection_is_scoped(team, monkeypatch):
    calls = []

    def generate(objective, analysis, names, *, provider=None, token_budget=None, roster=None, ask=None):
        calls.append((names, provider))
        return planning.build_plan(objective, analysis, names)

    monkeypatch.setattr(planning, "generate_plan", generate)
    monkeypatch.setenv("NEX_AI_PLAN_WITH_PROVIDER", "false")
    team("/workflows/analyze", {
        "objective": "Prepare a concise research summary for this workspace",
        "planner_provider": "ollama",
    }, status=409)

    monkeypatch.setenv("NEX_AI_PLAN_WITH_PROVIDER", "true")
    result = team("/workflows/analyze", {
        "objective": "Prepare a concise research summary for this workspace",
        "agent_names": ["Writer"],
        "planner_provider": "ollama",
        "parallelism": 1,
    }, status=201)
    assert calls == [(["Writer"], "ollama")]
    assert result["workflow"]["plan"]["tasks"]
    assert all(task["assigned_to"] == "Writer" for task in result["workflow"]["plan"]["tasks"])

    team("/workflows/analyze", {
        "objective": "Prepare a concise research summary for this workspace",
        "agent_names": ["Agent owned by another workspace"],
    }, status=422)


def test_workflow_attachments_are_owner_scoped_utf8_and_read_before_work(team):
    uploaded = team("/files", {
        "name": "brief.md",
        "content_base64": base64.b64encode(b"Customer-approved synthetic brief.").decode("ascii"),
    }, status=201)
    workflow = team("/workflows/analyze", {
        "objective": "Write a concise report based on the attached brief",
        "attachment_ids": [uploaded["id"]],
        "token_budget": 20000,
    }, status=201)["workflow"]
    reads = [task for task in workflow["plan"]["tasks"] if task["tool"] == "file_read"]
    assert len(reads) == 1
    assert reads[0]["arguments"] == {"file_id": uploaded["id"]}
    assert reads[0]["review"] is False
    by_key = {task["key"]: task for task in workflow["plan"]["tasks"]}

    def depends_on_attachment(key):
        return key == reads[0]["key"] or any(
            depends_on_attachment(dependency)
            for dependency in by_key[key]["dependencies"]
        )

    assert all(depends_on_attachment(task["key"]) for task in workflow["plan"]["tasks"])
    assert workflow["analysis"]["attachments"] == [{"id": uploaded["id"], "name": "brief.md"}]

    team("/workflows/analyze", {
        "objective": "Write a concise report based on an unavailable attachment",
        "attachment_ids": [uploaded["id"]],
    }, owner="b", status=422)
    team("/workflows/analyze", {
        "objective": "Write a concise report based on a missing attachment",
        "attachment_ids": ["f" * 32],
    }, status=422)
    team("/workflows/analyze", {
        "objective": "Write a concise report based on a duplicate attachment",
        "attachment_ids": [uploaded["id"], uploaded["id"]],
    }, status=422)

    with main.database().transaction() as conn:
        conn.execute(
            "UPDATE customer_files SET content=? WHERE owner_id='a' AND id=?",
            (b"\xff\x00", uploaded["id"]),
        )
    team("/workflows/analyze", {
        "objective": "Write a concise report from the unsupported attachment",
        "attachment_ids": [uploaded["id"]],
    }, status=422)


def test_autonomous_clarification_rebuilds_plan_and_requires_review(team):
    created = team("/workflows/analyze", {
        "objective": "Make this better",
        "token_budget": 12000, "deadline_seconds": 3600,
    }, status=201)["workflow"]
    assert created["status"] == "needs_clarification"
    team(f"/workflows/{created['id']}/approve", status=409)
    clarified = team(f"/workflows/{created['id']}/objective", {
        "objective": "Write a concise project report for the board audience",
    }, method="PUT")["workflow"]
    assert clarified["objective"] == "Write a concise project report for the board audience"
    assert clarified["status"] == "draft"
    assert clarified["version"] == created["version"] + 1
    assert clarified["analysis"]["missing_information"] == []
    assert team(f"/workflows/{created['id']}/approve")["workflow"]["status"] == "approved"


def test_expired_plan_approval_can_be_renewed(team):
    created = team("/workflows/analyze", {
        "objective": "Write a short project report for the board",
        "token_budget": 10000, "deadline_seconds": 3600,
    }, status=201)["workflow"]
    approved = team(f"/workflows/{created['id']}/approve")["workflow"]
    with main.database().transaction() as conn:
        conn.execute(
            "UPDATE workflows SET approved_until=1 WHERE owner_id='a' AND id=?",
            (created["id"],),
        )
    expired = team.get(f"/workflows/{created['id']}")["workflow"]
    assert expired["approval_expired"]
    renewed = team(f"/workflows/{created['id']}/approve")["workflow"]
    assert not renewed["approval_expired"]
    assert renewed["approved_until"] > 1
    assert renewed["approved_digest"] == approved["approved_digest"]


def test_autonomous_typed_tool_requires_separate_approval(team, monkeypatch):
    monkeypatch.setattr(providers, "generate", fake_workflow_provider)
    created = team("/workflows/analyze", {
        "objective": "Build a calculation result for the customer",
        "token_budget": 20000, "parallelism": 1, "max_replans": 1,
        "deadline_seconds": 3600,
    }, status=201)["workflow"]
    plan = created["plan"]
    executor_task = next(task for task in plan["tasks"] if task["assigned_to"] == "Executor")
    executor_task["tool"] = "code"
    executor_task["arguments"] = {"code": "6 * 7"}
    executor_task["review"] = False
    team(f"/workflows/{created['id']}/plan", plan, method="PUT")
    team(f"/workflows/{created['id']}/approve")
    team(f"/workflows/{created['id']}/start")

    pending = team.get(f"/workflows/{created['id']}")["workflow"]
    task_id = next(
        task["id"] for task in team.snapshot()["tasks"]
        if task["title"] == executor_task["title"]
    )
    assert pending["status"] in ("queued", "running")
    for _ in range(100):
        task = team.get(f"/tasks/{task_id}")
        if task["approval_status"] == "awaiting_approval":
            break
        time.sleep(0.02)
    assert task["approval_status"] == "awaiting_approval"
    team(f"/tasks/{task_id}/approve")
    finished = wait_for_workflow(team, created["id"], "completed")
    assert finished["task_counts"]["completed"] == len(plan["tasks"])
    assert result(team.get(f"/tasks/{task_id}")) == "42"


def test_workflow_reserves_parallel_token_and_cost_budgets_and_releases_on_control(team, monkeypatch):
    from workforce.engine import Execution
    from workforce.worker import claim_next

    monkeypatch.setenv("NEX_AI_INPUT_COST_PER_1K_USD", "0.01")
    monkeypatch.setenv("NEX_AI_OUTPUT_COST_PER_1K_USD", "0.02")
    created = team("/workflows/analyze", {
        "objective": "Write a concise market report for investors",
        "token_budget": 10000, "cost_budget_micros": 500000,
        "parallelism": 2, "deadline_seconds": 3600,
    }, status=201)["workflow"]
    plan = created["plan"]
    assert len(plan["tasks"]) >= 2
    plan["tasks"] = plan["tasks"][:2]
    for task in plan["tasks"]:
        task["dependencies"] = []
        task["estimated_tokens"] = 4000
        task["retry_limit"] = 0
    plan["estimated_tokens"] = 8000
    team(f"/workflows/{created['id']}/plan", plan, method="PUT")
    team(f"/workflows/{created['id']}/approve")
    main._workflow_worker.stop()
    team(f"/workflows/{created['id']}/start")

    claims = [claim_next(main.database()), claim_next(main.database())]
    assert all(claims)
    reservations = []
    for owner, work in claims:
        execution = Execution(main.database(), {"id": owner}, work, lambda *args: {}, lambda *_: False)
        limit, error, reservation = execution.resource_allowance(
            work.profile, work.claim.task.description, work.context, None
        )
        assert error is None and limit > 0
        assert reservation["tokens"] <= 4000
        assert reservation["cost_micros"] > 0
        reservations.append(reservation)
    with main.database().read() as conn:
        usage = conn.execute("""
            SELECT token_budget,tokens_used,
                (SELECT coalesce(sum(reserved_tokens),0) FROM tasks
                 WHERE owner_id='a' AND workflow_id=workflows.id) reserved_tokens,
                cost_budget_micros,cost_used_micros,
                (SELECT coalesce(sum(reserved_cost_micros),0) FROM tasks
                 WHERE owner_id='a' AND workflow_id=workflows.id) reserved_cost
            FROM workflows WHERE owner_id='a' AND id=?
        """, (created["id"],)).fetchone()
        assert usage["tokens_used"] + usage["reserved_tokens"] <= usage["token_budget"]
        assert usage["cost_used_micros"] + usage["reserved_cost"] <= usage["cost_budget_micros"]
        assert usage["reserved_tokens"] == sum(item["tokens"] for item in reservations)
    paused = team(f"/workflows/{created['id']}/pause")["workflow"]
    assert paused["status"] == "paused"
    with main.database().read() as conn:
        assert conn.execute("""
            SELECT coalesce(sum(reserved_tokens),0)+coalesce(sum(reserved_cost_micros),0)
            FROM tasks WHERE owner_id='a' AND workflow_id=?
        """, (created["id"],)).fetchone()[0] == 0
    assert team(f"/workflows/{created['id']}/resume")["workflow"]["status"] == "queued"
    assert team(f"/workflows/{created['id']}/cancel")["workflow"]["status"] == "cancelled"


def test_interrupted_workflow_recovery_exhaustion_reconciles_terminal_state(team):
    from database.tasks import recover_interrupted
    from workforce.worker import claim_next

    created = team("/workflows/analyze", {
        "objective": "Write a short project report for review",
        "token_budget": 10000, "parallelism": 1, "deadline_seconds": 3600,
    }, status=201)["workflow"]
    plan = created["plan"]
    for task in plan["tasks"]:
        task["retry_limit"] = 0
    team(f"/workflows/{created['id']}/plan", plan, method="PUT")
    team(f"/workflows/{created['id']}/approve")
    main._workflow_worker.stop()
    team(f"/workflows/{created['id']}/start")
    assert claim_next(main.database())

    with main.database().transaction() as conn:
        assert recover_interrupted(conn) >= 1
    workflow = team.get(f"/workflows/{created['id']}")["workflow"]
    assert workflow["status"] == "failed"
    with main.database().read() as conn:
        tasks = conn.execute(
            "SELECT status,reserved_tokens,reserved_cost_micros FROM tasks WHERE owner_id='a' AND workflow_id=?",
            (created["id"],),
        ).fetchall()
        queue = conn.execute(
            "SELECT state FROM workflow_queue WHERE owner_id='a' AND workflow_id=?",
            (created["id"],),
        ).fetchall()
    assert tasks and all(item["status"] == "failed" for item in tasks)
    assert all(item["reserved_tokens"] == 0 and item["reserved_cost_micros"] == 0 for item in tasks)
    assert all(item["state"] == "failed" for item in queue)


def test_replanning_is_bounded_and_requires_fresh_plan_approval(team):
    main._workflow_worker.invoke = lambda *args: {
        "status": "failed", "result": "Synthetic bounded failure.",
    }
    created = team("/workflows/analyze", {
        "objective": "Write a concise report for project stakeholders",
        "token_budget": 12000, "max_replans": 1, "deadline_seconds": 3600,
    }, status=201)["workflow"]
    plan = created["plan"]
    for task in plan["tasks"]:
        task["retry_limit"] = 0
    team(f"/workflows/{created['id']}/plan", plan, method="PUT")
    team(f"/workflows/{created['id']}/approve")
    team(f"/workflows/{created['id']}/start")
    failed = wait_for_workflow(team, created["id"], "failed")
    assert failed["task_counts"]["failed"] == len(plan["tasks"])

    # Every failed task says why, and a task that never started names the one it waited for.
    problems = [task["problem"] for task in team.snapshot()["tasks"]]
    assert problems[0] == "Synthetic bounded failure."
    assert all(f"“{plan['tasks'][0]['title']}”" in text for text in problems[1:2])
    assert all(problems) and not team.snapshot(owner="b")["tasks"]

    replanned = team(f"/workflows/{created['id']}/replan")["workflow"]
    assert replanned["status"] == "draft"
    assert replanned["replans"] == 1
    assert replanned["task_counts"]["pending"] == len(plan["tasks"])
    assert team(f"/workflows/{created['id']}/replan", status=409)
    approved = team(f"/workflows/{created['id']}/approve")["workflow"]
    assert approved["status"] == "approved"
    assert approved["approved_digest"]
    events = team.get(f"/workflows/{created['id']}/events/after/0")["events"]
    assert any(item["kind"] == "workflow.replanned" for item in events)


def test_project_emergency_stop_is_owner_scoped_and_does_not_stop_other_workflows(team):
    project = team("/projects", {
        "name": "Approved work", "goal": "Complete an approved project",
    })["project"]["id"]
    scoped = team("/workflows/analyze", {
        "objective": "Write a project report for stakeholders",
        "project_id": project, "token_budget": 10000, "deadline_seconds": 3600,
    }, status=201)["workflow"]
    unrelated = team("/workflows/analyze", {
        "objective": "Write a separate report for the team",
        "token_budget": 10000, "deadline_seconds": 3600,
    }, status=201)["workflow"]
    team(f"/workflows/{scoped['id']}/approve")
    team(f"/workflows/{unrelated['id']}/approve")

    stopped = team(f"/projects/{project}/emergency-stop", {"active": True})
    assert stopped["active"] and stopped["stopped_workflows"] == 1
    assert team.get(f"/workflows/{scoped['id']}")["workflow"]["status"] == "stopped"
    assert team.get(f"/workflows/{unrelated['id']}")["workflow"]["status"] == "approved"
    team(f"/projects/{project}/emergency-stop", {"active": True}, owner="b", status=404)
    team(f"/projects/{project}/emergency-stop", {"active": False}, status=403)


def test_account_emergency_stop_fences_inflight_provider_result(team, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def blocked_provider(prompt, **options):
        started.set()
        release.wait(3)
        return {
            "result": "Late result must not be published.",
            "provider": "ollama", "input_tokens": 20, "output_tokens": 10,
        }

    monkeypatch.setattr(providers, "generate", blocked_provider)
    created = team("/workflows/analyze", {
        "objective": "Write a concise report for the project team",
        "token_budget": 10000, "deadline_seconds": 3600,
    }, status=201)["workflow"]
    team(f"/workflows/{created['id']}/approve")
    team(f"/workflows/{created['id']}/start")
    try:
        assert started.wait(3), "workflow worker did not reach the provider"
        stopped = team("/workforce/emergency-stop", {"active": True})
        assert stopped["stopped_workflows"] == 1
    finally:
        release.set()
    workflow = wait_for_workflow(team, created["id"], "stopped")
    assert workflow["task_counts"]["completed"] == 0
    assert team.get(f"/workflows/{created['id']}/deliverables")["deliverables"] == []


def test_workflow_emergency_stop_fences_approved_start(team):
    created = team("/workflows/analyze", {
        "objective": "Write a concise project report for review",
        "token_budget": 12000, "deadline_seconds": 3600,
    }, status=201)["workflow"]
    team(f"/workflows/{created['id']}/approve")
    stopped = team("/workforce/emergency-stop", {"active": True})
    assert stopped["active"] and stopped["stopped_workflows"] == 1
    team(f"/workflows/{created['id']}/start", status=409)
    assert team.get(f"/workflows/{created['id']}")["workflow"]["status"] == "stopped"

def test_profiles_settings_load_balancing_and_isolation(team, monkeypatch):
    team.get("/agents", owner=None, status=401)
    agents = team.get("/agents")["agents"]
    assert {a["specialty"] for a in agents} == {
        "researcher", "analyst", "writer", "designer", "executor", "reviewer",
        "developer", "qa", "project_manager", "marketer", "sales",
    }
    assert all(a["state"] == "idle" and a["available"] and a["base_instructions"] for a in agents)
    assert [a["name"] for a in agents if "code" in a["permissions"]] == ["Developer", "Executor"]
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
    assert len(team.snapshot(owner="b")["agents"]) == 11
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


@pytest.mark.parametrize("accept_after,expected_calls", [(1, 4), (10, 6), (None, 3)])
def test_bounded_review_and_feedback(team, monkeypatch, accept_after, expected_calls):
    task = team.job("Write a proposal", review=True)
    calls = []

    def invoke(agent, title, description, context, options):
        calls.append((agent, context))
        if agent == "Reviewer":
            assert "Draft number" in context and options["review"]
            assert ("could not be read" in context) == (len(calls) == 3 and accept_after is None)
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
    assert profile(team, "Reviewer")["metrics"]["calls"] == sum(agent == "Reviewer" for agent, _ in calls)
    if accept_after is not None:
        assert "Add a concrete example" in calls[2][1]
        assert any(m["kind"] == "feedback" for m in team.get(f"/tasks/{task['id']}/messages")["messages"])
    if accept_after == 1:
        assert json.loads(data["result"])["corrections"] == 1
        assert result(data) == "Draft number 3"
    else:
        assert not team.get("/agents/Writer/memory")["memories"]


@pytest.mark.parametrize("answer, verdict, feedback", [
    ('{"verdict":"accept","feedback":"Good"}', "accept", "Good"),
    ('```json\n{"verdict": "Accept", "feedback": "Two\nlines", "score": 9}\n```', "accept", "Two\nlines"),
    ('{"verdict":"accept","feedback":""}', None, None),
    ('Here it is: {"verdict":"accept","feedback":"Good"}', None, None),
    ('{"verdict":"revise","feedback":["Add a date","Shorten it"]}', "revise", '["Add a date", "Shorten it"]'),
    ('{"verdict":"revise","feedback":"%s"}' % ("x" * 5000), "revise", "x" * 4000),
    ('{"verdict":"revise","feedback":""}', None, None),
    ('{"verdict":"maybe","feedback":"Hm"}', None, None),
    ('{"verdict":"revise","feedback":"A"} {"verdict":"accept","feedback":"B"}', None, None),
    ("I accept this.", None, None),
    ('["accept"]', None, None),
])
def test_a_verdict_is_read_also_when_the_form_is_not_exact(answer, verdict, feedback):
    from workforce.engine import reviewer_decision

    if verdict:
        assert reviewer_decision(answer) == {"verdict": verdict, "feedback": feedback}
    else:
        with pytest.raises((ValueError, TypeError, KeyError)):
            reviewer_decision(answer)


def test_an_unreadable_review_is_asked_for_again(team, monkeypatch):
    answers = iter(["A draft", "Looks fine to me!", '{"verdict":"accept","feedback":"Good"}'])
    monkeypatch.setattr(main, "execute_agent", lambda *args: {"status": "completed", "result": next(answers)})
    data = team.run(team.job("Write a proposal", review=True))
    assert data["task"]["status"] == "completed" and result(data) == "A draft"


def test_provider_retries_token_metrics_and_persisted_history(team, monkeypatch):
    task = team.job("Draft copy")
    attempts = []

    def transient(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise providers.ProviderError("temporary")
        return {
            "result": "Done", "input_tokens": 44, "output_tokens": 5,
            "tool_calls": [], "estimated": False,
        }

    monkeypatch.setattr(providers, "_request", transient)
    data = team.run(task)
    assert result(data) == "Done" and json.loads(data["result"])["attempts"] == 1
    assert profile(team, "Writer")["metrics"]["input_tokens"] == 44
    calls = team.get("/agents/Writer/activity")["calls"]
    assert [c["outcome"] for c in calls] == ["completed"]
    assert calls[0]["retries"] == 1
    assert team.get("/agents/Writer/activity", owner="b")["calls"] == []
    with Database(main.DATABASE).read() as conn:
        assert conn.execute("SELECT result,attempt FROM execution_history").fetchone()[:] == ("Done", 1)
        assert conn.execute("SELECT sum(output_tokens) FROM agent_calls").fetchone()[0] == 5
    attempts.clear()

    def down(*args, **kwargs):
        attempts.append(1)
        raise TimeoutError("private provider failure")

    monkeypatch.setattr(providers, "_request", down)
    broken = team.job("Write again")
    data = team.run(broken)
    assert data["task"]["status"] == "failed" and len(attempts) == 4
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


def busy_provider(monkeypatch, refusals, problem="rate_limited"):
    """A provider that refuses a number of requests."""
    from workforce import engine

    seen, pauses = [], []
    providers.reset_health()

    def request(*args, **kwargs):
        seen.append(args[7])
        if len(seen) <= refusals:
            raise providers.ProviderError(problem)
        return {"result": "Done", "input_tokens": 4, "output_tokens": 5, "tool_calls": [], "estimated": False}

    monkeypatch.setattr(providers, "_request", request)
    monkeypatch.setattr(providers.random, "uniform", lambda *_: 0)
    monkeypatch.setattr(engine.Execution, "pause", lambda self, seconds: pauses.append(seconds) or seconds)
    return seen, pauses


def used_tokens():
    with Database(main.DATABASE).read() as conn:
        return conn.execute("SELECT sum(tokens_used) FROM tasks").fetchone()[0]


def test_a_task_waits_when_the_provider_asks_to_slow_down(team, monkeypatch):
    team("/agents/Writer/configure", {"timeout_seconds": 90, "retries": 0})
    seen, pauses = busy_provider(monkeypatch, 4)  # Each call is repeated once at once.
    assert result(team.run(team.job("Draft copy"))) == "Done"
    assert pauses == [20, 45] and len(seen) == 5
    assert used_tokens() == 9  # Refused requests cost nothing.


def test_a_provider_without_room_fails_the_task_with_the_reason(team, monkeypatch):
    seen, pauses = busy_provider(monkeypatch, 99)
    data = team.run(team.job("Draft copy"))
    assert data["task"]["status"] == "failed" and "usage limit is reached" in result(data)
    assert pauses == [20, 45, 90] and len(seen) == 8


def test_a_used_up_daily_limit_fails_the_task_at_once(team, monkeypatch):
    seen, pauses = busy_provider(monkeypatch, 99, "quota_exhausted")
    data = team.run(team.job("Draft copy"))
    assert data["task"]["status"] == "failed" and "daily limit" in result(data)
    assert pauses == [] and len(seen) == 1 and not used_tokens()


def test_a_task_waits_while_the_provider_has_a_problem(team, monkeypatch):
    team("/agents/Writer/configure", {"timeout_seconds": 90, "retries": 1})
    seen, pauses = busy_provider(monkeypatch, 5, "temporary")  # Two tries at once, each repeated once.
    assert result(team.run(team.job("Draft copy"))) == "Done"
    assert pauses == [20] and len(seen) == 6
    assert used_tokens() == 9


def test_a_provider_that_stays_broken_fails_the_task_with_the_reason(team, monkeypatch):
    team("/agents/Writer/configure", {"timeout_seconds": 90, "retries": 0})
    seen, pauses = busy_provider(monkeypatch, 99, "temporary")
    data = team.run(team.job("Draft copy"))
    assert data["task"]["status"] == "failed" and "Try again in a few minutes" in result(data)
    assert pauses == [20, 45, 90] and len(seen) == 6  # The last wait met the closed breaker.


@pytest.mark.parametrize("limit", [None, 1_000_000])
def test_a_new_task_waits_until_a_paused_provider_may_be_used_again(team, monkeypatch, limit):
    from model_gateway import record_provider_health
    from workforce import engine

    seen, pauses = busy_provider(monkeypatch, 0)
    with Database(main.DATABASE).transaction() as conn:
        for _ in range(3):
            record_provider_health(conn, "a", "ollama", "temporary")
        conn.execute("INSERT INTO ai_spending_limits(owner_id,customer_micros) VALUES ('a',?)", (limit,))

    def pause(self, seconds):
        pauses.append(seconds)
        assert not seen
        with self.db.transaction() as conn:
            conn.execute("UPDATE ai_provider_circuit_breakers SET open_until=0")
        return seconds

    monkeypatch.setattr(engine.Execution, "pause", pause)
    assert result(team.run(team.job("Draft copy"))) == "Done"
    assert pauses == [20] and len(seen) == 1


def test_a_waiting_task_keeps_its_lease_and_can_be_stopped(team, monkeypatch):
    from workforce import engine

    def request(*args, **kwargs):
        raise providers.ProviderError("rate_limited")

    monkeypatch.setattr(providers, "_request", request)
    monkeypatch.setattr(engine, "BUSY_WAITS", (30,))
    beats = []
    beat = engine.Execution.heartbeat
    monkeypatch.setattr(engine.Execution, "heartbeat", lambda self: (beats.append(1), beat(self)))
    task = team.job("Draft copy")
    start = time.monotonic()
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(
            team.client.post, f"/tasks/{task['id']}/execute", headers=team.auth["a"])
        while len(beats) < 2 and time.monotonic() - start < 15:
            time.sleep(0.05)
        assert next(t for t in team.snapshot()["tasks"] if t["id"] == task["id"])["phase"] == (
            "Waiting for the AI provider")
        team(f"/tasks/{task['id']}/cancel")
        running.result(10)
    assert time.monotonic() - start < 15


@pytest.mark.parametrize("model,limit", [("llama3.2:3b", 2048), ("gemini-3.8-flash", 2048 + 4096)])
def test_models_that_think_get_room_for_it(team, monkeypatch, model, limit):
    monkeypatch.setenv("OLLAMA_MODEL", model)
    seen, _ = busy_provider(monkeypatch, 0)
    assert result(team.run(team.job("Draft copy"))) == "Done"
    assert seen == [limit]


def test_waiting_for_the_provider_does_not_use_up_the_time_for_the_task(team, monkeypatch):
    from workforce import engine

    team("/agents/Writer/configure", {"timeout_seconds": 1, "retries": 0})
    pause = engine.Execution.pause
    busy_provider(monkeypatch, 2)
    monkeypatch.setattr(engine.Execution, "pause", pause)
    monkeypatch.setattr(engine, "BUSY_WAITS", (1.5,))
    assert result(team.run(team.job("Draft copy"))) == "Done"
