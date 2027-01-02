"""Recordings of steps, and standing approvals for a few kinds of lists."""

import json
import time

import pytest

import main
from test_computer_work import OBJECTIVE, OPEN, SHOP, Model, answer, computer, signed_in, steps  # noqa: F401 - shared fixture
from test_workforce import team, wait_for_workflow  # noqa: F401 - shared fixture
from workforce import computer_rules, planning

CLICK = {"do": "click", "target": "role:link:Order", "expect": "Order form"}
FILL = {"do": "fill", "target": "role:textbox:Name", "value": "Asha"}
READ = {"do": "read"}
SEND = {"do": "submit", "target": "role:button:Send", "expect": "Order received"}


@pytest.fixture
def work(team, computer):  # noqa: F811
    computer.allow("browser.navigate", "browser.read", "browser.interact", "browser.submit")

    def finish(*lists, remember=None, **options):
        """Run one workflow. Returns its ID and how often the customer was asked."""
        workflow = computer.begin(Model(*(steps(*items) for items in lists), answer()), **options)
        asked, seen = 0, None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            state = team.get(f"/workflows/{workflow}")["workflow"]["status"]
            if state in ("completed", "failed"):
                return workflow, asked
            waiting = [item for item in team.get("/workforce/approvals")["approvals"] if item["kind"] == "computer_steps"]
            if waiting and waiting[0]["id"] != seen:
                seen, asked = waiting[0]["id"], asked + 1
                team(f"/computer/steps/{seen}/approve", {"digest": waiting[0]["digest"], **(
                    {"remember": remember} if remember else {})})
            time.sleep(0.03)
        raise AssertionError(computer.task())
    return finish


def proposals(team, workflow):  # noqa: F811
    return team.get(f"/workflows/{workflow}/computer")["proposals"]


def task_of(team, workflow):  # noqa: F811
    return proposals(team, workflow)[0]["task_id"]


# --- Recordings. ---

def test_steps_that_worked_run_again_with_another_value(team, computer, work):  # noqa: F811
    workflow, _ = work([OPEN, CLICK], [FILL, SEND])
    made = team("/computer/recordings", {"task_id": task_of(team, workflow), "name": " Order a book "}, status=201)
    shown = team.get("/computer/recordings")["recordings"]
    assert [item["id"] for item in shown] == [made["id"]] and shown[0]["name"] == "Order a book"
    assert shown[0]["hosts"] == ["shop.example.com"]
    assert [step.pop("text") for step in shown[0]["steps"]] == [
        f"Open {SHOP}", "Click the link “Order”", "Type “Asha” into the field “Name”", "Send the form with the button “Send”"]
    assert shown[0]["steps"] == [OPEN, CLICK, FILL, SEND]

    computer.site.sent.clear()
    again = [OPEN, CLICK, {**FILL, "value": "Ravi"}, SEND]
    model = Model(answer("Ordered for Ravi."))
    workflow = computer.begin(model, steps=again)
    item = computer.waiting()
    assert computer.site.sent == [] and model.prompts == [], "no model is needed to repeat steps, and nothing ran yet"
    assert [step["text"] for step in item["steps"]][2] == "Type “Ravi” into the field “Name”"
    computer.decide(item)
    wait_for_workflow(team, workflow, "completed", timeout=10)
    assert [action for action, _ in computer.site.sent] == ["browser_open", "browser_click", "browser_fill", "browser_submit"]
    assert computer.site.sent[2][1]["value"] == "Ravi" and "Order received" in model.prompts[0]
    assert len(proposals(team, workflow)) == 1


def test_only_steps_that_really_worked_are_kept(team, computer, work):  # noqa: F811
    bad = {"do": "click", "target": "role:link:Order", "expect": "Something else"}
    workflow, _ = work([OPEN, bad, FILL], [READ])
    made = team("/computer/recordings", {"task_id": task_of(team, workflow), "name": "Look"}, status=201)
    assert [step["do"] for step in team.get("/computer/recordings")["recordings"][0]["steps"]] == ["open", "read"]
    team("/computer/recordings", {"task_id": task_of(team, workflow), "name": "Look"}, status=409)
    team(f"/computer/recordings/{made['id']}", method="DELETE", owner="b", status=404)
    team(f"/computer/recordings/{made['id']}", method="DELETE")
    assert team.get("/computer/recordings")["recordings"] == []


def test_unfinished_foreign_and_useless_tasks_cannot_be_kept(team, computer, monkeypatch):  # noqa: F811
    computer.revoke("browser.interact")
    computer.site.fail["browser_open"] = "no"
    workflow = computer.begin(Model(steps(OPEN), answer()))
    item = computer.waiting()
    body = {"task_id": item["task_id"], "name": "x"}
    team("/computer/recordings", body, status=409)
    team("/computer/recordings", body, owner="b", status=404)
    team("/computer/recordings", {**body, "name": " "}, status=422)
    computer.decide(item)
    wait_for_workflow(team, workflow, "completed")
    team("/computer/recordings", body, status=422)


