"""A customer asks for help and the operator looks at the platform, in a real browser."""

import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bcrypt
from playwright.sync_api import expect, sync_playwright

import main
from database.repositories import Customers
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 (fixture)


def test_help_and_platform(browser_origin, tmp_path):  # noqa: F811
    password = secrets.token_urlsafe(18)
    today = datetime.now(timezone.utc).date()
    with main.database().transaction() as conn:
        for name, role in (("boss", "platform_admin"), ("ann", "customer"), ("anna", "customer")):
            digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
            Customers(conn).create(name, name + "@test.invalid", digest)
            conn.execute("UPDATE customers SET email_verified_at=unixepoch(),role=? WHERE id=?", (role, name))
        conn.executemany("INSERT INTO security_events(owner_id,event) VALUES ('ann',?)", [("login.failed",)] * 25)
        for back in range(1, 30):
            for owner in ("ann", "anna")[:1 + back % 2]:
                conn.execute("INSERT INTO api_usage(owner_id,day,method,route) VALUES (?,?,'GET','/x')",
                             (owner, (today - timedelta(days=back)).isoformat()))
            conn.executemany("""
                INSERT INTO ai_spending(owner_id,member_id,month,kind,cost_micros,platform_micros,settled,created_at)
                VALUES ('ann','ann','2026-12','work',2500,2500,1,unixepoch()-?)""", [(back * 86400,)] * (back % 7 * 3))
        conn.executemany("INSERT INTO agent_calls(owner_id,agent,provider,outcome,duration_ms) VALUES ('ann','Writer','openai',?,1800)",
                         [("completed",)] * 9 + [("timeout",)])
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", tmp_path))
    shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        failures = []

        def account(name, view, link=""):
            page = browser.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2).new_page()
            page.set_default_timeout(6000)
            page.on("pageerror", lambda error: failures.append(str(error)))
            page.goto(browser_origin + link)
            page.locator("#loginEmail").fill(name + "@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            if not link:
                page.locator(f'.nav-item[data-view="{view}"]').click()
            return page

        ann = account("ann", "Help")
        expect(ann.locator("#helpRequests")).to_contain_text("You have not asked anything yet.")
        ann.locator("#helpForm [name=subject]").fill("Export <b>fails</b>")
        ann.locator("#helpForm [name=message]").fill("I press the button.\nNothing happens.")
        ann.locator("#helpForm button").click()
        expect(ann.locator("#helpMessage")).to_contain_text("Sent.")
        expect(ann.locator("#helpRequests")).to_contain_text("Export <b>fails</b>")
        expect(ann.locator('.nav-item[data-view="Platform"]')).to_be_hidden()

        boss = account("boss", "Platform", "/#open=platform")
        expect(boss.locator("#platformUnusual")).to_contain_text("ann@test.invalid")
        expect(boss.locator("#platformUnusual")).to_contain_text("25 ×")
        expect(boss.locator('.nav-item[data-view="Platform"]')).to_be_visible()
        request = boss.locator("#platformSupport .support-request")
        expect(request).to_contain_text("Nothing happens.")
        boss.screenshot(path=shots / "platform.png", full_page=True)
        request.locator("textarea").fill("Please try again now.")
        request.get_by_role("button", name="Send").click()
        expect(boss.locator("#platformMessage")).to_contain_text("Sent.")

        expect(boss.locator(".day-chart-slot")).to_have_count(30)
        boss.locator("#platformSeries").select_option("cost_micros")
        boss.locator(".day-chart-slot").nth(10).hover()
        expect(boss.locator(".day-chart-tip")).to_contain_text("$0.0")
        boss.locator("#platformDays").select_option("7")
        expect(boss.locator(".day-chart-slot")).to_have_count(7)
        boss.locator("#platformSearch input").fill("ann")
        boss.locator("#platformSearch button").click()
        expect(boss.locator("#platformAccount")).to_contain_text("anna@test.invalid")
        boss.locator("#platformAccount [data-look=ann]").click()
        expect(boss.locator("#platformAccount")).to_contain_text("1 × timeout")
        expect(boss.locator("#platformAccount")).to_contain_text("25 × login: failed")
        boss.locator("#platformFind").screenshot(path=shots / "platform-account.png")
        boss.set_viewport_size({"width": 390, "height": 844})
        assert boss.evaluate("document.documentElement.scrollWidth <= innerWidth")
        boss.evaluate("document.documentElement.dataset.theme='light'")
        boss.screenshot(path=shots / "platform-phone.png", full_page=True)

        ann.locator('.nav-item[data-view="Dashboard"]').click()
        ann.locator("#notificationsOpen").click()
        expect(ann.locator("#notificationList")).to_contain_text("Your request for help was answered")
        ann.locator("#notificationList button", has_text="Your request for help").click()
        expect(ann.locator("#helpRequests")).to_contain_text("Please try again now.")
        ann.screenshot(path=shots / "help.png", full_page=True)
        ann.get_by_role("button", name="Close this request").click()
        expect(ann.locator("#helpRequests")).to_contain_text("Closed")
        browser.close()
    assert not failures
