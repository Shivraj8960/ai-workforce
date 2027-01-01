"""Ratings of finished work, and the scores of the AI employees."""

import json
import os
import secrets
import uuid
from pathlib import Path

import bcrypt
import pytest
from playwright.sync_api import expect, sync_playwright

import main
from database.repositories import Customers
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 (fixture)
from test_deliverables import ACCEPT, Model, block, deliver  # noqa: F401 (fixture)
from test_workforce import team  # noqa: F401 (fixture)
from workforce.scores import score


def job(owner="a", agent="Writer", status="completed", failure=None, remarks=(), days=0, task=None):
    """One finished run, the way the engine writes it down."""
    again, task, run = task, task or "TASK-" + uuid.uuid4().hex, uuid.uuid4().hex
    with main.database().transaction() as conn:
        if again:
            conn.execute("UPDATE tasks SET status=?,assigned_to=? WHERE id=?", (status, agent, task))
        else:
            conn.execute("INSERT INTO tasks(id,owner_id,title,assigned_to,status) VALUES (?,?,'Draft',?,?)",
                         (task, owner, agent, status))
        conn.execute("""INSERT INTO execution_history(owner_id,task_id,agent,attempt,status,run_id,failure_analysis,created_at)
            VALUES (?,?,?,1,?,?,?,datetime('now',?))""",
                     (owner, task, agent, status, run, failure and json.dumps({"failure_type": failure}), f"-{days} days"))
        for sender in remarks:
            conn.execute("""INSERT INTO agent_messages(owner_id,task_id,run_id,sender,recipient,kind,body)
                VALUES (?,?,?,?,?,'feedback','x')""", (owner, task, run, sender, agent))
    return task


@pytest.mark.parametrize(("parts", "expected"), [
    ((4, 4, 4, 4, 4, 4), None),           # Too little work.
    ((5, 5, 0, 0, 0, 0), 100),
    ((5, 4, 2, 0, 2, 0), 80),             # Too few reviews and ratings to count.
    ((10, 5, 4, 1, 0, 0), 38),            # (0.5 + 0.25) / 2
    ((10, 10, 4, 4, 4, 0), 50),           # Ratings weigh as much as the rest together.
    ((10, 0, 0, 0, 0, 0), 0),
])
def test_score(parts, expected):
    assert score(*parts) == expected


def test_scores_count_only_the_work_of_the_employee(team):  # noqa: F811
    def writer(**kwargs):
        return team.get("/workforce/scores", **kwargs)["agents"]["Writer"]

    nothing = {"score": None, "jobs": 0, "finished": 0, "checked": 0, "first_time": 0, "rated": 0, "good": 0}
    assert writer() == nothing and len(team.get("/workforce/scores")["agents"]) == 11
    job(remarks=["Reviewer"]), job(remarks=["Reviewer", "Reviewer"]), job(remarks=["Manager", "Reviewer"]), job()
    job(status="failed", failure="review_limit")
    # An outage, a cancelled run, old work, other employees and other customers change nothing.
    job(status="failed", failure="timeout"), job(status="failed"), job(days=91), job(agent="Analyst"), job(owner="b")
    assert writer() == {**nothing, "score": 57, "jobs": 5, "finished": 4, "checked": 3, "first_time": 1}
    assert writer(owner="b") == {**nothing, "jobs": 1, "finished": 1}
    team.get("/workforce/scores", owner="nobody", status=401)


def test_a_second_run_is_judged_on_its_own(team):  # noqa: F811
    task = job(status="failed", failure="review_limit", remarks=["Reviewer"] * 3)
    job(task=task, agent="Analyst", remarks=["Reviewer"])
    agents = team.get("/workforce/scores")["agents"]
    assert (agents["Writer"]["jobs"], agents["Writer"]["finished"]) == (1, 0)
    assert (agents["Analyst"]["checked"], agents["Analyst"]["first_time"]) == (1, 1)


