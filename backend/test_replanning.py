"""Replans that change the plan, and subtasks, both inside what the customer approved."""

import json
import re

import pytest

import main
import providers
from test_deliverables import ACCEPT, HANDOFF, block
from test_workforce import team, wait_for_workflow  # noqa: F401 - shared fixture
from workforce import agent_tools, planning

OBJECTIVE = "Write a market report for investors as markdown"


def usage(text, options, tokens=50):
    spent = {"input_tokens": tokens, "output_tokens": 20, "estimated": False}
    if options.get("observe"):
        options["observe"]({"provider": "ollama", "model": "m", "outcome": "completed", "duration_ms": 1, **spent})
    return {"result": text, "provider": "ollama", "model": "m", "tool_calls": [], **spent}


class Model:
    """Synthetic provider whose first `fail` attempts at the deliverable are cut off."""

    def __init__(self, fail=1, tokens=50):
        self.fail, self.tokens, self.prompts = fail, tokens, []

    def __call__(self, prompt, **options):
        self.prompts.append(prompt)
        name = re.search(r"deliverable-\w+\.md", prompt)
        if "For this verification step" in prompt:
            text = ACCEPT
        elif "Task title:\nPrepare the requested deliverable" in prompt:
            if self.fail:
                self.fail -= 1
                raise providers.ProviderError("incomplete")
            text = block(name[0], "# Report") + HANDOFF
        else:
            text = "Notes with 42 facts." + HANDOFF
        return usage(text, options, self.tokens)


def no_retries(plan):
    for task in plan["tasks"]:
        task["retry_limit"] = 0


@pytest.fixture
def failed(team, monkeypatch):  # noqa: F811
    def run(model, **body):
        monkeypatch.setattr(providers, "generate", model)
        created = team("/workflows/analyze", {"objective": OBJECTIVE, **body}, status=201)["workflow"]
        route = f"/workflows/{created['id']}"
        no_retries(created["plan"])
        team(route + "/plan", created["plan"], method="PUT")
        team(route + "/approve")
        team(route + "/start")
        return wait_for_workflow(team, created["id"], "failed", timeout=25), route
    return run


def tasks(workflow):
    return {task["key"]: task for task in workflow["plan"]["tasks"]}


def rows(workflow):
    with main.database().read() as conn:
        return {row["idempotency_key"]: dict(row) for row in conn.execute(
            "SELECT * FROM tasks WHERE workflow_id=?", (workflow["id"],))}


def test_task_that_was_too_large_is_split_and_then_succeeds(team, failed):  # noqa: F811
    model = Model()
    before, route = failed(model)
    finished = {key for key, row in rows(before).items() if row["status"] == "completed"}
    assert finished and "deliverable" not in finished
    replanned = team(route + "/replan")["workflow"]
    old, new = tasks(before), tasks(replanned)
    assert replanned["status"] == "draft" and replanned["approval_required"]
    assert set(new) - set(old) == {"prepare_1_deliverable"}
    step, retry = new["prepare_1_deliverable"], new["deliverable"]
    assert step["dependencies"] == old["deliverable"]["dependencies"]
    assert retry["dependencies"] == [*old["deliverable"]["dependencies"], "prepare_1_deliverable"]
    assert "previous attempt failed: The AI model reached its output limit" in retry["description"]
    assert not step["deliverables"] and step["tool"] is None and not step["review"]
    assert step["estimated_tokens"] + retry["estimated_tokens"] <= old["deliverable"]["estimated_tokens"]
    assert all(new[key] == old[key] for key in finished)

    team(route + "/start", status=409)
    spent = {key: row["tokens_used"] for key, row in rows(before).items() if key in finished}
    count = len(model.prompts)
    team(route + "/approve")
    team(route + "/start")
    done = wait_for_workflow(team, before["id"], "completed", timeout=25)
    assert done["tokens_used"] <= done["token_budget"]
    assert "Notes with 42 facts" in next(p for p in model.prompts[count:] if "For this verification" not in p
                                         and "title:\nPrepare the requested" in p)
    assert {key: row["tokens_used"] for key, row in rows(done).items() if key in finished} == spent
    assert team.get(route + "/deliverables")["deliverables"]


