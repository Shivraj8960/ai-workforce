"""Exercise the shipped HTML/JS against the real API and a loopback SMTP sink."""

import base64
import json
import os
import re
import secrets
import socket
import threading
import uuid
from pathlib import Path

import bcrypt
import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright
from starlette.staticfiles import StaticFiles

import main
from database.repositories import Customers
from test_attachments import pdf


def _launch_chromium(playwright):
    # Use the same Playwright-managed headless shell as the Local Agent.
    return playwright.chromium.launch(
        headless=True,
        chromium_sandbox=True,
        args=["--disable-background-networking"],
    )


@pytest.fixture
def browser_origin(inbox, monkeypatch):
    frontend = StaticFiles(directory=Path(__file__).resolve().parent.parent / "frontend", html=True)
    ready = threading.Event()

    async def application(scope, receive, send):
        if scope["type"] == "http" and scope["path"] in {
            "/", "/session.js", "/account.js", "/app.js", "/app.css", "/workforce.js", "/workforce.css",
            "/knowledge.js", "/knowledge.css", "/computer.js", "/computer.css",
            "/models.js", "/connections.js", "/automations.js", "/steps.js", "/connected.html", "/connected.js", "/billing.js", "/team.js", "/first-task.js", "/pricing.html", "/pricing.js",
            "/legal.js", "/support.js", "/platform.js", "/builder.js", "/scores.js", "/privacy.html", "/terms.html",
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
        server = Server(uvicorn.Config(application, log_level="error", access_log=False, ws="websockets-sansio"))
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
        browser = _launch_chromium(playwright)
        page = browser.new_page()
        # Install before the application creates any session or polling timers.
        page.clock.install()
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
            expect(page.locator("#employeeCount")).to_have_text("11")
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


def test_real_browser_synthetic_payment_lifecycle(browser_origin, monkeypatch):
    import hashlib
    import hmac
    import http.client
    import time
    import billing

    secret = "synthetic-browser-payment-webhook-never-live"
    monkeypatch.setenv("NEX_ENV", "development")
    monkeypatch.setenv("NEX_BILLING_PROVIDER", "mock")
    monkeypatch.setenv("NEX_BILLING_ALLOW_MOCK", "true")
    monkeypatch.setenv("NEX_BILLING_SYNTHETIC_STRIPE_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(
        http.client, "HTTPSConnection",
        lambda *args, **kwargs: pytest.fail("Synthetic payments must not open HTTPS connections"),
    )
    original = billing.SyntheticPaymentOrchestrator.create_checkout

    def local_checkout(self, *args, **kwargs):
        # The test serves HTML over loopback HTTP; no return URL is navigated.
        kwargs["origin"] = "https://synthetic.test.invalid"
        return original(self, *args, **kwargs)

    monkeypatch.setattr(billing.SyntheticPaymentOrchestrator, "create_checkout", local_checkout)
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        for owner in ("payment-browser", "payment-reviewer"):
            Customers(conn).create(owner, f"{owner}@test.invalid", digest)
            conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id=?", (owner,))
        conn.execute("UPDATE customers SET role='platform_admin' WHERE id='payment-reviewer'")
        conn.execute("""
            INSERT INTO billing_plans(
                id,slug,name,amount_minor,currency,billing_interval,credits_per_period,seat_limit
            ) VALUES('browser-paid','browser-paid','Browser Paid',2500,'USD','month',1000,4)
        """)

    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        context = browser.new_context()
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def login(target, owner):
            target.goto(browser_origin)
            target.locator("#loginEmail").fill(f"{owner}@test.invalid")
            target.locator("#loginPassword").fill(password)
            target.locator("#loginButton").click()
            expect(target.locator("#employeeCount")).to_have_text("11")
            target.get_by_role("button", name="Billing & Team").click()
            expect(target.locator("#billingMessage")).to_have_text("")

        def webhook(event_id, event_type, obj):
            raw = json.dumps({"id": event_id, "type": event_type, "data": {"object": obj}})
            timestamp = int(time.time())
            signature = hmac.new(
                secret.encode(), f"{timestamp}.{raw}".encode(), hashlib.sha256,
            ).hexdigest()
            response = context.request.post(
                browser_origin + "/billing/webhooks/stripe", data=raw,
                headers={"Content-Type": "application/json",
                         "Stripe-Signature": f"t={timestamp},v1={signature}"},
            )
            assert response.status == 200, response.text()

        login(page, "payment-browser")
        expect(page.locator("#billingAdminPayments")).to_have_count(0)
        page.locator("#billingPaymentProvider").select_option("stripe")
        page.locator('[data-plan-id="browser-paid"]').click()
        expect(page.locator("#checkoutMessage")).to_contain_text("No provider request or payment occurred")
        with main.database().read() as conn:
            operation = conn.execute("""
                SELECT checkout_id,provider_resource_id FROM billing_provider_operation_events
                WHERE owner_id='payment-browser' AND status='pending'
            """).fetchone()
        webhook("evt_browser_setup", "checkout.session.completed", {
            "id": operation["provider_resource_id"], "client_reference_id": operation["checkout_id"],
            "mode": "subscription", "payment_status": "unpaid", "subscription": "sub_browser",
        })
        webhook("evt_browser_payment_failed", "invoice.payment_failed", {
            "id": "in_browser", "subscription": "sub_browser", "payment_intent": "pi_browser",
            "amount_due": 2500, "currency": "usd",
        })
        webhook("evt_browser_paid", "invoice.paid", {
            "id": "in_browser", "subscription": "sub_browser", "payment_intent": "pi_browser",
            "amount_paid": 2500, "currency": "usd",
        })
        page.get_by_role("button", name="Billing & Team").click()
        expect(page.locator(".billing-checkouts")).to_contain_text("succeeded")
        page.get_by_role("button", name="Request refund", exact=True).click()
        expect(page.locator(".billing-refund-status")).to_contain_text("requested")

        reviewer_context = browser.new_context()
        reviewer = reviewer_context.new_page()
        login(reviewer, "payment-reviewer")
        expect(reviewer.locator("#billingAdminRefunds")).to_contain_text("Refund review")
        reviewer.locator('[data-refund-decision="approve"]').click()
        expect(reviewer.locator("#billingAdminMessage")).to_contain_text("Refund approved")
        with main.database().read() as conn:
            refund = conn.execute("""
                SELECT provider_resource_id FROM billing_provider_operation_events
                WHERE owner_id='payment-browser' AND operation='refund' AND status='pending'
            """).fetchone()[0]
        webhook("evt_browser_refund", "refund.updated", {
            "id": refund, "payment_intent": "pi_browser", "amount": 2500, "status": "succeeded",
        })
        page.get_by_role("button", name="Billing & Team").click()
        expect(page.locator(".billing-refund-status")).to_contain_text("processed")
        page.locator("#cancelSubscription").click()
        expect(page.locator("#cancelSubscription")).to_have_text("Cancellation scheduled")
        webhook("evt_browser_cancel", "customer.subscription.deleted", {"id": "sub_browser"})
        reviewer.locator("#runBillingReconcile").click()
        expect(reviewer.locator("#billingAdminMessage")).to_contain_text("healthy")
        with main.database().read() as conn:
            assert conn.execute("""
                SELECT status FROM billing_subscriptions WHERE owner_id='payment-browser'
            """).fetchone()[0] == "canceled"
            assert conn.execute("""
                SELECT count(*) FROM billing_provider_operation_events WHERE network_attempts<>0
            """).fetchone()[0] == 0
        assert not errors
        browser.close()


def test_team_invitation_can_be_accepted_from_billing_workspace(browser_origin, inbox):
    owner_password = secrets.token_urlsafe(18)
    member_password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        Customers(conn).create(
            "invite-owner", "invite-owner@test.invalid",
            bcrypt.hashpw(owner_password.encode(), bcrypt.gensalt(4)).decode(),
        )
        Customers(conn).create(
            "invite-member", "invite-member@test.invalid",
            bcrypt.hashpw(member_password.encode(), bcrypt.gensalt(4)).decode(),
        )
        conn.execute("UPDATE billing_plans SET seat_limit=2 WHERE id='plan_free'")

    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_page()
        page.set_default_timeout(8000)
        errors = []
        request_urls = []
        console_output = []
        page.on("pageerror", lambda error: errors.append(error.name))
        page.on("request", lambda request: request_urls.append(request.url))
        page.on("console", lambda message: console_output.append(message.text))

        def sign_in(email, password):
            page.locator("#loginEmail").fill(email)
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            expect(page.locator("#employeeCount")).to_have_text("11")

        def received_token():
            mail, recipients = inbox.deliveries.get(timeout=5)
            assert recipients == ("invite-member@test.invalid",)
            assert mail["To"] == recipients[0]
            plain = mail.get_body(preferencelist=("plain",)).get_content()
            tokens = [line for line in plain.splitlines() if re.fullmatch(r"[\w-]{43}", line)]
            assert len(tokens) == 1
            assert tokens[0] not in mail["Subject"]
            return tokens[0]

        page.goto(browser_origin)
        sign_in("invite-owner@test.invalid", owner_password)
        page.locator('[data-view="Billing & Team"]').click()
        onboarding = page.locator("#billingOnboarding")
        expect(onboarding).to_be_visible()
        onboarding.locator('[name="name"]').fill("Synthetic Invitation Team")
        # The visible form must already intercept submits while members load.
        held = []
        page.route("**/billing/organization/members", lambda route: held.append(route), times=1)
        onboarding.locator("button").click()
        invite_form = page.locator("#billingInvite")
        expect(invite_form).to_be_visible()
        invite_form.locator('[name="email"]').fill("invite-member@test.invalid")
        with page.expect_response(
            lambda response: response.url.endswith("/billing/organization/invites")
            and response.request.method == "POST"
        ) as invite_response:
            invite_form.locator("button").click()
        held[0].continue_()
        assert invite_response.value.status == 201
        invite_result = invite_response.value.json()
        assert invite_result["delivery_status"] == "sent"
        assert "invite_token" not in invite_result
        expect(page.locator("#billingInviteMessage")).to_contain_text(
            "mail server accepted the invitation",
        )
        first_token = received_token()
        assert page.evaluate("!localStorage.length && !sessionStorage.length && !document.cookie")
        expect(page.locator("#billingInvites")).to_contain_text("invite-member@test.invalid")
        resend = page.locator("#billingInvites [data-resend-invite]")
        inbox.smtp_handler.reject_delivery = True
        resend.click()
        expect(page.locator("#billingInviteMessage")).to_contain_text("could not be confirmed")
        manual = page.locator("#billingManualInvite")
        fallback = manual.locator("input")
        expect(fallback).to_have_attribute("type", "password")
        manual_token = fallback.input_value()
        assert manual_token and manual_token != first_token
        assert manual_token not in page.content()
        assert inbox.deliveries.empty()
        manual.get_by_role("button", name="Show token").click()
        expect(fallback).to_have_attribute("type", "text")
        assert page.evaluate("!localStorage.length && !sessionStorage.length && !document.cookie")
        inbox.smtp_handler.reject_delivery = False
        with page.expect_response(
            lambda response: response.url.endswith(
                f"/billing/organization/invites/{invite_result['id']}/resend",
            ) and response.request.method == "POST"
        ) as resend_response:
            resend.click()
        assert resend_response.value.status == 200
        assert resend_response.value.json()["delivery_status"] == "sent"
        assert "invite_token" not in resend_response.value.json()
        expect(page.locator("#billingInviteMessage")).to_contain_text(
            "mail server accepted the updated invitation",
        )
        expect(manual).to_be_hidden()
        assert not fallback.input_value()
        invite_token = received_token()
        assert invite_token not in (first_token, manual_token)

        page.locator("#logoutButton").click()
        expect(page.locator("#loginForm")).to_be_visible()
        sign_in("invite-member@test.invalid", member_password)
        page.locator('[data-view="Billing & Team"]').click()
        accept_form = page.locator("#billingAcceptInvite")
        expect(accept_form).to_be_visible()
        token_input = accept_form.locator("#billingInviteToken")
        expect(token_input).to_have_attribute("type", "password")
        token_element = token_input.evaluate_handle("element => element")
        token_input.fill(manual_token)
        assert accept_form.evaluate("form => !Array.from(new FormData(form)).length")
        accept_form.locator("button").click()
        expect(page.locator("#billingAcceptInviteMessage")).to_contain_text("not found or expired")
        assert not token_input.input_value()
        token_input.fill(invite_token)
        assert invite_token not in page.url
        assert page.evaluate("!localStorage.length && !sessionStorage.length && !document.cookie")
        with page.expect_response(
            lambda response: response.url.endswith("/billing/invites/accept")
            and response.request.method == "POST"
        ) as accept_response:
            accept_form.locator("button").click()
        assert accept_response.value.status == 200
        assert accept_response.value.request.post_data_json == {"token": invite_token}
        for token in (first_token, manual_token, invite_token):
            assert all(token not in text for text in request_urls + console_output)
        assert page.evaluate("!localStorage.length && !sessionStorage.length && !document.cookie")
        expect(page.locator("#billingMessage")).to_have_text("Team invitation accepted.")
        expect(page.locator("#billingMembers")).to_contain_text("invite-member@test.invalid")
        assert token_element.evaluate("(element) => element.value") == ""
        expect(page.locator("#billingAcceptInvite")).to_have_count(0)
        with main.database().read() as conn:
            membership = conn.execute("""
                SELECT owner_id,member_id,role FROM organization_members
                WHERE member_id='invite-member'
            """).fetchone()
            assert tuple(membership) == ("invite-owner", "invite-member", "member")
        assert not errors
        browser.close()


@pytest.fixture
def devices_page(browser_origin):
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        Customers(conn).create("devices-user", "devices@test.invalid", digest)
    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_page()
        # Pairing expiry and the existing login timer must share one clock.
        page.clock.install()
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda error: errors.append(error.name))
        page.goto(browser_origin)
        page.locator("#loginEmail").fill("devices@test.invalid")
        page.locator("#loginPassword").fill(password)
        page.locator("#loginButton").click()
        expect(page.locator("#employeeCount")).to_have_text("11")
        yield page
        browser.close()
        assert not errors


