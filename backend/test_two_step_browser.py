"""Setting up two-step sign-in and signing in with it, in a real browser."""

import os
import secrets
import time
from pathlib import Path

import bcrypt
from playwright.sync_api import expect, sync_playwright

import main
import two_step
from database.repositories import Customers
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 (fixture)


def test_set_up_sign_in_and_turn_off(browser_origin, tmp_path, monkeypatch):  # noqa: F811
    class Clock:
        ahead = 0

        def time(self):
            return time.time() + self.ahead

    clock = Clock()
    monkeypatch.setattr(two_step, "time", clock)
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        for owner, role in (("member", "customer"), ("operator", "platform_admin")):
            digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
            Customers(conn).create(owner, owner + "@test.invalid", digest)
            conn.execute("UPDATE customers SET role=?,email_verified_at=unixepoch() WHERE id=?", (role, owner))
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", tmp_path))
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_page(viewport={"width": 1280, "height": 1000}, device_scale_factor=2)
        page.set_default_timeout(6000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("dialog", lambda dialog: dialog.accept())

        def sign_in(account="member"):
            page.goto("about:blank")
            page.goto(browser_origin)
            page.locator("#loginEmail").fill(account + "@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()

        def account():
            page.locator('.nav-item[data-view="Account"]').click()

        def code():
            clock.ahead += 30
            return two_step._code(secret, int(clock.time()) // 30)

        sign_in()
        account()
        card = page.locator("#twoStep")
        card.locator("[name=current_password]").fill("wrong")
        card.locator("button").click()
        expect(card.locator(".feedback")).to_have_text("Current password is incorrect")
        card.locator("[name=current_password]").fill(password)
        card.locator("button").click()
        expect(card.locator("svg path")).to_be_visible()
        card.locator("summary").click()
        secret = card.locator("code").inner_text().replace(" ", "")
        card.screenshot(path=shots / "two-step-setup.png")
        card.locator("[name=code]").fill("000")
        card.locator("button").click()
        expect(card.locator(".feedback")).to_contain_text("not correct")
        card.locator("[name=code]").fill(code())
        card.locator("button").click()
        codes = card.locator("pre").inner_text().split()
        assert len(codes) == 10
        card.screenshot(path=shots / "two-step-codes.png")
        with page.expect_download() as download:
            card.locator("#downloadCodes").click()
        assert codes[9] in Path(download.value.path()).read_text()
        card.locator("#codesSaved").click()
        expect(card).to_contain_text("10 unused recovery codes")

        sign_in()
        field = page.locator("#loginCode")
        expect(field).to_be_focused()
        page.screenshot(path=shots / "two-step-login.png")
        field.fill("123456")
        page.locator("#loginButton").click()
        expect(page.locator("#loginMessage")).to_contain_text("not correct")
        field.fill(code())
        page.locator("#loginButton").click()
        account()
        card.locator("[name=current_password]").fill(password)
        card.locator("[name=code]").fill(codes[0])
        card.locator("button", has_text="Create new").click()
        fresh = card.locator("pre").inner_text().split()
        assert not set(fresh) & set(codes)

        sign_in()
        field.fill(fresh[0])
        page.locator("#loginButton").click()
        account()
        expect(card).to_contain_text("9 unused recovery codes")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        card.locator("[name=current_password]").fill(password)
        card.locator("[name=code]").fill(code())
        card.locator("button", has_text="Turn off").click()
        card.locator("button", has_text="Set up two-step").wait_for()
        card.locator("[name=current_password]").fill(password)
        card.locator("button").click()
        expect(card.locator("svg path")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        secret = card.locator("code").text_content().replace(" ", "")
        card.locator("[name=code]").fill(code())
        card.locator("button").click()
        card.locator("#codesSaved").click()

        page.set_viewport_size({"width": 1280, "height": 1000})
        sign_in("operator")
        account()
        page.locator("#loadAccounts").click()
        change = page.locator("#adminChange")
        change.locator("[name=target]").select_option("member")
        change.locator("[name=action]").select_option("two-step/disable")
        change.locator("[name=current_password]").fill(password)
        change.locator("button").click()
        expect(page.get_by_text("Account updated.")).to_be_visible()
        sign_in()
        expect(page.locator(".nav-item.active")).to_have_attribute("data-view", "Dashboard")
        expect(page.locator("#loginForm")).to_have_count(0)
        browser.close()
    assert not errors
