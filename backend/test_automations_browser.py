"""The automations page in a real browser, from a finished workflow to a call by another system."""

import json
import urllib.error
import urllib.request

import providers
from playwright.sync_api import expect
from test_browser_auth import browser_origin  # noqa: F401 - shared fixture
from test_connections_browser import page  # noqa: F401 - shared fixture
from test_deliverables import ACCEPT, HANDOFF


def post(url, key, body):
    request = urllib.request.Request(url, json.dumps(body).encode(), {
        "Content-Type": "application/json", "X-NEX-Hook-Key": key}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as reply:
            return reply.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_repeat_a_finished_workflow(page, browser_origin, monkeypatch):  # noqa: F811
    def generate(prompt, **options):
        usage = {"input_tokens": 50, "output_tokens": 20, "estimated": False}
        if options.get("observe"):
            options["observe"]({"provider": "ollama", "model": "m", "outcome": "completed", "duration_ms": 1, **usage})
        text = ACCEPT if "For this verification step" in prompt else "Weekly summary of the figures." + HANDOFF
        return {"result": text, "provider": "ollama", "model": "m", "tool_calls": [], **usage}

    monkeypatch.setattr(providers, "generate", generate)
    page.locator('[data-view="Automations"]').click()
    expect(page.locator("#automationWorkspace")).to_contain_text("No workflow has completed yet")
    page.locator('[data-view="Workforce"]').click()
    page.locator("#wfObjectiveForm [name=objective]").fill("Write a concise weekly summary for the sales team")
    page.locator("#wfAnalyzeObjective").click()
    detail = page.locator("#wfAutonomousDetail")
    detail.locator('[data-wf-workflow-action="approve"]').click()
    detail.locator('[data-wf-workflow-action="start"]').click()
    expect(detail).to_contain_text("Plan review · completed", timeout=20000)
    detail.get_by_text("Repeat this workflow").click()

    form, message = page.locator("#automationForm"), page.locator("#automationMessage")
    form.locator("[name=name]").fill("Monday summary")
    expect(form.locator("[name=weekday]")).to_be_hidden()
    form.locator("[name=start]").select_option("week")
    expect(form.locator("[name=weekday]")).to_be_visible()
    form.locator("[name=timezone]").fill("Mars/Base")
    form.locator("button").click()
    expect(message).to_contain_text("Check your input")
    form.locator("[name=timezone]").fill("Asia/Kolkata")
    form.locator("button").click()
    expect(message).to_have_text("Monday summary is on.")
    weekly = page.locator("[data-automation]").filter(has_text="Monday summary")
    expect(weekly).to_contain_text("Every Monday at 08:00 (Asia/Kolkata) · asks for approval every time")
    expect(page.locator("#automationKey")).to_be_hidden()
    weekly.get_by_text("Run now").click()
    expect(message).to_have_text("The run waits for your approval.")

    form.locator("[name=name]").fill("<i id=planted>From n8n</i>")
    form.locator("[name=start]").select_option("webhook")
    expect(form.locator("[name=time]")).to_be_hidden()
    form.locator("[name=mode]").select_option("run")
    expect(form).to_contain_text("You approve this exact plan now for every later run")
    page.screenshot(path=str(page.shots / "automation-form.png"), full_page=True)
    form.locator("button").click()
    expect(page.locator("#automationKey")).to_be_visible()
    # The name is shown as the typed text, not as markup.
    expect(page.locator("[data-automation] h3").filter(has_text="<i id=planted>From n8n</i>")).to_have_count(1)
    url, key = (page.locator(f"[data-hook-{part}]").inner_text() for part in ("url", "key"))
    assert url.startswith(browser_origin + "/hooks/AUT-")
    page.screenshot(path=str(page.shots / "automations.png"), full_page=True)
    assert post(url, "wrong", {}) == 401 and post(url, key, {"order": 7}) == 202
    page.set_viewport_size({"width": 390, "height": 900})
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.set_viewport_size({"width": 1440, "height": 1000})

    page.locator('[data-view="Automations"]').click()
    assert key not in page.content()
    hook = page.locator("[data-automation]").filter(has_text="From n8n")
    page.once("dialog", lambda dialog: dialog.accept())
    hook.get_by_text("New key").click()
    expect(page.locator("#automationKey")).to_be_visible()
    assert post(url, key, {}) == 401
    hook.get_by_text("Pause", exact=True).click()
    expect(hook).to_contain_text("Paused")
    hook.get_by_text("Latest runs").click()
    hook.get_by_text("Open workflow").click()
    expect(detail).to_contain_text("event-")
    page.locator('[data-view="Automations"]').click()
    page.once("dialog", lambda dialog: dialog.accept())
    hook.get_by_text("Delete", exact=True).click()
    expect(hook).to_have_count(0)