def test_customers_rate_their_own_finished_work(team):  # noqa: F811
    def good():
        rows = team.get("/workforce/scores")["agents"]
        return {name: (row["good"], row["rated"]) for name, row in rows.items() if row["rated"]}

    done, failed = job(), job(status="failed", failure="tool_limit")
    path = f"/tasks/{done}/rating"
    team(path, {"good": True}, owner="b", status=404)
    team(path, {"good": True}, owner="nobody", status=401)
    team(f"/tasks/{failed}/rating", {"good": True}, status=409)
    for body in ({}, {"good": 1}, {"good": "yes"}, {"good": True, "agent": "Analyst"}):
        team(path, body, status=422)
    assert good() == {}
    team(path, {"good": True})
    assert good() == {"Writer": (1, 1)}
    assert team.get("/workforce/scores", owner="b")["agents"]["Writer"]["rated"] == 0
    assert {task["id"]: task["good"] for task in team.snapshot()["tasks"]} == {done: 1, failed: None}
    # The task was handed over afterwards. The rating stays with the employee who did the work.
    with main.database().transaction() as conn:
        conn.execute("UPDATE tasks SET assigned_to='Analyst' WHERE id=?", (done,))
    team(path, {"good": False})
    assert good() == {"Writer": (0, 1)}
    # Someone else did it again. The next rating is for them.
    job(task=done, agent="Designer")
    team(path, {"good": True})
    assert good() == {"Designer": (1, 1)}
    with main.database().transaction() as conn:
        conn.execute("UPDATE task_ratings SET created_at=unixepoch()-91*86400")
    assert good() == {}
    team(path, {"good": None})
    assert team.snapshot()["tasks"][0]["good"] is None
    # Nobody did this work, so there is nobody to rate.
    with main.database().transaction() as conn:
        conn.execute("INSERT INTO tasks(id,owner_id,title,status) VALUES ('by-hand','a','Draft','completed')")
    team("/tasks/by-hand/rating", {"good": True}, status=404)


def test_a_real_run_with_a_correction_is_counted(team, deliver):  # noqa: F811
    answers = iter(['{"verdict":"revise","feedback":"Add a total."}', ACCEPT])

    class Corrected(Model):
        def __call__(self, prompt, **options):
            if "For this verification step" in prompt:
                self.review = next(answers)
            return super().__call__(prompt, **options)

    deliver("Write a concise summary of the project as markdown", Corrected([block("result.md", "# Summary\n\nText.")]))
    work = team.get("/workforce/scores")["agents"]
    counted = [row for row in work.values() if row["checked"]]
    assert [(row["checked"], row["first_time"]) for row in counted] == [(1, 0)], work
    file = team.get(f"/workflows/{team.get('/workflows')['workflows'][0]['id']}/deliverables")["deliverables"][0]
    assert file["good"] is None
    team(f"/tasks/{file['task_id']}/rating", {"good": True})
    assert team.get("/workforce/scores")["agents"][file["agent"]]["good"] == 1


def test_rating_in_the_browser(browser_origin, tmp_path):  # noqa: F811
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        Customers(conn).create("ann", "ann@test.invalid", digest)
        conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id='ann'")
    tasks = [job("ann", remarks=["Reviewer"]) for _ in range(5)]
    job("ann", agent="Analyst")
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", tmp_path))
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        failures = []
        page = browser.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2).new_page()
        page.set_default_timeout(6000)
        page.on("pageerror", lambda error: failures.append(str(error)))
        page.goto(browser_origin)
        page.locator("#loginEmail").fill("ann@test.invalid")
        page.locator("#loginPassword").fill(password)
        page.locator("#loginButton").click()
        expect(page.locator("#employeeCount")).to_have_text("11")
        page.locator('.nav-item[data-view="Agents"]').dispatch_event("click")
        writer = page.locator("[data-wf-agent=Writer]")
        expect(writer).to_contain_text("Score 100")
        expect(page.locator("[data-wf-agent=Analyst]")).to_contain_text("No score yet. 1 of 5 jobs")
        for task in tasks[:3]:
            button = page.locator(f'[data-rate-task="{task}"]').get_by_role("button", name="Not good")
            button.click()
            expect(button).to_have_attribute("aria-pressed", "true")
        expect(writer).to_contain_text("Score 50")
        page.screenshot(path=shots / "scores.png")
        writer.locator("[data-wf-open-agent]").click()
        identity = page.locator("#agentIdentity")
        expect(identity).to_contain_text("The Reviewer accepted 5 of 5 the first time. You rated 0 of 3 as good.")
        # Pressing the same button again takes the rating back.
        button = page.locator(f'[data-rate-task="{tasks[0]}"]').get_by_role("button", name="Not good")
        expect(button).to_have_attribute("aria-pressed", "true")
        button.click()
        expect(button).to_have_attribute("aria-pressed", "false")
        expect(identity).to_contain_text("You rated 0 of 2 as good. Ratings count from 3 on.")
        expect(identity).to_contain_text("Score 100")
        page.screenshot(path=shots / "scores-agent.png", full_page=True)
        with main.database().read() as conn:
            assert conn.execute("SELECT count(*) FROM task_ratings").fetchone()[0] == 2
        assert not failures
        browser.close()