def test_replan_shares_only_the_budget_that_is_left(team, failed):  # noqa: F811
    before, route = failed(Model(tokens=1500), token_budget=12000)
    replanned = team(route + "/replan")["workflow"]
    left = replanned["token_budget"] - replanned["tokens_used"]
    assert replanned["tokens_used"] >= 1500
    approved = team(route + "/approve")["workflow"]
    shares = [row["token_budget"] for row in rows(approved).values() if row["status"] == "pending"]
    assert len(shares) == 2 and sum(shares) <= left


def test_replan_is_refused_when_the_budget_is_used_up(team, failed):  # noqa: F811
    before, route = failed(Model())
    team(route + "/replan")
    with main.database().transaction() as conn:
        conn.execute("UPDATE workflows SET tokens_used=token_budget-1000 WHERE id=?", (before["id"],))
    response = team.client.post(route + "/approve", headers=team.auth["a"])
    assert response.status_code == 409 and "budget" in response.json()["detail"]


def test_provider_outage_does_not_change_the_plan(team, failed):  # noqa: F811
    def outage(prompt, **options):
        raise providers.ProviderError("unavailable")

    before, route = failed(outage)
    assert [t["description"] for t in team(route + "/replan")["workflow"]["plan"]["tasks"]] == [
        t["description"] for t in before["plan"]["tasks"]]


def test_replan_may_reverse_the_order_of_two_tasks(team, failed):  # noqa: F811
    def outage(prompt, **options):
        raise providers.ProviderError("unavailable")

    _, route = failed(outage)
    plan = team(route + "/replan")["workflow"]["plan"]
    first, second = plan["tasks"][:2]
    assert second["dependencies"] == [first["key"]]
    first["dependencies"], second["dependencies"] = [second["key"]], []
    team(route + "/plan", plan, method="PUT")
    workflow = team(route + "/approve")["workflow"]
    saved = rows(workflow)
    assert json.loads(saved[first["key"]]["dependencies"]) == [saved[second["key"]]["id"]]


def test_second_replan_neither_splits_again_nor_repeats_the_reason(team, failed):  # noqa: F811
    _, route = failed(Model(fail=2))
    plan = team(route + "/replan")["workflow"]["plan"]
    no_retries(plan)
    team(route + "/plan", plan, method="PUT")
    team(route + "/approve")
    workflow = team(route + "/start")["workflow"]
    wait_for_workflow(team, workflow["id"], "failed", timeout=25)
    again = tasks(team(route + "/replan")["workflow"])
    assert set(again) == {task["key"] for task in plan["tasks"]}
    assert again["deliverable"]["description"].count(planning.RETRY_NOTE) == 1


@pytest.mark.parametrize("change,status", [
    ({}, 200),
    ({"allowed_tools": ["calculate"]}, 422),
    ({"assigned_to": "Writer", "tool": "document", "arguments": {"name": "a.md", "content": "x"}}, 422),
    ({"review": True, "deliverables": [{"name": "extra.md", "format": "md", "criteria": []}]}, 422),
    ({"assigned_to": "Nobody"}, 422),
    ({"estimated_tokens": 200000}, 422),
])
def test_customer_may_add_only_reading_and_thinking_to_a_replan(team, failed, change, status):  # noqa: F811
    _, route = failed(Model())
    plan = team(route + "/replan")["workflow"]["plan"]
    for task in plan["tasks"]:
        task.pop("allowed_tools", None)
    team(route + "/plan", plan, method="PUT")
    extra = {**plan["tasks"][-2], "key": "extra", "title": "Extra", "assigned_to": "Analyst",
             "dependencies": [], "estimated_tokens": 1024, **change}
    plan["tasks"][-1]["dependencies"].append("extra")
    plan["tasks"].append(extra)
    team(route + "/plan", plan, method="PUT", status=status)
    if status == 200:
        team(route + "/approve")
        workflow = team(route + "/start")["workflow"]
        assert wait_for_workflow(team, workflow["id"], "completed", timeout=25)