def test_devices_navigation_ignores_late_dashboard_and_permission_responses(devices_page):
    page = devices_page
    registry = main.get_device_registry()
    code = registry.create_pairing_code("devices-user")
    registry.exchange_pairing_code(code["pairing_code"], str(uuid.uuid4()), "Test laptop")

    # Hold each load at a known boundary and await the original render after
    # navigating. The second visit reuses the same DOM IDs and device ID.
    for endpoint in ("status", "devices/*/permissions"):
        held = []
        url = "**/computer/agent/" + endpoint
        page.route(url, lambda route: held.append(route), times=1)
        with page.expect_request(url):
            page.evaluate("() => { window.oldLoad = renderComputerDashboard(); }")
        page.locator('[data-view="Billing & Team"]').click()
        expect(page.locator("#billingOnboarding")).to_be_visible()
        if endpoint == "status":
            held[0].continue_()
            page.evaluate("() => window.oldLoad")
            expect(page.locator("#billingOnboarding")).to_be_visible()
        else:
            page.locator('[data-view="Devices"]').click()
            permissions = page.locator("[data-device-permissions]")
            expect(permissions).to_have_text("No capabilities granted.")
            held[0].fulfill(status=503, json={"detail": "Stale permissions"})
            page.evaluate("() => window.oldLoad")
            expect(permissions).to_have_text("No capabilities granted.")
            expect(page.locator("[data-computer-device]")).to_contain_text("Test laptop")
            expect(page.locator("[data-permission-form]")).to_have_count(1)


