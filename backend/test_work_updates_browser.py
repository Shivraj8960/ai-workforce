"""The setting for emails about work, and the way from such an email into the app."""

import os
import secrets
from pathlib import Path

import bcrypt
from playwright.sync_api import expect, sync_playwright

import main
from database.repositories import Customers
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 (fixture)


def test_setting_and_link(browser_origin, tmp_path, monkeypatch):  # noqa: F811
    for name, value in (("HOST", "smtp.test.invalid"), ("FROM", "nex@test.invalid")):
        monkeypatch.setenv("NEX_SMTP_" + name, value)
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        Customers(conn).create("member", "member@test.invalid", digest)
        conn.execute("UPDATE customers SET email_verified_at=unixepoch()")
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", tmp_path))
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_page(viewport={"width": 1280, "height": 900}, device_scale_factor=2)
        page.set_default_timeout(6000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def sign_in():
            page.locator("#loginEmail").fill("member@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()

        active = page.locator(".nav-item.active")
        page.goto(browser_origin + "/#open=approvals")
        sign_in()
        expect(active).to_have_attribute("data-view", "Approvals")
        assert "#" not in page.url
        for link, view in (("work", "Workforce"), ("automations", "Automations")):
            page.evaluate("link => { location.hash = 'open=' + link; }", link)
            expect(active).to_have_attribute("data-view", view)
        page.evaluate("location.hash = 'open=constructor'")
        expect(active).to_have_attribute("data-view", "Automations")

        page.locator('.nav-item[data-view="Account"]').click()
        box = page.locator("#workUpdates")
        expect(box).to_be_checked()
        expect(page.locator("#workUpdatesNote")).to_contain_text("never contain results")
        page.screenshot(path=shots / "work-updates.png", full_page=True)
        box.uncheck()
        expect(page.get_by_text("Emails about your work are off.")).to_be_visible()
        page.locator('.nav-item[data-view="Dashboard"]').click()
        page.locator('.nav-item[data-view="Account"]').click()
        expect(box).to_be_enabled()
        expect(box).not_to_be_checked()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=shots / "work-updates-phone.png")

        page.goto("about:blank")
        page.goto(browser_origin)
        sign_in()
        expect(active).to_have_attribute("data-view", "Dashboard")
        browser.close()
    assert not errors
    with main.database().read() as conn:
        assert conn.execute("SELECT work_updates FROM email_settings").fetchone()[0] == 0