def test_replan_cannot_drop_work_and_is_owner_scoped(team, failed):  # noqa: F811
    _, route = failed(Model())
    team(route + "/replan", owner="b", status=404)
    plan = team(route + "/replan")["workflow"]["plan"]
    for task in plan["tasks"]:
        task["dependencies"] = []
    plan["tasks"] = [task for task in plan["tasks"] if task["key"] in ("deliverable", "prepare_1_deliverable")]
    team(route + "/plan", plan, method="PUT", status=422)


def steps(*items):
    return json.dumps({"steps": [{"title": "Check facts", "description": "List the facts.",
                                  "assigned_to": "Analyst", "allowed_tools": [], **item} for item in items]})


@pytest.mark.parametrize("answer,keys,agents", [
    (steps({}, {"assigned_to": "Writer"}), ["prepare_1_deliverable", "prepare_2_deliverable"], ["Analyst", "Writer"]),
    (steps({"assigned_to": "Nobody"}), ["prepare_1_deliverable"], ["Writer"]),
    (steps({"allowed_tools": ["web_search"]}), ["prepare_1_deliverable"], ["Writer"]),
    (steps(*[{}] * 4), ["prepare_1_deliverable"], ["Writer"]),
    (json.dumps({"steps": [{"title": "x", "tool": "local_agent"}]}), ["prepare_1_deliverable"], ["Writer"]),
    ("no json", ["prepare_1_deliverable"], ["Writer"]),
])
def test_model_may_propose_the_steps_but_not_the_rules(team, failed, monkeypatch, answer, keys, agents):  # noqa: F811
    model = Model()
    _, route = failed(model)
    prompts = []
    monkeypatch.setenv("NEX_AI_PLAN_WITH_PROVIDER", "true")
    monkeypatch.setattr(providers, "generate", lambda prompt, **_: prompts.append(prompt) or {"result": answer})
    plan = tasks(team(route + "/replan")["workflow"])
    added = [key for key in plan if key.startswith("prepare")]
    assert added == keys and [plan[key]["assigned_to"] for key in added] == agents
    assert plan["deliverable"]["dependencies"][-len(keys):] == keys
    assert len(prompts) == 1
    team(route + "/replan", status=409)
    assert len(prompts) == 1  # A refused replan costs nothing.
    monkeypatch.setattr(providers, "generate", Model(fail=0))
    team(route + "/approve")
    workflow = team(route + "/start")["workflow"]
    wait_for_workflow(team, workflow["id"], "completed", timeout=25)


def test_repair_respects_the_task_limit():
    analysis = planning.analyze_objective(OBJECTIVE)
    plan = planning.build_plan(OBJECTIVE, analysis, ["Writer", "Analyst"])
    filler = [plan.tasks[0].model_copy(update={"key": f"t{n}"}) for n in range(planning.MAX_TASKS - len(plan.tasks))]
    plan = plan.model_copy(update={"tasks": plan.tasks + filler})
    repaired, added = planning.repair(plan, {"deliverable": ("Timed out.", "timeout")})
    assert added == [] and len(repaired.tasks) == planning.MAX_TASKS


# --- Subtasks for a colleague -------------------------------------------------

PLANNER = "You are the Project Manager in"


def ask(agent="Analyst", task="Estimate the effort for 3 pages."):
    return f"=== TOOL: ask_colleague ===\n{json.dumps({'agent': agent, 'task': task})}\n=== END TOOL ==="


