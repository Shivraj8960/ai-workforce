"""The visual plan builder and the parts of the server behind it."""

import json
import os
import secrets
from pathlib import Path

import bcrypt
from playwright.sync_api import expect, sync_playwright

import main
from database.repositories import Customers
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 (fixture)
from test_workforce import team  # noqa: F401 (fixture)

OBJECTIVE = "Analyze the figures and write a concise summary"


def waits(workflow):
    return {task["key"]: sorted(task["dependencies"]) for task in workflow["plan"]["tasks"]}


def test_a_plan_changed_elsewhere_is_not_overwritten(team):  # noqa: F811
    first = team("/workflows/analyze", {"objective": OBJECTIVE}, status=201)["workflow"]
    route = f"/workflows/{first['id']}"
    plan = first["plan"]
    plan["tasks"][0]["title"] = "Mine"
    saved = team(f"{route}/plan?version={first['version']}", plan, method="PUT")["workflow"]
    assert saved["version"] == first["version"] + 1 and saved["status"] == "draft" and not saved["approved_digest"]
    plan["tasks"][0]["title"] = "From an old window"
    answer = team(f"{route}/plan?version={first['version']}", plan, method="PUT", status=409)
    assert "changed somewhere else" in str(answer)
    assert team.get(route)["workflow"]["plan"]["tasks"][0]["title"] == "Mine"
    team(f"{route}/plan?version=0", plan, method="PUT", status=422)
    team(f"{route}/plan?version={saved['version']}", plan, method="PUT", owner="b", status=404)
    # Programs that do not send a version work as before.
    team(route + "/plan", plan, method="PUT")
    approved = team(route + "/approve")["workflow"]
    team(f"{route}/plan?version={approved['version']}", plan, method="PUT", status=409)


def test_plan_options_name_only_what_a_plan_may_grant(team):  # noqa: F811
    team("/agents", {"name": "Private coach", "specialty": "analyst", "role": "Coach", "goal": "Explain"},
         owner="b", status=201)
    with main.database().transaction() as conn:
        conn.execute("""INSERT INTO agents(owner_id,name,role,goal,specialty)
            VALUES ('a','Computer Agent','x','x','computer_agent')""")
    options = team.get("/workforce/plan-options")
    agents = {agent["name"]: agent for agent in options["agents"]}
    assert len(agents) == 12 and "Private coach" not in agents
    assert "Private coach" in {agent["name"] for agent in team.get("/workforce/plan-options", owner="b")["agents"]}
    assert agents["Analyst"]["tools"] == ["calculate", "statistics"] and agents["Analyst"]["reads_attachments"]
    assert agents["Computer Agent"]["specialty"] == "computer_agent" and not agents["Computer Agent"]["tools"]
    assert "pdf" in options["formats"] and options["max_tasks"] == 50
    team.get("/workforce/plan-options", owner="nobody", status=401)
    # Everything that is offered is accepted by the check of the plan.
    workflow = team("/workflows/analyze", {"objective": OBJECTIVE}, status=201)["workflow"]
    for name, agent in agents.items():
        if agent["specialty"] != "computer_agent":
            plan = json.loads(json.dumps(workflow["plan"]))
            plan["tasks"][0].update(assigned_to=name, allowed_tools=agent["tools"])
            team(f"/workflows/{workflow['id']}/plan", plan, method="PUT")


def drag(page, source, target, *, drop=True, at=None):
    start, end = source.bounding_box(), target.bounding_box()
    page.mouse.move(start["x"] + start["width"] / 2, start["y"] + start["height"] / 2)
    page.mouse.down()
    x, y = at or (end["width"] / 2, end["height"] / 2)
    page.mouse.move(end["x"] + x, end["y"] + y, steps=6)
    if drop:
        page.mouse.up()


