"""A new customer follows the guide to the first finished file, in a real browser."""

import os
import secrets
from pathlib import Path

import bcrypt
from playwright.sync_api import expect, sync_playwright

import main
from database.repositories import Customers
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 (fixture)


def test_from_sign_in_to_the_first_file(browser_origin, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("NEX_AI_PROVIDER", "openai")  # An outside provider, as most servers will have.
    monkeypatch.setenv("NEX_AI_FALLBACKS", "")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        Customers(conn).create("new", "new@test.invalid", digest)
        conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id='new'")

    def invoke(agent, title, description, context, options):
        if options["review"]:
            return {"status": "completed", "provider": "synthetic",
                    "result": '{"verdict":"accept","feedback":"Ready for delivery"}'}
        return {"status": "completed", "provider": "synthetic",
                "result": "# Welcome\n\nYour first week.\nNEXT AGENT CONTEXT\nDone"}

    monkeypatch.setattr(main._workflow_worker, "invoke", invoke)
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", tmp_path))
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2).new_page()
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        answers = [True]
        page.on("dialog", lambda dialog: dialog.accept() if answers.pop() else dialog.dismiss())
        page.goto(browser_origin)
        page.locator("#loginEmail").fill("new@test.invalid")
        page.locator("#loginPassword").fill(password)
        page.locator("#loginButton").click()
        card, current = page.locator("#firstTask"), page.locator("#firstTask .current")
        dashboard = page.locator('.nav-item[data-view="Dashboard"]')

        expect(current).to_contain_text("Get an AI model ready")
        page.screenshot(path=shots / "first-permission.png")
        card.get_by_role("button", name="Read and decide").click()
        consent = page.locator("#kmSettings [name=external_context_allowed]")
        expect(consent).not_to_be_checked()  # The guide leads there and decides nothing.
        consent.check()
        page.locator("#kmSettings button").click()
        expect(page.locator("#kmSettingsMessage")).to_have_text("Settings saved.")

        dashboard.click()
        expect(current).to_contain_text("Say what you need")
        field = page.locator("#ccObjective")
        field.fill("My own words")
        answers.append(False)
        card.get_by_role("button", name="Welcome guide").click()
        expect(field).to_have_value("My own words")
        field.fill("")
        card.get_by_role("button", name="Payment reminder").click()
        card.get_by_role("button", name="Welcome guide").click()
        expect(field).to_have_value("Write a one-page welcome guide for a new employee in a small company, "
                                    "with a checklist for the first week.")
        page.evaluate("scrollTo(0, 0)")
        page.screenshot(path=shots / "first-example.png")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=shots / "first-phone.png")
        page.set_viewport_size({"width": 1280, "height": 900})
        page.locator("#ccSubmit").click()
        detail = page.locator("#wfAutonomousDetail")
        expect(detail).to_contain_text("Plan review · draft")

        dashboard.click()
        expect(current).to_contain_text("Review and start the plan")
        card.get_by_role("button", name="Review the plan").click()
        detail.locator('[data-wf-workflow-action="approve"]').click()
        expect(detail).to_contain_text("Plan review · approved")
        dashboard.click()
        expect(current).to_contain_text("You approved the plan")
        card.get_by_role("button", name="Open the plan").click()
        detail.locator('[data-wf-workflow-action="start"]').click()
        dashboard.click()  # Shows the work while it runs, and the file without another click.
        expect(card.locator("h2")).to_have_text("Your first task is done", timeout=20000)
        page.evaluate("scrollTo(0, 0)")
        page.screenshot(path=shots / "first-done.png")
        with page.expect_download() as download:
            card.get_by_role("button", name="Download the file").click()
        assert "Your first week." in Path(download.value.path()).read_text()
        expect(card.locator("#firstTaskMessage")).to_have_text("Downloaded.")
        page.evaluate("document.documentElement.dataset.theme = 'light'")
        page.wait_for_timeout(400)  # The colours fade.
        page.screenshot(path=shots / "first-light.png")
        button = card.get_by_role("button", name="Download the file")
        button.hover()
        expect(button).to_have_css("background-color", "rgb(68, 106, 25)")  # White text stays readable on it.

        card.get_by_role("button", name="Hide this guide").click()
        expect(card).to_be_hidden()
        page.locator("#openAgents").click()
        with page.expect_response("**/first-task"):
            dashboard.click()
        expect(page.locator("#employeeCount")).to_have_text("11")
        expect(card).to_be_hidden()
        assert page.evaluate("Object.entries(localStorage)") == [["nex-ai:first-task:new", "hidden"]]
        browser.close()
    assert not errors