class Team:
    def __init__(self, *turns):
        self.turns, self.manager, self.colleague = list(turns), [], []

    def __call__(self, prompt, **options):
        name = re.search(r"deliverable-\w+\.md", prompt)
        if "For this verification step" in prompt:
            text = ACCEPT
        elif "A colleague needs this subtask" in prompt:
            self.colleague.append(prompt)
            text = "It takes 12 hours." + HANDOFF
        elif PLANNER in prompt:
            self.manager.append(prompt)
            text = self.turns.pop(0) if self.turns else "Plan: 12 hours." + HANDOFF
        else:
            text = (block(name[0], "# Plan") if name else "Noted.") + HANDOFF
        return usage(text, options)


@pytest.fixture
def delegate(team, monkeypatch):  # noqa: F811
    def run(model, **body):
        monkeypatch.setattr(providers, "generate", model)
        created = team("/workflows/analyze", {
            "objective": "Prepare a project plan with milestones and a timeline as markdown", **body,
        }, status=201)["workflow"]
        assert any("ask_colleague" in task.get("allowed_tools", []) for task in created["plan"]["tasks"])
        route = f"/workflows/{created['id']}"
        team(route + "/approve")
        team(route + "/start")
        done = wait_for_workflow(team, created["id"], "completed", timeout=25)
        return done, [e["payload"] for e in team.get(route + "/events/after/0")["events"] if e["kind"] == "tool.called"]
    return run


def test_employee_gives_a_subtask_to_a_colleague(delegate):
    model = Team(ask())
    done, events = delegate(model)
    assert "You are the Analyst in" in model.colleague[0]
    assert "Estimate the effort for 3 pages." in model.colleague[0]
    assert "It takes 12 hours." in model.manager[1]
    assert "client budget is tight" not in model.manager[1]  # Internal notes stay internal.
    assert events[0]["tool"] == "ask_colleague" and events[0]["outcome"] == "completed"
    with main.database().read() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE workflow_id=? AND assigned_to='Project Manager'",
                           (done["id"],)).fetchone()
        calls = conn.execute("SELECT agent FROM agent_calls WHERE task_id=? ORDER BY id", (row["id"],)).fetchall()
    assert [call[0] for call in calls] == ["Project Manager", "Analyst", "Project Manager"]
    # The colleague's tokens count for the task that asked.
    assert row["tokens_used"] == 3 * 70 and row["reserved_tokens"] == 0


@pytest.mark.parametrize("agent", ["Nobody", "Project Manager", "Reviewer", "Sales"])
def test_subtask_needs_an_available_colleague(team, delegate, agent):  # noqa: F811
    with main.database().transaction() as conn:
        conn.execute("UPDATE agents SET paused=1 WHERE owner_id='a' AND name='Sales'")
    model = Team(ask(agent))
    _, events = delegate(model)
    assert not model.colleague and events[0]["outcome"] == "failed"
    assert "No such available employee" in events[0]["reason"] and "Analyst" in events[0]["reason"]


def test_colleague_cannot_delegate_further(delegate):
    class Chain(Team):
        def __call__(self, prompt, **options):
            if "A colleague needs this subtask" in prompt:
                self.colleague.append(prompt)
                return usage(ask("Writer"), options)
            return super().__call__(prompt, **options)

    model = Chain(ask())
    delegate(model)
    assert len(model.colleague) == 1


def test_subtask_is_blocked_for_an_external_colleague_without_sharing(delegate, monkeypatch):
    import knowledge

    monkeypatch.setattr(knowledge, "_llm_is_local", lambda agent: agent["name"] != "Analyst")
    model = Team(ask())
    _, events = delegate(model)
    assert not model.colleague and events[0]["outcome"] == "failed"
    assert "private-context sharing" in events[0]["reason"]


def test_only_planning_roles_get_subtasks_by_default():
    assert set(agent_tools.TOOLS["ask_colleague"].specialists) == {"project_manager", "developer", "marketer", "sales"}