def test_a_sign_in_is_chosen_again_for_every_run(team, computer, work):  # noqa: F811
    signed_in(computer.id, "shop.example.com")
    workflow, _ = work([OPEN], sign_ins=["shop.example.com"])
    team("/computer/recordings", {"task_id": task_of(team, workflow), "name": "Look"}, status=201)
    kept = team.get("/computer/recordings")["recordings"][0]
    assert kept["sign_ins"] == ["shop.example.com"] and "sign_in" not in kept["steps"][0]
    computer.begin(Model(answer()), steps=[OPEN])
    assert computer.waiting()["steps"][0]["text"] == f"Open {SHOP}"


@pytest.mark.parametrize("bad", [
    [CLICK], [{**OPEN, "url": "https://example.org/"}], [{**OPEN, "sign_in": "shop.example.com"}],
    [OPEN, {"do": "fill", "target": "label:Password", "value": "x"}], [OPEN] * 41,
    [OPEN, *[{**FILL, "value": "x" * 2000}] * 30],
])
def test_steps_sent_by_a_browser_are_checked_like_any_others(team, computer, bad):  # noqa: F811
    computer.allow("browser.navigate", "browser.read", "browser.interact")
    team("/workflows/analyze", {"objective": OBJECTIVE, "computer": {
        "device_record_id": computer.id, "hosts": ["shop.example.com"], "goal": "Look", "steps": bad}}, status=422)


def test_recorded_steps_need_the_permissions_of_the_computer(team, computer):  # noqa: F811
    computer.revoke("browser.interact")
    workflow = computer.begin(Model(answer()), steps=[OPEN, CLICK])
    wait_for_workflow(team, workflow, "failed")
    assert "does not allow these recorded steps: click" in computer.task()["result"]["result"] and computer.site.sent == []


# --- Rules. ---

def test_an_exact_list_is_not_asked_again_and_any_change_is(team, computer, work):  # noqa: F811
    first, asked = work([OPEN, CLICK, FILL], remember="exact")
    assert asked == 1 and proposals(team, first)[0]["by_rule"] is False
    again, asked = work([OPEN, CLICK, FILL])
    assert asked == 0 and proposals(team, again)[0]["by_rule"] is True
    assert [step["outcome"] for step in proposals(team, again)[0]["steps"]] == ["done"] * 3
    rule = team.get("/computer/rules")["rules"][0]
    assert (rule["kind"], rule["uses"], rule["device_name"]) == ("exact", 1, "Laptop")
    for other in ([OPEN, CLICK, {**FILL, "value": "Ravi"}], [OPEN, CLICK], [OPEN, FILL, CLICK], [OPEN, CLICK, FILL, READ]):
        assert work(other)[1] == 1
    assert work([OPEN, CLICK, FILL], hosts=["shop.example.com", "other.example.com"])[1] == 1, "more websites than before"
    team(f"/computer/rules/{rule['id']}", method="DELETE", owner="b", status=404)
    team(f"/computer/rules/{rule['id']}", method="DELETE")
    assert work([OPEN, CLICK, FILL])[1] == 1
    with main.database().read() as conn:
        events = [row[0] for row in conn.execute("SELECT event FROM audit_events WHERE event LIKE 'computer%'")]
    assert {"computer_rule.added", "computer_rule.removed", "computer_steps.approved_by_rule"} <= set(events)


def test_looking_does_not_ask_again_but_everything_else_does(team, computer, work):  # noqa: F811
    computer.site.pages[SHOP + "?q=data"] = computer.site.pages[SHOP]
    computer.site.pages["https://other.example.com/"] = computer.site.pages[SHOP]
    assert work([OPEN, READ], remember="looking")[1] == 1
    assert work([OPEN], [{"do": "scroll", "amount": 300}] if computer else [])[1] == 0
    assert work([{**OPEN, "url": SHOP + "?q=data"}])[1] == 1
    assert work([OPEN], [CLICK])[1] == 1, "the first list only looks, the second does not"
    assert work([OPEN], hosts=["shop.example.com", "other.example.com"])[1] == 1, "a website that the rule does not name"
    signed_in(computer.id, "shop.example.com")
    assert work([OPEN], sign_ins=["shop.example.com"])[1] == 1, "signed in, even opening a page can change something"