def test_builder_with_mouse_keyboard_and_phone(browser_origin, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
    monkeypatch.setenv("NEX_AI_FALLBACKS", "")
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        Customers(conn).create("ann", "ann@test.invalid", digest)
        conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id='ann'")
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", tmp_path))
    shots.mkdir(parents=True, exist_ok=True)

    def saved():
        with main.database().read() as conn:
            row = conn.execute("SELECT * FROM workflows WHERE owner_id='ann'").fetchone()
        return {**dict(row), "plan": json.loads(row["plan_json"])}

    def sign_in(page):
        page.set_default_timeout(6000)
        page.on("pageerror", lambda error: failures.append(str(error)))
        page.goto(browser_origin)
        page.locator("#loginEmail").fill("ann@test.invalid")
        page.locator("#loginPassword").fill(password)
        page.locator("#loginButton").click()
        expect(page.locator("#employeeCount")).to_have_text("11")
        page.locator('.nav-item[data-view="Workforce"]').dispatch_event("click")

    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        failures = []
        page = browser.new_context(viewport={"width": 1400, "height": 900}, device_scale_factor=2).new_page()
        sign_in(page)
        page.locator("#wfObjectiveForm [name=objective]").fill(OBJECTIVE)
        page.locator("#wfAnalyzeObjective").click()
        detail = page.locator("#wfAutonomousDetail")
        detail.locator("[data-wf-build]").click()
        builder = page.locator(".plan-builder")
        step = lambda key: builder.locator(f"[data-pb-step={key}]")  # noqa: E731
        status = builder.locator(".wf-message")
        save = builder.get_by_role("button", name="Save plan")
        expect(builder.locator("[data-pb-step]")).to_have_count(2)
        before = saved()
        keys = [task["key"] for task in before["plan"]["tasks"]]
        assert keys == ["analysis", "deliverable"]
        expect(save).to_be_disabled()

        # An employee dropped into a stage becomes a step beside the others, also in the first stage.
        drag(page, builder.locator("[data-pb-person=Researcher]"), builder.locator("[data-pb-stage='0'] h3"))
        expect(step("step-1")).to_contain_text("Researcher")
        expect(step("deliverable")).to_contain_text("New step")
        expect(save).to_be_disabled()
        expect(builder.locator(".pb-problems")).to_contain_text("has no instructions yet")
        builder.locator("[data-pb-field=title]").fill("Look up <b>prices</b>")
        builder.locator("[data-pb-field=description]").fill("Collect the prices.")
        # Choosing another step right after typing keeps the text and works with one click.
        step("analysis").click()
        expect(builder.locator("[data-pb-field=title]")).to_have_value(before["plan"]["tasks"][0]["title"])
        expect(step("step-1")).to_contain_text("Look up <b>prices</b>")
        expect(builder.locator(".pb-problems li")).to_have_count(0)
        expect(save).to_be_enabled()

        # Connect two steps, refuse a circle, and remove the connection by clicking its line.
        drag(page, step("analysis").locator(".pb-handle"), step("step-1"))
        expect(status).to_contain_text("waits for")
        expect(builder.locator("[data-pb-stage]")).to_have_count(3)
        drag(page, step("step-1").locator(".pb-handle"), step("analysis"))
        expect(status).to_contain_text("cannot wait for each other")
        page.screenshot(path=shots / "builder.png")
        builder.locator("[data-pb-from=analysis][data-pb-to=step-1] .pb-line-reach").dispatch_event("click")
        expect(status).to_contain_text("no longer waits for")
        builder.get_by_role("button", name="Undo").click()
        expect(builder.locator("[data-pb-stage]")).to_have_count(3)

        # Give a step to someone else, and put a step in front of everything.
        drag(page, builder.locator("[data-pb-person=Marketer]"), step("step-1"))
        expect(step("step-1")).to_contain_text("Marketer")
        drag(page, step("step-1"), builder.locator("[data-pb-gap='0']"), drop=False)
        expect(builder.locator("[data-pb-gap='0']")).to_have_class("pb-gap pb-over")
        page.screenshot(path=shots / "builder-drag.png")
        page.keyboard.press("Escape")
        page.mouse.up()
        expect(builder.locator("[data-pb-stage='0'] [data-pb-step]")).to_contain_text("Analyst")
        drag(page, step("step-1"), builder.locator("[data-pb-gap='0']"))
        expect(builder.locator("[data-pb-stage='0'] [data-pb-step]")).to_contain_text("Marketer")

        # Closing asks first. Nothing was stored so far.
        page.keyboard.press("Escape")
        expect(builder.locator(".pb-discard")).to_contain_text("not saved")
        builder.get_by_role("button", name="Keep editing").click()
        assert saved() == before
        save.click()
        expect(builder).to_have_count(0)
        expect(page.locator("#wfObjectiveMessage")).to_contain_text("Approval is still required")
        after = saved()
        assert after["status"] == "draft" and after["approved_digest"] is None
        assert waits(after) == {"step-1": [], "analysis": ["step-1"], "deliverable": ["analysis", "step-1"]}
        assert after["plan"]["estimated_tokens"] == before["plan"]["estimated_tokens"] + 4096
        expect(detail).to_contain_text("Look up <b>prices</b>")

        # The same with the keyboard alone.
        detail.locator("[data-wf-build]").focus()
        page.keyboard.press("Enter")
        builder.locator("[data-pb-person=Writer]").focus()
        page.keyboard.press("Enter")
        page.keyboard.type("Check numbers")
        page.keyboard.press("Tab")
        page.keyboard.type("Compare all numbers.")
        builder.locator("[data-pb-move]").focus()
        builder.locator("[data-pb-move]").select_option("gap-0")
        expect(builder.locator("[data-pb-stage='0']")).to_contain_text("Check numbers")
        expect(builder.locator("[data-pb-move]")).to_be_focused()
        wait = builder.locator("[data-pb-wait=analysis]")
        expect(wait).to_be_disabled()
        builder.locator("[data-pb-newfile]").select_option("csv")
        expect(builder.locator("[data-pb-file='0']")).to_have_value("result.csv")
        expect(builder.locator("[data-pb-review]")).to_be_disabled()
        step("step-1").locator("button").focus()
        page.keyboard.press("Enter")
        expect(step("step-1").locator("button")).to_be_focused()
        builder.get_by_role("button", name="Remove this step").click()
        builder.locator(".pb-panel").get_by_text("Choose a step").wait_for()

        # Another window was faster. The own changes stay on screen, and nothing is overwritten.
        with main.database().transaction() as conn:
            conn.execute("UPDATE workflows SET version=version+1 WHERE owner_id='ann'")
        save.click()
        expect(status).to_contain_text("changed somewhere else")
        assert waits(saved()) == waits(after)
        with main.database().transaction() as conn:
            conn.execute("UPDATE workflows SET version=version-1 WHERE owner_id='ann'")
        save.click()
        expect(builder).to_have_count(0)
        final = saved()
        assert waits(final) == {"step-2": [], "analysis": ["step-2"], "deliverable": ["analysis", "step-2"]}
        added = final["plan"]["tasks"][-1]
        assert added["title"] == "Check numbers" and added["deliverables"][0]["name"] == "result.csv" and added["review"]

        # A phone: no sideways scrolling, and dragging works with a finger.
        phone = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True,
                                    device_scale_factor=2).new_page()
        sign_in(phone)
        phone.locator("[data-wf-build]").tap()
        builder = phone.locator(".plan-builder")
        expect(builder.locator("[data-pb-step]")).to_have_count(3)
        assert builder.evaluate("item => item.scrollWidth <= innerWidth")
        phone.screenshot(path=shots / "builder-phone.png")
        touch = phone.context.new_cdp_session(phone)
        grip = builder.locator("[data-pb-step=analysis] .pb-grip")
        gap = builder.locator("[data-pb-gap='0']")
        gap.scroll_into_view_if_needed()
        start, end = grip.bounding_box(), gap.bounding_box()
        x, y = start["x"] + 10, start["y"] + start["height"] / 2
        touch.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
        for part in range(1, 9):
            touch.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [
                {"x": x + 10 * part, "y": y + (end["y"] + end["height"] / 2 - y) * part / 8}]})
        touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        expect(builder.locator("[data-pb-stage='0'] [data-pb-step]")).to_contain_text("Analyst")
        builder.locator("[data-pb-step=analysis] .pb-open").tap()
        expect(builder.locator("[data-pb-field=title]")).to_be_visible()
        phone.evaluate("document.documentElement.dataset.theme='light'")
        phone.screenshot(path=shots / "builder-phone-panel.png")
        builder.get_by_role("button", name="Close the plan builder").tap()
        builder.get_by_role("button", name="Discard changes").tap()
        expect(builder).to_have_count(0)
        assert waits(saved()) == waits(final)

        # When the session ends, the window closes and does not cover the sign-in form.
        phone.locator("[data-wf-build]").tap()
        expect(builder).to_be_visible()
        phone.evaluate("dispatchEvent(new CustomEvent('nex-session', {detail: {active: false}}))")
        expect(builder).to_have_count(0)

        # An approved plan offers no builder.
        page.locator('.nav-item[data-view="Dashboard"]').click()
        page.locator('.nav-item[data-view="Workforce"]').click()
        detail.locator('[data-wf-workflow-action="approve"]').click()
        expect(detail).to_contain_text("Plan review · approved")
        expect(detail.locator("[data-wf-build]")).to_have_count(0)
        assert not failures
        browser.close()