def test_devices_pairing_is_single_flight_retryable_and_expires(devices_page):
    page = devices_page
    page.locator('[data-view="Devices"]').click()
    expect(page.locator("#computer-devices")).to_contain_text("No paired devices")
    button = page.locator("#computer-pair")
    display = page.locator("#computer-pairing")
    url = "**/computer/agent/pairing-codes"
    held = []
    page.route(url, lambda route: held.append(route), times=1)
    with page.expect_request(url):
        button.click()
    expect(button).to_be_disabled()
    # Dispatch directly as well as relying on the browser's disabled control.
    button.dispatch_event("click")
    held[0].continue_()
    expect(button).to_be_enabled()
    expect(display.locator("code")).to_have_count(1)
    expect(display).to_contain_text("Expires")
    with main.database().read() as conn:
        assert conn.execute("SELECT count(*) FROM pairing_codes").fetchone()[0] == 1

    page.route(url, lambda route: route.fulfill(status=429, json={"detail": "Try again"}), times=1)
    button.click()
    expect(display).to_have_text("Try again")
    expect(button).to_be_enabled()
    button.click()
    expect(display.locator("code")).to_have_count(1)
    expect(button).to_be_enabled()
    with main.database().read() as conn:
        assert conn.execute("SELECT count(DISTINCT code_hash) FROM pairing_codes").fetchone()[0] == 2
    assert not page.evaluate("Boolean(localStorage.length || sessionStorage.length || document.cookie)")
    page.clock.fast_forward(301_000)
    expect(display.locator("code")).to_have_count(0)
    expect(display).to_contain_text("expired")