def test_a_form_is_never_sent_without_asking(team, computer, work):  # noqa: F811
    computer.begin(Model(steps(OPEN, CLICK, SEND), answer()))
    item = computer.waiting()
    assert item["rules"] == []
    for kind in ("exact", "looking"):
        team(f"/computer/steps/{item['id']}/approve", {"digest": item["digest"], "remember": kind}, status=422)
    assert computer.waiting()["id"] == item["id"] and team.get("/computer/rules")["rules"] == []
    team(f"/computer/steps/{item['id']}/reject", {"digest": item["digest"], "remember": "exact"}, status=422)


def test_a_refused_list_is_never_remembered(team, computer):  # noqa: F811
    computer.allow("browser.navigate", "browser.read")
    computer.begin(Model(steps(OPEN), answer()))
    item = computer.waiting()
    assert item["rules"] == ["exact", "looking"] and item["hosts"] == ["shop.example.com"]
    team(f"/computer/steps/{item['id']}/reject", {"digest": item["digest"], "remember": "looking"}, status=422)
    assert team.get("/computer/rules")["rules"] == [] and computer.waiting()["id"] == item["id"]


def test_a_click_in_an_unknown_page_is_never_remembered():
    grant = {"hosts": ["shop.example.com"]}
    assert computer_rules.offers([CLICK], grant) == [] and computer_rules.offers([OPEN, CLICK], grant) == ["exact"]
    assert computer_rules.offers([READ], grant) == ["looking"]


@pytest.mark.parametrize("change", ["old", "stopped", "offline", "other computer", "other owner"])
def test_a_rule_does_nothing_when_it_should_not(team, computer, work, change):  # noqa: F811
    work([OPEN], remember="looking")
    with main.database().transaction() as conn:
        if change == "old":
            conn.execute("DROP TRIGGER exact_computer_rule")
            conn.execute("UPDATE computer_rules SET created_at=1,expires_at=2")
        if change == "other computer":
            conn.execute("DROP TRIGGER exact_computer_rule")
            conn.execute("""INSERT INTO devices(id,owner_id,device_id,device_name,token_hash,status,created_at)
                SELECT 'other','a','x','Other','y','active',created_at FROM devices LIMIT 1""")
            conn.execute("UPDATE computer_rules SET device_record_id='other'")
        rule = conn.execute("SELECT id FROM computer_rules").fetchone()[0]
        owner = "b" if change == "other owner" else "a"
        if change in ("old", "other computer", "other owner"):
            assert computer_rules.Rules(conn, owner).match(computer.id, [OPEN], {"hosts": ["shop.example.com"]}) is None
            return
        assert computer_rules.Rules(conn, owner).match(computer.id, [OPEN], {"hosts": ["shop.example.com"]}) == rule
    model = Model(lambda _prompt: prepare(), answer())

    def prepare():
        if change == "offline":
            computer.online = False
        else:
            with main.database().transaction() as conn:
                conn.execute("""INSERT INTO account_controls(owner_id,emergency_stop) VALUES('a',1)
                    ON CONFLICT(owner_id) DO UPDATE SET emergency_stop=1""")
        return steps(OPEN)
    computer.site.sent.clear()
    workflow = computer.begin(model)
    deadline = time.monotonic() + 6
    while not proposals(team, workflow) and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)
    assert [item["status"] for item in proposals(team, workflow)] in (["waiting"], ["withdrawn"]) and computer.site.sent == []


def test_an_automation_repeats_recorded_steps_without_asking(team, computer, work, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NEX_PUBLIC_ORIGIN", "https://nex.example.com")
    workflow = computer.begin(Model(answer()), steps=[OPEN, CLICK])
    item = computer.waiting()
    team(f"/computer/steps/{item['id']}/approve", {"digest": item["digest"], "remember": "exact"})
    wait_for_workflow(team, workflow, "completed", timeout=10)
    computer.site.sent.clear()
    made = team("/automations", {"workflow_id": workflow, "name": "Daily", "mode": "run",
                                 "schedule": {"every": "day", "time": "08:00", "timezone": "UTC"}}, status=201)["automation"]
    run = team(f"/automations/{made['id']}/run")["automation"]["runs"][0]
    wait_for_workflow(team, run["workflow_id"], "completed", timeout=10)
    assert [action for action, _ in computer.site.sent] == ["browser_open", "browser_click"]


def test_a_plan_keeps_recorded_steps_short_and_stable():
    size = {"estimated_tokens": 1, "estimated_seconds": 1}
    plan = planning.Plan.model_validate({"objective": "o", "requirements": ["r"], "completion_criteria": ["c"], **size, "tasks": [{
        "key": "computer", "title": "t", "description": "d", "assigned_to": "Computer Agent", "completion_criteria": ["c"],
        "computer": {"device_record_id": "d", "hosts": ["shop.example.com"], "steps": [OPEN, READ]}, **size}]})
    text = planning.plan_json(plan)
    assert json.loads(text)["tasks"][0]["computer"]["steps"] == [OPEN, READ]
    assert planning.plan_json(json.loads(text)) == text
