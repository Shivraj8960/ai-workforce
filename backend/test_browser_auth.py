"""Exercise the shipped HTML/JS against the real API and a loopback SMTP sink."""

import secrets
import shutil
import socket
import threading
from pathlib import Path

import bcrypt
import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright
from starlette.staticfiles import StaticFiles

import main
from database.repositories import Customers


@pytest.fixture
def browser_origin(inbox, monkeypatch):
    frontend = StaticFiles(directory=Path(__file__).resolve().parent.parent / "frontend", html=True)
    ready = threading.Event()

    async def application(scope, receive, send):
        if scope["type"] == "http" and scope["path"] in {
            "/", "/session.js", "/account.js", "/app.js", "/workforce.js", "/workforce.css"
        }:
            return await frontend(scope, receive, send)
        await main.app(scope, receive, send)

    class Server(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets)
            ready.set()

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        monkeypatch.setenv("NEX_PUBLIC_ORIGIN", origin)
        server = Server(uvicorn.Config(application, log_level="error", access_log=False, ws="none"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            assert ready.wait(10)
            yield origin
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive()


def test_browser_registration_recovery_and_protected_dashboard(browser_origin, inbox):
    email = "browser@test.invalid"
    password = secrets.token_urlsafe(18)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=shutil.which("google-chrome") or shutil.which("chromium"),
            args=["--disable-background-networking"],
        )
        page = browser.new_page()
        page.set_default_timeout(6000)
        errors = []
        page.on("pageerror", lambda error: errors.append(error.name))
        page.goto(browser_origin)
        expect(page.locator(".sidebar")).to_be_hidden()
        expect(page.locator("#loginForm")).to_be_visible()
        page.get_by_text("Create account", exact=True).click()
        page.locator("#registerEmail").fill(email)
        page.locator("#registerPassword").fill(password)
        page.locator("#registerButton").click()
        expect(page.locator("#loginMessage")).to_contain_text("verify")
        page.goto(inbox.get(timeout=5))
        expect(page.locator("#verifyButton")).to_be_visible()
        assert not page.evaluate("Boolean(location.hash)")
        page.locator("#verifyButton").click()
        expect(page.locator("#loginMessage")).to_contain_text("Email verified")

        def sign_in():
            page.locator("#loginEmail").fill(email)
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            expect(page.locator("#employeeCount")).to_have_text("6")
            expect(page.locator(".sidebar")).to_be_visible()
            assert page.evaluate("!localStorage.length && !sessionStorage.length && !document.cookie")

        sign_in()
        page.get_by_text("Account", exact=True).click()
        expect(page.locator("#profile")).to_contain_text("Verified")
        expect(page.locator("#sessions")).to_contain_text("This session")
        expect(page.locator("#adminChange")).to_have_count(0)
        page.locator("#logoutButton").click()
        expect(page.locator("#loginMessage")).to_have_text("Signed out.")
        expect(page.locator(".sidebar")).to_be_hidden()
        page.get_by_text("Forgot password?", exact=True).click()
        page.locator("#forgotEmail").fill(email)
        page.locator("#forgotButton").click()
        expect(page.locator("#loginMessage")).to_contain_text("eligible")
        page.goto("about:blank")
        page.goto(inbox.get(timeout=5))
        password = secrets.token_urlsafe(18)
        page.locator("#resetPassword").fill(password)
        page.locator("#resetButton").click()
        expect(page.locator("#loginMessage")).to_contain_text("Password reset")
        page.clock.install()
        sign_in()
        page.clock.fast_forward(20 * 60 * 1000)
        page.get_by_text("Tasks", exact=True).click()
        expect(page.get_by_text("No tasks found.", exact=True)).to_be_visible()
        # The tab is active, but its original JWT is past expiry. Both profile
        # requests must share a single refresh rather than racing each other.
        page.clock.fast_forward(11 * 60 * 1000)
        page.get_by_text("Account", exact=True).click()
        expect(page.locator("#profile")).to_contain_text("Verified")
        with main.database().read() as conn:
            assert conn.execute("SELECT count(*) FROM security_events WHERE event='session.refreshed'").fetchone()[0] == 1
        page.clock.fast_forward(31 * 60 * 1000)
        expect(page.locator("#loginMessage")).to_contain_text("expired")
        expect(page.locator(".sidebar")).to_be_hidden()
        sign_in()
        page.get_by_text("Account", exact=True).click()
        form = page.locator("#changePassword")
        form.locator("[name=current_password]").fill(password)
        password = secrets.token_urlsafe(18)
        form.locator("[name=new_password]").fill(password)
        form.locator("button").click()
        expect(page.locator("#loginMessage")).to_contain_text("Password updated")
        sign_in()
        page.get_by_text("Account", exact=True).click()
        page.locator("#logoutAll").click()
        expect(page.locator("#loginMessage")).to_contain_text("Signed out.")
        assert not errors
        browser.close()


def test_admin_console_requires_reauthentication_and_respects_role_changes(browser_origin):
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        for owner, role in (("operator", "platform_admin"), ("member", "customer")):
            digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
            Customers(conn).create(owner, f"{owner}@test.invalid", digest)
            conn.execute("UPDATE customers SET role=?,email_verified_at=unixepoch() WHERE id=?", (role, owner))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=shutil.which("google-chrome") or shutil.which("chromium"),
            args=["--disable-background-networking"],
        )
        page = browser.new_page()
        page.set_default_timeout(6000)

        def settings(account):
            page.locator("#loginEmail").fill(account + "@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            page.get_by_text("Account", exact=True).click()
            expect(page.locator("#profile")).to_contain_text("Verified")

        page.goto(browser_origin)
        settings("operator")
        expect(page.locator("#closeAccount")).to_be_hidden()
        page.locator("#loadAccounts").click()
        form = page.locator("#adminChange")
        form.locator("[name=target]").select_option("member")
        form.locator("[name=action]").select_option("workspace_admin")
        form.locator("[name=current_password]").fill("incorrect")
        form.locator("button").click()
        expect(page.get_by_role("status").filter(has_text="incorrect")).to_be_visible()
        form.locator("[name=current_password]").fill(password)
        form.locator("button").click()
        expect(page.get_by_text("Account updated.", exact=True)).to_be_visible()
        page.locator("#logoutButton").click()
        settings("member")
        expect(page.locator("#profile")).to_contain_text("workspace admin")
        expect(page.locator("#adminChange")).to_have_count(0)
        page.get_by_text("Load activity", exact=True).click()
        expect(page.locator(".activity")).to_contain_text("account.role_changed")
        with main.database().transaction() as conn:
            conn.execute("UPDATE customers SET role='customer' WHERE id='member'")
        page.get_by_text("Execution", exact=True).click()
        expect(page.locator("#loginMessage")).to_contain_text("expired")
        expect(page.locator(".sidebar")).to_be_hidden()
        browser.close()