def test_devices_pairing_code_does_not_follow_navigation(devices_page):
    page = devices_page
    devices = page.locator('[data-view="Devices"]')
    devices.click()
    expect(page.locator("#computer-devices")).to_contain_text("No paired devices")
    button = page.locator("#computer-pair")
    held = []
    url = "**/computer/agent/pairing-codes"
    page.route(url, lambda route: held.append(route), times=1)
    with page.expect_request(url):
        button.click()
    page.locator('[data-view="Billing & Team"]').click()
    expect(page.locator("#billingOnboarding")).to_be_visible()
    devices.click()
    expect(page.locator("#computer-devices")).to_contain_text("No paired devices")
    expect(button).to_be_disabled()
    held[0].continue_()
    expect(button).to_be_enabled()
    expect(page.locator("#computer-pairing")).to_be_empty()
    button.click()
    expect(page.locator("#computer-pairing code")).to_have_count(1)
    page.locator("#logoutButton").click()
    expect(page.locator("#loginForm")).to_be_visible()
    expect(page.locator("#computer-pairing")).to_have_count(0)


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
        if "must fail" in title:
            return {"status": "failed", "result": "The provider has <b>no room</b> left."}
        return {"status": "completed", "provider": "synthetic",
                "result": f"Reviewed deliverable for {title}\nNEXT AGENT CONTEXT\nEvidence-backed handoff"}

    main.execute_agent = invoke
    main._workflow_worker.invoke = invoke
    try:
        with sync_playwright() as playwright:
            browser = _launch_chromium(playwright)
            page = browser.new_page()
            page.set_default_timeout(8000)
            page.goto(browser_origin)
            page.locator("#loginEmail").fill("workflow@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            expect(page.locator("#employeeCount")).to_have_text("11")

            page.get_by_text("Agents", exact=True).click()
            expect(page.locator("[data-wf-agent]")).to_have_count(11)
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
            expect(card.locator(".wf-problem")).to_have_count(0)

            task.locator("[name=title]").fill("This job must fail")
            task.locator("[name=review]").uncheck()
            task.locator("#wfCreateTask").click()
            broken = page.locator(".wf-task").filter(has_text="This job must fail")
            expect(broken).to_contain_text("assigned")
            page.locator("#wfRun").click()
            expect(broken.locator(".wf-problem")).to_have_text(
                "Why it failed: The provider has <b>no room</b> left.")
            expect(broken).to_contain_text("Stopped")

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
            expect(page.locator("#wfAvailable")).to_have_text("12")

            objective = page.locator("#wfObjectiveForm")
            objective.locator("[name=objective]").fill("Analyze figures and write a concise market report for investors")
            objective.locator("#wfAnalyzeObjective").click()
            detail = page.locator("#wfAutonomousDetail")
            expect(detail).to_contain_text("Plan review · draft")
            expect(detail).to_contain_text("May use on its own, read only: calculate, statistics")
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


def test_task7_shell_projects_approvals_attachments_and_deliverables(
    browser_origin, monkeypatch, tmp_path,
):
    monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
    monkeypatch.setenv("NEX_AI_FALLBACKS", "")
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        Customers(conn).create("task7-user", "task7@test.invalid", digest)
        conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id='task7-user'")

    prior_invoke = main._workflow_worker.invoke
    prior_plan = main.generate_plan
    attachment_context_seen = []

    def invoke(agent, title, description, context, options):
        if "Customer-approved synthetic brief." in str(context):
            attachment_context_seen.append(True)
        if options.get("observe"):
            options["observe"]({
                "provider": "synthetic", "model": "task7-browser",
                "outcome": "completed", "duration_ms": 1,
                "input_tokens": 40, "output_tokens": 20, "estimated": False,
            })
        if options["review"]:
            return {"status": "completed", "provider": "synthetic",
                    "result": '{"verdict":"accept","feedback":"Synthetic evidence was checked."}'}
        return {
            "status": "completed", "provider": "synthetic",
            "result": f"Reviewed synthetic deliverable for {title}\nNEXT AGENT CONTEXT\n"
                      "The uploaded synthetic evidence was considered.",
        }

    def project_plan(goal, observe=None):
        return json.dumps([
            {"title": "Review the project goal", "description": goal,
             "assigned_to": "analyst", "dependencies": []},
            {"title": "Prepare project research", "description": goal,
             "assigned_to": "researcher", "dependencies": [1]},
            {"title": "Draft project summary", "description": goal,
             "assigned_to": "writer", "dependencies": [2]},
        ])

    main._workflow_worker.invoke = invoke
    main.generate_plan = project_plan
    screenshots = Path(os.environ.get(
        "NEX_TEST_ARTIFACT_DIR", str(tmp_path),
    )) / "screenshots"
    screenshots.mkdir(parents=True, exist_ok=True)
    try:
        with sync_playwright() as playwright:
            browser = _launch_chromium(playwright)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            page.set_default_timeout(10000)
            page.on("pageerror", lambda error: pytest.fail(f"Browser page error: {error}"))
            page.goto(browser_origin)
            page.locator("#loginEmail").fill("task7@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            expect(page.locator("#employeeCount")).to_have_text("11")
            expect(page.locator("#globalSearchOpen")).to_be_visible()
            page.screenshot(path=str(screenshots / "command-center-dark.png"), full_page=True)

            page.locator("#themeToggle").click()
            expect(page.locator("html")).to_have_attribute("data-theme", "light")
            page.screenshot(path=str(screenshots / "command-center-light.png"), full_page=True)
            page.locator("#themeToggle").click()
            page.locator("#sidebarToggle").click()
            assert "sidebar-collapsed" in page.locator(".app").get_attribute("class")
            page.locator("#sidebarToggle").click()

            page.locator("#globalSearchOpen").click()
            page.locator("#globalSearchInput").fill("Writer")
            page.locator("#globalSearchForm button[type=submit]").click()
            expect(page.locator("#globalSearchResults")).to_contain_text("Writer")
            page.locator(".search-result").filter(has_text="Writer").first.click()
            expect(page.locator("[data-wf-agent]")).to_have_count(11)
            writer = page.locator('[data-wf-agent="Writer"]')
            writer.locator("[data-wf-open-agent]").click()
            expect(page.locator("#agentIdentity h2")).to_have_text("Writer")
            expect(page.locator("#agentIdentity")).to_contain_text("Capabilities")
            expect(page.locator("#agentIdentity")).to_contain_text("Model routing")
            page.screenshot(path=str(screenshots / "agent-workspace.png"), full_page=True)
            page.locator("[data-agent-memory]").first.click()
            expect(page.locator("#knowledgeWorkspace")).to_be_visible()
            expect(page.locator("#kmMemoryAgent")).to_have_value("Writer")

            page.locator('.nav-item[data-view="Dashboard"]').click()
            expect(page.locator("#ccObjective")).to_be_visible()
            page.locator("#ccAttachments").set_input_files({
                "name": "brief.pdf", "mimeType": "application/pdf",
                "buffer": pdf("Customer-approved synthetic brief."),
            })
            expect(page.locator("#ccAttachmentList")).to_contain_text("brief.pdf")
            expect(page.locator("#ccAttachmentList input[type=checkbox]")).to_be_checked()
            page.locator("#ccObjective").fill(
                "Write a concise report for the board based on the attached evidence."
            )
            page.locator("#ccSubmit").click()
            detail = page.locator("#wfAutonomousDetail")
            expect(detail).to_contain_text("Plan review · draft")
            expect(detail).to_contain_text("brief.pdf")

            page.locator('.nav-item[data-view="Approvals"]').click()
            expect(page.locator("#approvalWorkspace")).to_contain_text("Plan review")
            page.screenshot(path=str(screenshots / "approval-center.png"), full_page=True)
            page.locator("[data-approval-plan]").click()
            detail = page.locator("#wfAutonomousDetail")
            expect(detail).to_contain_text("Plan review · draft")
            detail.locator('[data-wf-workflow-action="approve"]').click()
            expect(detail).to_contain_text("Plan review · approved")
            detail.locator('[data-wf-workflow-action="start"]').click()
            expect(detail).to_contain_text("Plan review · completed", timeout=20000)
            assert attachment_context_seen, "Attached PDF text must reach a consent-permitted local model context."

            page.locator("#notificationsOpen").click()
            expect(page.locator("#notificationList")).to_contain_text("Workflow completed")
            page.screenshot(path=str(screenshots / "notifications.png"), full_page=True)
            page.keyboard.press("Escape")

            page.locator('.nav-item[data-view="Deliverables"]').click()
            expect(page.locator("#deliverablesWorkspace")).to_contain_text("Reviewer accepted", timeout=10000)
            page.screenshot(path=str(screenshots / "deliverables.png"), full_page=True)
            page.locator("[data-deliverable-preview]").first.click()
            expect(page.locator("#deliverablePreviewDialog")).to_be_visible()
            expect(page.locator("#deliverablePreview")).to_contain_text("Reviewed synthetic deliverable")
            expect(page.locator("#deliverablePreview")).not_to_contain_text("NEXT AGENT CONTEXT")
            with page.expect_download() as saved:
                page.locator("#deliverableSave").click()
            assert "Reviewed synthetic deliverable" in Path(saved.value.path()).read_text()
            page.keyboard.press("Escape")
            expect(page.locator("#deliverablePreviewDialog")).to_be_hidden()

            page.locator('.nav-item[data-view="Customer Workspace"]').click()
            project_form = page.locator("#customerGoalForm")
            project_form.locator("[name=projectName]").fill("Task 7 synthetic project")
            project_form.locator("[name=goal]").fill(
                "Prepare a simple project plan for this synthetic browser test."
            )
            project_form.locator("#generateCustomerPlan").click()
            expect(page.locator("#customerPlanMessage")).to_contain_text(
                "created successfully", timeout=10000
            )
            page.locator('.nav-item[data-view="Projects"]').click()
            expect(page.locator("#projectsWorkspace")).to_contain_text("Task 7 synthetic project")
            page.locator('[data-project-tab="kanban"]').click()
            expect(page.locator(".wf-kanban")).to_be_visible()
            page.screenshot(path=str(screenshots / "projects-kanban.png"), full_page=True)
            page.locator('[data-project-tab="workflows"]').click()
            expect(page.locator("#projectsWorkspace")).to_contain_text(
                "Write a concise report for the board"
            )

            page.set_viewport_size({"width": 390, "height": 844})
            page.locator('.nav-item[data-view="Dashboard"]').click()
            expect(page.locator("#commandGoalForm")).to_be_visible()
            page.screenshot(path=str(screenshots / "command-center-mobile.png"), full_page=True)
            browser.close()
    finally:
        main._workflow_worker.invoke = prior_invoke
        main.generate_plan = prior_plan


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
        browser = _launch_chromium(playwright)
        page = browser.new_page()
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda error: errors.append(error.name))
        page.goto(browser_origin)
        page.locator("#loginEmail").fill("knowledge@test.invalid")
        page.locator("#loginPassword").fill(password)
        page.locator("#loginButton").click()
        expect(page.locator("#employeeCount")).to_have_text("11")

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
        browser = _launch_chromium(playwright)
        page = browser.new_page()
        page.set_default_timeout(6000)

        def settings(account):
            page.locator("#loginEmail").fill(account + "@test.invalid")
            page.locator("#loginPassword").fill(password)
            page.locator("#loginButton").click()
            page.locator('.nav-item[data-view="Account"]').click()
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


def test_authenticated_model_dashboard_saves_policy_and_encrypted_credentials(
    browser_origin, monkeypatch,
):
    monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
    monkeypatch.setenv("NEX_AI_FALLBACKS", "")
    monkeypatch.setenv("NEX_AI_CUSTOMER_PROVIDERS_ENABLED", "true")
    monkeypatch.setenv(
        "NEX_AI_CREDENTIAL_ENCRYPTION_KEY",
        base64.b64encode(b"synthetic-model-key-material-32!").decode(),
    )
    monkeypatch.setenv("NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION", "1")
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        Customers(conn).create("models-browser", "models@test.invalid", digest)
        conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id='models-browser'")

    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_page()
        page.set_default_timeout(8000)
        errors = []
        page.on("pageerror", lambda error: errors.append(error.name))
        page.goto(browser_origin)
        page.locator("#loginEmail").fill("models@test.invalid")
        page.locator("#loginPassword").fill(password)
        page.locator("#loginButton").click()
        expect(page.locator("#employeeCount")).to_have_text("11")

        page.locator('.nav-item[data-view="AI Models"]').click()
        expect(page.get_by_role("heading", name="AI Models")).to_be_visible()
        expect(page.locator("#modelProviderList")).to_contain_text("Ollama")
        expect(page.locator("#modelProviderList")).to_contain_text("Unknown")
        policy = page.locator("#modelPolicyForm")
        policy.locator("[name=execution_mode]").select_option("local_only")
        policy.locator("[name=response_cache_enabled]").check()
        policy.locator("button").click()
        expect(page.locator("#modelPolicyMessage")).to_have_text("Routing policy saved.")

        credential = page.locator("#modelCredentialForm")
        credential.locator("[name=provider]").select_option("openai")
        synthetic_key = "synthetic-browser-provider-key-012345"
        credential.locator("[name=api_key]").fill(synthetic_key)
        credential.locator("button").click()
        expect(page.locator("#modelCredentialMessage")).to_contain_text(
            "Encrypted credential saved"
        )
        expect(credential.locator("[name=api_key]")).to_have_value("")
        assert synthetic_key not in page.locator("body").inner_text()
        assert not page.evaluate("localStorage.length || sessionStorage.length || document.cookie")
        assert not errors
        with main.database().read() as conn:
            assert conn.execute("""
                SELECT execution_mode,response_cache_enabled FROM ai_model_preferences
                WHERE owner_id='models-browser'
            """).fetchone()[:] == ("local_only", 1)
            saved = conn.execute("""
                SELECT ciphertext FROM ai_provider_credentials
                WHERE owner_id='models-browser' AND provider='openai'
            """).fetchone()[0]
            assert synthetic_key.encode() not in saved
        browser.close()


def test_public_pricing_and_authenticated_billing_onboarding(browser_origin, monkeypatch):
    monkeypatch.delenv("NEX_BILLING_PROVIDER", raising=False)
    monkeypatch.delenv("NEX_BILLING_ALLOW_MOCK", raising=False)
    monkeypatch.delenv("NEX_BILLING_WEBHOOK_SECRET", raising=False)
    email = "billing-browser@test.invalid"
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        Customers(conn).create("billing-browser", email, digest)
        conn.execute("""
            UPDATE customers SET email_verified_at=unixepoch() WHERE id='billing-browser'
        """)

    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_page()
        page.set_default_timeout(6000)
        errors = []
        page.on("pageerror", lambda error: errors.append(error.name))

        page.goto(browser_origin + "/pricing.html")
        expect(page.locator(".pricing-intro h1")).to_contain_text("Clear plans")
        expect(page.locator(".billing-plan h2")).to_have_text("Free")
        page.goto(browser_origin)
        page.locator("#loginEmail").fill(email)
        page.locator("#loginPassword").fill(password)
        page.locator("#loginButton").click()
        expect(page.locator("#employeeCount")).to_have_text("11")
        page.get_by_role("button", name="Billing & Team").click()
        expect(page.get_by_role("heading", name="Billing & Team")).to_be_visible()
        page.locator("#billingOnboarding input[name=name]").fill("Browser Billing Team")
        page.get_by_role("button", name="Create organization").click()
        expect(page.get_by_text("Available credits")).to_be_visible()
        expect(page.locator(".billing-plan h3")).to_have_text("Free")
        expect(page.locator("#billingMembers")).to_contain_text(email)
        expect(page.locator("#billingMessage")).to_have_text("")
        assert not page.evaluate("Boolean(localStorage.length || sessionStorage.length || document.cookie)")
        assert not errors
        browser.close()
