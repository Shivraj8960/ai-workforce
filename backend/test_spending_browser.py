"""The spending card and the operator's limit, in a real browser against the real API."""

import os
import secrets
from pathlib import Path

import bcrypt
from playwright.sync_api import expect, sync_playwright

import main
from database.repositories import Customers
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 (fixture)


def test_customer_sets_a_limit_and_the_operator_sets_another(browser_origin, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NEX_AI_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-provider-key-0123456789")
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        for owner, role in (("operator", "platform_admin"), ("member", "customer")):
            digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
            Customers(conn).create(owner, f"{owner}@test.invalid", digest)
            conn.execute("UPDATE customers SET role=?,email_verified_at=unixepoch() WHERE id=?", (role, owner))
        for cost, settled in ((8_200_000, 1), (300_000, 0), (None, 1)):
            conn.execute("""INSERT INTO ai_spending(owner_id,member_id,month,kind,cost_micros,platform_micros,settled)
                VALUES ('member','member',strftime('%Y-%m','now'),'Writer',?,?,?)""", (cost, cost, settled))
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", tmp_path))
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_page(viewport={"width": 1280, "height": 900}, device_scale_factor=2)
        page.set_default_timeout(6000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def sign_in(account, view):
            page.goto(browser_origin)
            page.locator("#loginEmail").fill(account + "@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            page.locator(f'.nav-item[data-view="{view}"]').click()

        sign_in("member", "AI Models")
        spending = page.locator("#modelSpending")
        expect(spending).to_contain_text("$8.50")
        expect(spending).to_contain_text("$0.30 of this is set aside")
        expect(spending).to_contain_text("1 call is not included")
        expect(spending).to_contain_text("With a limit, these cannot be used")
        expect(spending.locator("progress")).to_have_count(0)
        form = page.locator("#modelSpendingForm")
        form.locator("input").fill("10.50")
        form.locator("button").click()
        expect(page.locator("#modelSpendingMessage")).to_have_text("Limit saved.")
        expect(spending).to_contain_text("$2.00")
        expect(spending).to_contain_text("almost reached")
        expect(spending).to_contain_text("Cannot be used while a limit is set")
        page.screenshot(path=shots / "spending-near.png")
        form.locator("input").fill("5")
        form.locator("button").click()
        expect(spending).to_contain_text("The limit is reached.")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=shots / "spending-reached-phone.png")
        page.set_viewport_size({"width": 1280, "height": 900})
        form.locator("input").fill("")
        form.locator("button").click()
        expect(page.locator("#modelSpendingMessage")).to_have_text("Limit removed.")
        expect(spending.locator("progress")).to_have_count(0)

        page.context.clear_cookies()
        page.evaluate("localStorage.clear(); sessionStorage.clear()")
        sign_in("operator", "Account")
        page.locator("#loadAccounts").click()
        change = page.locator("#adminChange")
        change.locator("[name=target]").select_option("member")
        expect(change.locator("[name=limit]")).to_be_hidden()
        change.locator("[name=action]").select_option("ai-limit")
        expect(page.get_by_text("member@test.invalid used $8.50 of AI with your keys this month.")).to_be_visible()
        change.locator("[name=limit]").fill("12")
        change.locator("[name=current_password]").fill(password)
        page.screenshot(path=shots / "spending-operator.png", full_page=True)
        change.locator("button").click()
        expect(page.get_by_text("Account updated.")).to_be_visible()
        change.locator("[name=target]").select_option("member")
        change.locator("[name=action]").select_option("ai-limit")
        expect(change.locator("[name=limit]")).to_have_value("12")
        browser.close()
    assert not errors
    with main.database().read() as conn:
        assert tuple(conn.execute("SELECT customer_micros,platform_micros FROM ai_spending_limits").fetchone()) == (
            None, 12_000_000)
