"""The operator looks at the server errors, in a real browser."""

import logging
import os
import secrets
import time
from pathlib import Path

import bcrypt
from playwright.sync_api import expect, sync_playwright

import main
import observability
from database.repositories import Customers
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 (fixture)


def test_the_operator_sees_and_solves_an_error(browser_origin, tmp_path):  # noqa: F811
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        for name, role in (("boss", "platform_admin"), ("ann", "customer")):
            digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
            Customers(conn).create(name, name + "@test.invalid", digest)
            conn.execute("UPDATE customers SET email_verified_at=unixepoch(),role=? WHERE id=?", (role, name))
    try:
        raise RuntimeError("PRIVATE")
    except RuntimeError:
        logging.getLogger("nex.work").exception("A <b>task</b> failed inside the server")
    errors = observability.Errors(observability.errors_path(main.DATABASE))
    deadline = time.monotonic() + 5
    while not errors.list() and time.monotonic() < deadline:
        time.sleep(.05)
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", tmp_path))
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        failures = []

        def account(name):
            page = browser.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2).new_page()
            page.set_default_timeout(6000)
            page.on("pageerror", lambda error: failures.append(str(error)))
            page.goto(browser_origin)
            page.locator("#loginEmail").fill(name + "@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            page.locator('.nav-item[data-view="Account"]').click()
            expect(page.locator("#profile")).to_contain_text("Verified")
            return page

        page = account("boss")
        card = page.locator(".server-errors")
        expect(card).to_contain_text("1 error needs a look.")
        expect(card).to_contain_text("A <b>task</b> failed inside the server")
        card.locator("summary").click()
        expect(card.locator("pre")).to_contain_text("RuntimeError")
        expect(card).not_to_contain_text("PRIVATE")
        card.scroll_into_view_if_needed()
        card.screenshot(path=shots / "errors.png")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        card.get_by_role("button", name="Mark as solved").click()
        expect(card).to_contain_text("Nothing needs a look.")
        expect(card).to_contain_text("Solved · 1 time")

        expect(account("ann").locator(".server-errors")).to_have_count(0)
        browser.close()
    assert not failures
