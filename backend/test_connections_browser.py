"""The connected apps page, the browser sign-in and the approval card in a real browser."""

import json
import os
import secrets
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import bcrypt
import pytest
from playwright.sync_api import expect, sync_playwright

import main
import providers
from database.repositories import Customers
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 - shared fixture
from test_connections import MAIL, URL, call, certificate, world  # noqa: F401 - shared fixtures
from test_deliverables import ACCEPT, HANDOFF
from test_whatsapp import ACCOUNT, NUMBER, TOKEN as SYSTEM_TOKEN, Graph
from workforce import app_sign_in


@pytest.fixture
def page(browser_origin, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
    monkeypatch.setenv("NEX_AI_FALLBACKS", "")
    monkeypatch.setattr(app_sign_in, "origin", lambda: "https://nex.example.com")
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        Customers(conn).create("apps", "apps@test.invalid", bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode())
        conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id='apps'")
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_context(viewport={"width": 1440, "height": 1000}).new_page()
        page.set_default_timeout(10000)
        problems = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(browser_origin)
        page.locator("#loginEmail").fill("apps@test.invalid")
        page.locator("#loginPassword").fill(password)
        page.locator("#loginButton").click()
        expect(page.locator("#employeeCount")).to_have_text("11")
        page.shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", str(tmp_path)))
        yield page
        browser.close()
        assert not problems


def sign_in_server(page, origin, **answer):
    """Stands in for the customer who agrees on the page of the sign-in server."""
    def agree(route):
        asked = {key: value[0] for key, value in parse_qs(urlsplit(route.request.url).query).items()}
        assert "referer" not in route.request.headers
        route.fulfill(status=302, headers={"Location": origin + "/connected.html?" + urlencode(
            {"state": asked["state"], **answer})})
    page.context.route("https://login.example.com/**", agree)


def connect(page, **fields):
    page.locator('[data-view="Connected apps"]').click()
    form = page.locator("#appConnect")
    for name, value in {"name": "crm", "url": URL, **fields}.items():
        form.locator(f"[name={name}]").fill(value)
    form.locator("button").click()


def test_sign_in_permissions_and_approval_from_start_to_finish(page, browser_origin, world, monkeypatch):  # noqa: F811
    turns = [call("find_customer", {"name": "Ada"}), call("send_email", {**MAIL, "text": "<img src=x onerror=alert(1)>"}),
             "The message is ready and waits for approval."]

    def generate(prompt, **options):
        if "For this verification step" in prompt:
            text = ACCEPT
        elif "Task title:\nPrepare the requested deliverable" in prompt:
            text = turns.pop(0) if len(turns) > 1 else turns[0]
        else:
            text = "Noted." + HANDOFF
        usage = {"input_tokens": 50, "output_tokens": 20, "estimated": False}
        if options.get("observe"):
            options["observe"]({"provider": "ollama", "model": "m", "outcome": "completed", "duration_ms": 1, **usage})
        return {"result": text, "provider": "ollama", "model": "m", "tool_calls": [], **usage}

    monkeypatch.setattr(providers, "generate", generate)
    world.open_list, world.tokens = True, set()
    world.tools = [world.tools[0], {**world.tools[1], "description": "<b id=planted>Sends</b>"}]
    sign_in_server(page, browser_origin, code="good", iss=world.issuer)
    connect(page)
    message = page.locator("#appMessage")
    expect(message).to_contain_text("Sign in to finish")
    with page.context.expect_page() as opened:
        message.locator("a").click()
    answer = opened.value
    expect(answer.locator("#connectedMessage")).to_contain_text("crm is signed in")
    assert urlsplit(answer.url).query == "" and answer.url.endswith("/connected.html")
    answer.close()
    expect(message).to_contain_text("crm is signed in")

    card = page.locator("[data-app-connection]")
    expect(card).to_contain_text("Nothing is switched on yet")
    assert page.locator("#planted").count() == 0
    card.get_by_text("Suggest:").click()
    assert card.locator("select").evaluate_all("items => items.map(item => item.value)") == ["read", "approve"]
    page.screenshot(path=str(page.shots / "connected-apps.png"), full_page=True)
    page.set_viewport_size({"width": 390, "height": 900})
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.screenshot(path=str(page.shots / "connected-apps-phone.png"), full_page=True)
    page.set_viewport_size({"width": 1440, "height": 1000})
    card.get_by_text("Save permissions").click()
    expect(message).to_have_text("Permissions saved.")
    expect(card).to_contain_text("2 of 2 tools switched on")

    page.locator('[data-view="Workforce"]').click()
    objective = page.locator("#wfObjectiveForm")
    objective.locator("[name=objective]").fill("Write a friendly message to the customer Ada from our CRM")
    objective.locator("#wfAnalyzeObjective").click()
    detail = page.locator("#wfAutonomousDetail")
    expect(detail).to_contain_text("May use your connected apps, with the permissions you set: crm.")
    detail.locator('[data-wf-workflow-action="approve"]').click()
    expect(detail).to_contain_text("Plan review · approved")
    detail.locator('[data-wf-workflow-action="start"]').click()
    expect(detail).to_contain_text("Plan review · completed", timeout=20000)
    assert world.calls == [("find_customer", {"name": "Ada"})]

    page.locator('[data-view="Dashboard"]').click()
    page.locator("#commandApprovals [data-approval-kind=app]").click()
    request = page.locator("#approvalWorkspace article")
    expect(request).to_contain_text("crm · send_email")
    expect(request).to_contain_text("<img src=x onerror=alert(1)>")  # The exact text, and only as text.
    page.screenshot(path=str(page.shots / "app-approval.png"), full_page=True)
    request.get_by_text("Approve and send").click()
    expect(page.locator("#approvalMessage")).to_have_text("Done. The app answered: send_email ok")
    expect(page.locator("#approvalWorkspace")).to_contain_text("No plans or sensitive actions")
    assert world.calls[1:] == [("send_email", {**MAIL, "text": "<img src=x onerror=alert(1)>"})]
    page.locator('[data-view="Connected apps"]').click()
    expect(page.locator("#appWorkspace")).to_contain_text("crm · send_email · Done")


def test_a_cancelled_sign_in_and_a_foreign_answer_connect_nothing(page, browser_origin, world):  # noqa: F811
    world.open_list, world.tokens = True, set()
    sign_in_server(page, browser_origin, error="access_denied")
    connect(page)
    expect(page.locator("#appMessage a")).to_be_visible()
    # An answer to a sign-in that this tab did not begin is not even sent to the server.
    asked = []
    page.on("request", lambda request: asked.append(request.url) if request.url.endswith("/connections/sign-in") else None)
    stranger = page.context.new_page()
    stranger.goto(browser_origin + "/connected.html?code=stolen&state=" + "x" * 30)
    expect(stranger.locator("#connectedMessage")).to_contain_text("Finishing")
    with page.context.expect_page() as opened:
        page.locator("#appMessage a").click()
    expect(opened.value.locator("#connectedMessage")).to_contain_text("was not completed")
    expect(page.locator("#appMessage")).to_contain_text("was not completed")
    assert not asked and not world.forms
    stranger.goto(browser_origin + "/connected.html")
    expect(stranger.locator("#connectedMessage")).to_have_text("There is no sign-in to finish here.")


def test_tokens_presets_and_disconnecting(page, world):  # noqa: F811
    world.tokens = {"synthetic-token-1"}
    page.locator('[data-view="Connected apps"]').click()
    form = page.locator("#appConnect")
    form.locator("[name=app]").select_option("gmail")
    assert form.locator("[name=url]").input_value() == "https://gmailmcp.googleapis.com/mcp/v1"
    expect(page.locator("#appHint")).to_contain_text("operator of this server must register")
    form.locator("[name=app]").select_option("whatsapp")
    expect(form.locator("[name=url]")).to_be_hidden()
    world.graph = Graph()
    form.get_by_label("Messaging account ID").fill(ACCOUNT)
    form.get_by_label("Phone number ID").fill(NUMBER)
    form.get_by_label("Access token").fill(SYSTEM_TOKEN)
    page.screenshot(path=str(page.shots / "whatsapp-connect.png"), full_page=True)
    form.locator("button").click()
    expect(page.locator("#appMessage")).to_contain_text("whatsapp is connected")
    whatsapp_card = page.locator("[data-app-connection]")
    whatsapp_card.get_by_text("Suggest:").click()
    assert whatsapp_card.locator("select").evaluate_all("items => items.map(item => item.value)") == [
        "read", "read", "approve", "approve"]
    page.screenshot(path=str(page.shots / "whatsapp.png"), full_page=True)
    page.once("dialog", lambda dialog: dialog.accept())
    whatsapp_card.get_by_text("Disconnect").click()
    expect(whatsapp_card).to_have_count(0)
    form.locator("[name=app]").select_option("whatsapp")
    form.locator("[name=app]").select_option("")
    expect(form.locator("[name=url]")).to_be_visible()
    connect(page, token="wrong-token-123")
    expect(page.locator("#appMessage")).to_have_text("The app did not accept the access token.")
    connect(page, token="synthetic-token-1")
    expect(page.locator("#appMessage")).to_contain_text("crm is connected")
    card = page.locator("[data-app-connection]")
    # Letting a tool that may change something run alone needs a second, explicit yes.
    page.once("dialog", lambda dialog: dialog.dismiss())
    card.locator("[data-app-tool=send_email]").select_option("read")
    card.get_by_text("Save permissions").click()
    with main.database().read() as conn:
        assert {row[0] for row in conn.execute("SELECT mode FROM app_tools")} == {"off"}
    assert "synthetic-token-1" not in page.content() and json.dumps(world.calls) == "[]"
    page.once("dialog", lambda dialog: dialog.accept())
    card.get_by_text("Disconnect").click()
    expect(page.locator("#appMessage")).to_contain_text("disconnected")
    expect(card).to_have_count(0)
