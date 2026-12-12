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
            "/", "/session.js", "/account.js", "/app.js", "/workforce.js", "/workforce.css",
            "/knowledge.js", "/knowledge.css",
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


def test_workforce_dashboard_creates_reviews_runs_and_cancels(browser_origin, monkeypatch):
    monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
    monkeypatch.setenv("NEX_AI_FALLBACKS", "")
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        Customers(conn).create("workflow-user", "workflow@test.invalid", digest)
        conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id='workflow-user'")

    previous_executor = main.execute_agent
    previous_workflow_invoke = main._workflow_worker.invoke

    def invoke(agent, title, description, context, options):
        if options.get("observe"):
            options["observe"]({
                "provider": "synthetic", "model": "browser-test", "outcome": "completed",
                "duration_ms": 1, "input_tokens": 50, "output_tokens": 20, "estimated": False,
            })
        if options["review"]:
            return {"status": "completed", "provider": "synthetic",
                    "result": '{"verdict":"accept","feedback":"Ready for delivery"}'}
        return {"status": "completed", "provider": "synthetic",
                "result": f"Reviewed deliverable for {title}\nNEXT AGENT CONTEXT\nEvidence-backed handoff"}

    main.execute_agent = invoke
    main._workflow_worker.invoke = invoke
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=shutil.which("google-chrome") or shutil.which("chromium"),
                args=["--disable-background-networking"],
            )
            page = browser.new_page()
            page.set_default_timeout(8000)
            page.goto(browser_origin)
            page.locator("#loginEmail").fill("workflow@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            expect(page.locator("#employeeCount")).to_have_text("6")

            page.get_by_text("Agents", exact=True).click()
            expect(page.locator("[data-wf-agent]")).to_have_count(6)
            expect(page.locator("[data-wf-agent=Writer]")).to_contain_text("writer")
            page.locator("[data-wf-agent=Writer] [data-wf-configure]").click()
            settings = page.locator("#wfSettings")
            expect(settings.locator("[name=provider] option")).to_have_count(2)
            settings.locator("[name=provider]").select_option("ollama")
            settings.locator("button").click()
            expect(settings.locator(".wf-message")).to_have_text("Settings saved.")
            page.get_by_text("Add specialist", exact=True).click()
            form = page.locator("#wfAgentForm")
            form.locator("[name=name]").fill("Data coach")
            form.locator("[name=specialty]").select_option("analyst")
            form.locator("[name=role]").fill("Data coach")
            form.locator("[name=goal]").fill("Explain data clearly")
            form.locator("button").click()
            expect(page.locator("[data-wf-agent='Data coach']")).to_be_visible()

            page.get_by_text("Workforce", exact=True).click()
            task = page.locator("#wfTaskForm")
            task.locator("[name=title]").fill("Write browser test report")
            task.locator("[name=description]").fill("Summarize verified results.")
            task.locator("[name=assigned_to]").select_option("Writer")
            task.locator("[name=review]").check()
            task.locator("#wfCreateTask").click()
            expect(page.get_by_text("Task delegated to the workspace.")).to_be_visible()
            card = page.locator(".wf-task").filter(has_text="Write browser test report")
            expect(card).to_contain_text("Reviewer enabled")
            page.locator("#wfRun").click()
            expect(page.locator("#wfRunMessage")).to_contain_text("1 completed")
            expect(card).to_contain_text("completed")
            card.get_by_text("View handoffs and history").click()
            expect(page.locator("#wfActivity")).to_contain_text("feedback")
            expect(page.locator("#wfActivity")).to_contain_text("Ready for delivery")

            task.locator("[name=title]").fill("Pause and cancel browser task")
            task.locator("[name=assigned_to]").select_option("Designer")
            task.locator("[name=review]").uncheck()
            task.locator("#wfCreateTask").click()
            second = page.locator(".wf-task").filter(has_text="Pause and cancel browser task")
            second.get_by_text("Pause", exact=True).click()
            expect(second).to_contain_text("paused")
            second.get_by_text("Resume", exact=True).click()
            expect(second).to_contain_text("assigned")
            second.get_by_text("Cancel", exact=True).click()
            expect(second).to_contain_text("cancelled")
            expect(page.locator("#wfAvailable")).to_have_text("7")

            objective = page.locator("#wfObjectiveForm")
            objective.locator("[name=objective]").fill("Write a concise market report for investors")
            objective.locator("#wfAnalyzeObjective").click()
            detail = page.locator("#wfAutonomousDetail")
            expect(detail).to_contain_text("Plan review · draft")
            detail.locator('[data-wf-workflow-action="approve"]').click()
            expect(detail).to_contain_text("Plan review · approved")
            detail.locator('[data-wf-workflow-action="start"]').click()
            expect(detail).to_contain_text("Plan review · completed", timeout=10000)
            expect(detail).to_contain_text("QA accepted")
            with page.expect_download() as download_event:
                detail.get_by_text("Download", exact=True).click()
            artifact_download = download_event.value
            assert artifact_download.suggested_filename.endswith(".md")
            assert "Reviewed deliverable" in Path(artifact_download.path()).read_text()
            assert not page.evaluate("localStorage.length || sessionStorage.length || document.cookie")
            browser.close()
    finally:
        main.execute_agent = previous_executor
        main._workflow_worker.invoke = previous_workflow_invoke


def test_knowledge_dashboard_indexes_searches_and_manages_memory(browser_origin, monkeypatch):
    monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
    monkeypatch.setenv("NEX_AI_FALLBACKS", "")
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        Customers(conn).create("knowledge-user", "knowledge@test.invalid", digest)
        conn.execute(
            "UPDATE customers SET email_verified_at=unixepoch() WHERE id='knowledge-user'"
        )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=shutil.which("google-chrome") or shutil.which("chromium"),
            args=["--disable-background-networking"],
        )
        page = browser.new_page()
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda error: errors.append(error.name))
        page.goto(browser_origin)
        page.locator("#loginEmail").fill("knowledge@test.invalid")
        page.locator("#loginPassword").fill(password)
        page.locator("#loginButton").click()
        expect(page.locator("#employeeCount")).to_have_text("6")

        page.get_by_text("Knowledge", exact=True).click()
        expect(page.get_by_role("heading", name="Knowledge & Memory")).to_be_visible()
        base = page.locator("#kmCreateBase")
        base.locator("[name=name]").fill("Browser evidence")
        base.locator("[name=visibility]").select_option("shared")
        base.locator("button").click()
        expect(page.locator("#knowledgeMessage")).to_have_text("Knowledge base created.")

        page.locator("#kmUpload").locator("[name=file]").set_input_files({
            "name": "northstar.md",
            "mimeType": "text/markdown",
            "buffer": b"Northstar customer retention improved in the synthetic Q4 survey.",
        })
        page.locator("#kmUpload").locator("button").click()
        expect(page.locator("#knowledgeMessage")).to_contain_text("queued")
        expect(page.locator("#kmDocumentList .badge")).to_contain_text("indexed", timeout=15000)

        page.get_by_role("button", name="Search & citations").click()
        search = page.locator("#kmSearch")
        search.locator("[name=query]").fill("Northstar customer retention")
        search.locator("button").click()
        expect(page.locator("#kmSearchResults")).to_contain_text("northstar.md")
        expect(page.locator("#kmSearchResults")).to_contain_text("K1")

        page.get_by_role("button", name="Agent memory").click()
        memory = page.locator("#kmMemoryCreate")
        memory.locator("[name=content]").fill("The customer prefers concise evidence summaries.")
        memory.locator("[name=memory_type]").select_option("preference")
        memory.locator("button").click()
        expect(page.locator("#knowledgeMessage")).to_have_text("Memory saved.")
        expect(page.locator("#kmMemoryList textarea")).to_have_value(
            "The customer prefers concise evidence summaries."
        )

        page.get_by_role("button", name="Retention & privacy").click()
        page.on("dialog", lambda dialog: dialog.accept())
        page.locator("#kmSettings [name=external_context_allowed]").check()
        page.locator("#kmSettings button").click()
        expect(page.locator("#knowledgeMessage")).to_have_text(
            "Retention and privacy settings updated."
        )

        page.get_by_role("button", name="Agent memory").click()
        page.locator("#kmMemoryList").get_by_role(
            "button", name="Delete memory"
        ).click()
        expect(page.locator("#kmMemoryList")).to_contain_text(
            "No memory matches this filter."
        )

        page.get_by_role("button", name="Knowledge bases").click()
        page.locator("#kmDocumentList").get_by_role(
            "button", name="Delete document"
        ).click()
        expect(page.locator("#kmDocumentList")).to_contain_text(
            "No documents in this knowledge base."
        )
        page.get_by_role("button", name="Delete base").click()
        expect(page.locator("#knowledgeWorkspace")).to_contain_text(
            "Create or select a knowledge base"
        )
        assert not page.evaluate("localStorage.length || sessionStorage.length || document.cookie")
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
