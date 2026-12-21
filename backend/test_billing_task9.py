"""Synthetic-only billing, webhook, ledger and organization regressions."""

import hashlib
import hmac
import html
import json
import logging
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from urllib.parse import urlsplit

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import billing
import main
from billing import consume_credits, consume_entitlement, record_usage
from database.repositories import Customers
from workforce.store import Workforce


@pytest.fixture
def billing_workspace(identity_env, monkeypatch):
    # Remove any inherited provider settings. Tests only enable the synthetic
    # mock below, and never load payment credentials or contact a processor.
    for name in (
        "NEX_BILLING_PROVIDER", "NEX_BILLING_ALLOW_MOCK",
        "NEX_BILLING_WEBHOOK_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    with TestClient(main.app) as client:
        with main.database().transaction() as conn:
            for owner, email in (
                ("billing-owner", "owner@test.invalid"),
                ("billing-member", "member@test.invalid"),
                ("billing-other", "other@test.invalid"),
                ("billing-operator", "operator@test.invalid"),
            ):
                Customers(conn).create(owner, email, "synthetic-password-hash")
            conn.execute("""
                UPDATE customers SET role='platform_admin',email_verified_at=unixepoch()
                WHERE id='billing-operator'
            """)
            # Give this synthetic test organization room for its invitee.
            conn.execute("UPDATE billing_plans SET seat_limit=3 WHERE id='plan_free'")
        headers = {
            owner: {
                "Authorization": "Bearer " + main.create_access_token(owner),
            }
            for owner in (
                "billing-owner", "billing-member", "billing-other", "billing-operator",
            )
        }

        def raw(path, *, owner="billing-owner", method="GET", body=None, headers_extra=None):
            request_headers = dict(headers[owner])
            if headers_extra:
                request_headers.update(headers_extra)
            options = {"headers": request_headers}
            if body is not None:
                options["json"] = body
            return client.request(method=method, url=path, **options)

        def call(path, body=None, *, owner="billing-owner", method="POST", status=200):
            response = raw(path, owner=owner, method=method, body=body)
            assert response.status_code == status, (path, response.status_code)
            return response.json() if response.content else None

        call.raw = raw
        call.client = client
        call.headers = headers
        yield call


def _signed_event(workspace, event_id, event_type, data, *, secret):
    payload = {"id": event_id, "type": event_type, "data": data}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return workspace.client.post(
        "/billing/webhooks/mock",
        content=raw,
        headers={"Content-Type": "application/json", "X-NEX-Signature": signature},
    )


def _signed_stripe_event(workspace, event_id, event_type, data, *, secret):
    raw = json.dumps({
        "id": event_id, "type": event_type, "data": data,
    }, separators=(",", ":")).encode()
    timestamp = int(time.time())
    signature = hmac.new(
        secret.encode(), str(timestamp).encode() + b"." + raw, hashlib.sha256,
    ).hexdigest()
    return workspace.client.post(
        "/billing/webhooks/stripe",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Stripe-Signature": f"t={timestamp},v1={signature}",
        },
    )


def _signed_razorpay_event(workspace, event_id, event_type, data, *, secret):
    raw = json.dumps({
        "event": event_type, "payload": data,
    }, separators=(",", ":")).encode()
    signature = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return workspace.client.post(
        "/billing/webhooks/razorpay",
        content=raw,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": signature,
            "X-Razorpay-Event-Id": event_id,
        },
    )


def _mail_invitation_token(message):
    body = message.get_body(preferencelist=("html",)).get_content()
    match = re.search(r"<code\b[^>]*>([^<]+)</code>", body, re.IGNORECASE)
    assert match
    return html.unescape(match.group(1))


def test_public_plan_catalog_is_safe_and_payment_is_disabled_by_default(billing_workspace):
    workspace = billing_workspace
    response = workspace.raw("/billing/plans")
    assert response.status_code == 200
    assert [plan["slug"] for plan in response.json()["plans"]] == ["free"]
    assert workspace.raw(
        "/billing/overview", owner="billing-owner",
    ).status_code == 200
    with main.database().transaction() as conn:
        conn.execute("""
            INSERT INTO billing_plans(
                id,slug,name,amount_minor,currency,billing_interval,credits_per_period
            ) VALUES('synthetic-paid','synthetic-paid','Synthetic paid plan',2500,'USD','month',500)
        """)
    result = workspace(
        "/billing/checkout", {"plan_id": "synthetic-paid"}, status=503,
    )
    assert result["detail"] == "Payment processing is disabled"
    assert workspace.raw(
        "/billing/webhooks/mock", method="POST", body={},
    ).status_code == 503


def test_billing_text_validation_and_paid_plan_seat_guard(billing_workspace):
    workspace = billing_workspace
    assert workspace(
        "/billing/onboarding", {"name": "   "}, status=422,
    )["detail"][0]["type"] == "value_error"
    assert workspace(
        "/billing/admin/plans", {
            "slug": "blank-name", "name": "   ", "amount_minor": 1,
            "description": "",
        }, owner="billing-operator", status=422,
    )["detail"][0]["type"] == "value_error"
    workspace("/billing/onboarding", {"name": "Seat Guard Team"}, status=201)
    paid_plan = workspace(
        "/billing/admin/plans", {
            "slug": "one-seat-paid", "name": "One Seat Paid",
            "amount_minor": 100, "seat_limit": 1,
        }, owner="billing-operator", status=201,
    )["plan"]
    with main.database().transaction() as conn:
        Customers(conn).create("seat-member", "seat-member@test.invalid", "synthetic")
        organization = conn.execute("""
            SELECT id FROM organizations WHERE owner_id='billing-owner'
        """).fetchone()[0]
        conn.execute("""
            INSERT INTO organization_members(owner_id,organization_id,member_id,role)
            VALUES('billing-owner',?,'seat-member','member')
        """, (organization,))
    assert workspace(
        "/billing/checkout", {"plan_id": paid_plan["id"]}, status=409,
    )["detail"] == "The selected plan does not cover current organization seats"
    with main.database().read() as conn:
        assert conn.execute("""
            SELECT count(*) FROM billing_checkout_sessions WHERE owner_id='billing-owner'
        """).fetchone()[0] == 0


def test_organization_invites_are_email_bound_and_owner_scoped(billing_workspace, monkeypatch):
    # Exercise unconfigured mail without attempting to resolve a relay.
    monkeypatch.delenv("NEX_SMTP_HOST")
    workspace = billing_workspace
    created = workspace(
        "/billing/onboarding", {"name": "Synthetic Research Team"}, status=201,
    )
    assert created["created"] is True
    assert created["organization"]["role"] == "owner"
    assert workspace(
        "/billing/onboarding", {"name": "Ignored duplicate"}, status=201,
    )["created"] is False

    invite = workspace("/billing/organization/invites", {
        "email": "member@test.invalid", "role": "member",
    }, status=201)
    assert invite["delivery_status"] == "failed"
    with main.database().read() as conn:
        stored = conn.execute("""
            SELECT token_hash FROM organization_invites WHERE id=?
        """, (invite["id"],)).fetchone()
        assert stored["token_hash"] == hashlib.sha256(
            invite["invite_token"].encode(),
        ).hexdigest()
        assert invite["invite_token"] not in stored["token_hash"]

    assert workspace(
        "/billing/invites/accept", {"token": invite["invite_token"]},
        owner="billing-other", status=404,
    )["detail"] == "Invitation not found or expired"
    accepted = workspace(
        "/billing/invites/accept", {"token": invite["invite_token"]},
        owner="billing-member",
    )
    assert accepted["organization"]["owner_id"] == "billing-owner"
    assert workspace.raw(
        "/billing/overview", owner="billing-member",
    ).json()["credits"]["available"] == 0
    assert workspace(
        "/billing/organization/invites",
        {"email": "other@test.invalid", "role": "member"},
        owner="billing-member", status=403,
    )["detail"] == "Organization billing permission required"

    members = workspace.raw(
        "/billing/organization/members", owner="billing-member",
    ).json()["members"]
    assert {member["member_id"] for member in members} == {
        "billing-owner", "billing-member",
    }
    assert workspace(
        f"/billing/organization/members/billing-member",
        owner="billing-owner", method="DELETE",
    ) == {"status": "removed"}
    assert workspace.raw(
        "/billing/overview", owner="billing-member",
    ).json()["organization"] is None


def test_invitation_delivery_targets_only_invited_address_and_redacts_token(
    billing_workspace, inbox, caplog,
):
    workspace = billing_workspace
    caplog.set_level(logging.INFO, logger="nex.security")
    workspace("/billing/onboarding", {"name": "SMTP <Invitation> & Team"}, status=201)
    response = workspace.raw("/billing/organization/invites", method="POST", body={
        "email": " Member@TEST.invalid ", "role": "billing_admin",
    })
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["delivery_status"] == "sent"
    assert "invite_token" not in result

    message, recipients = inbox.deliveries.get(timeout=5)
    assert recipients == ("member@test.invalid",)
    assert message["To"] == "member@test.invalid"
    assert "NEX AI" in message["Subject"]
    plain = message.get_body(preferencelist=("plain",)).get_content()
    html_body = message.get_body(preferencelist=("html",)).get_content()
    token = _mail_invitation_token(message)
    assert token in plain.splitlines()
    assert "SMTP &lt;Invitation&gt; &amp; Team" in html_body
    assert "Billing Admin" in plain
    assert "Billing & Team" in plain
    assert "member@test.invalid" in plain
    assert "seven days" in plain
    urls = re.findall(r"https?://[^\s<>]+", plain)
    urls.extend(re.findall(r'href="([^"]+)"', html_body, re.IGNORECASE))
    assert len(urls) == 2 and all(urlsplit(url).hostname == "testserver" for url in urls)
    assert all(not urlsplit(url).query and not urlsplit(url).fragment for url in urls)
    assert all(token not in url for url in urls)
    assert token not in str(message.items())
    assert workspace.client.post("/billing/invites/accept", json={"token": token}).status_code == 401
    assert token not in caplog.text

    listed = workspace.raw("/billing/organization/invites").json()["invites"]
    assert len(listed) == 1 and listed[0]["id"] == result["id"]
    assert not {"token_hash", "invite_token"}.intersection(listed[0])
    with main.database().read() as conn:
        stored = conn.execute(
            "SELECT token_hash FROM organization_invites WHERE id=?", (result["id"],),
        ).fetchone()
        assert stored["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
        assert token not in "\n".join(conn.iterdump())


def test_invitation_smtp_failure_returns_manual_fallback_without_false_success(
    billing_workspace, inbox, caplog,
):
    workspace = billing_workspace
    workspace("/billing/onboarding", {"name": "SMTP Failure Team"}, status=201)
    inbox.smtp_handler.reject_delivery = True
    response = workspace.raw("/billing/organization/invites", method="POST", body={
        "email": "member@test.invalid", "role": "member",
    })
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["delivery_status"] == "failed"
    assert result["invite_token"]
    assert inbox.deliveries.empty()
    assert result["invite_token"] not in caplog.text
    with main.database().read() as conn:
        assert conn.execute("""
            SELECT 1 FROM security_events
            WHERE owner_id='billing-owner' AND event='organization_invite.delivery_failed'
        """).fetchone()

    resent = workspace(f"/billing/organization/invites/{result['id']}/resend")
    assert resent["delivery_status"] == "failed"
    assert resent["invite_token"] != result["invite_token"]
    workspace(
        "/billing/invites/accept", {"token": result["invite_token"]},
        owner="billing-member", status=404,
    )
    accepted = workspace(
        "/billing/invites/accept", {"token": resent["invite_token"]},
        owner="billing-member",
    )
    assert accepted["status"] == "accepted"


def test_expired_invite_resend_rotates_token_and_acceptance_is_one_time(
    billing_workspace, inbox,
):
    workspace = billing_workspace
    workspace("/billing/onboarding", {"name": "Invite Renewal Team"}, status=201)
    created = workspace("/billing/organization/invites", {
        "email": "member@test.invalid", "role": "member",
    }, status=201)
    first_message, first_recipients = inbox.deliveries.get(timeout=5)
    assert first_recipients == ("member@test.invalid",)
    old_token = _mail_invitation_token(first_message)
    with main.database().transaction() as conn:
        conn.execute(
            "UPDATE organization_invites SET expires_at=unixepoch()-1 WHERE id=?",
            (created["id"],),
        )
    assert workspace(
        "/billing/invites/accept", {"token": old_token},
        owner="billing-member", status=404,
    )["detail"] == "Invitation not found or expired"

    resent = workspace(
        f"/billing/organization/invites/{created['id']}/resend",
        owner="billing-owner", status=200,
    )
    assert resent["delivery_status"] == "sent"
    assert "invite_token" not in resent
    second_message, second_recipients = inbox.deliveries.get(timeout=5)
    assert second_recipients == ("member@test.invalid",)
    new_token = _mail_invitation_token(second_message)
    assert new_token != old_token
    with main.database().read() as conn:
        renewed = conn.execute("""
            SELECT token_hash,expires_at FROM organization_invites WHERE id=?
        """, (created["id"],)).fetchone()
        assert renewed["token_hash"] == hashlib.sha256(new_token.encode()).hexdigest()
        assert renewed["expires_at"] > conn.execute("SELECT unixepoch()").fetchone()[0]

    assert workspace(
        "/billing/invites/accept", {"token": old_token},
        owner="billing-member", status=404,
    )["detail"] == "Invitation not found or expired"
    accepted = workspace(
        "/billing/invites/accept", {"token": new_token},
        owner="billing-member",
    )
    assert accepted["status"] == "accepted"
    assert workspace(
        "/billing/invites/accept", {"token": new_token},
        owner="billing-member", status=409,
    )["detail"] == "This account already belongs to an organization"
    workspace("/billing/organization/members/billing-member", method="DELETE")
    workspace("/billing/invites/accept", {"token": new_token}, owner="billing-member", status=404)
    workspace(f"/billing/organization/invites/{created['id']}/resend", status=404)
    assert inbox.deliveries.empty()


def test_invite_list_and_resend_enforce_manager_tenant_scope_and_rate_limits(
    billing_workspace, inbox,
):
    workspace = billing_workspace
    workspace("/billing/onboarding", {"name": "Owner Invitation Team"}, status=201)
    owner_invite = workspace("/billing/organization/invites", {
        "email": "owner-target@test.invalid", "role": "member",
    }, status=201)
    workspace(
        "/billing/onboarding", {"name": "Other Invitation Team"},
        owner="billing-other", status=201,
    )
    other_invite = workspace(
        "/billing/organization/invites", {
            "email": "other-target@test.invalid", "role": "member",
        }, owner="billing-other", status=201,
    )

    with main.database().transaction() as conn:
        organization = conn.execute(
            "SELECT id FROM organizations WHERE owner_id='billing-owner'",
        ).fetchone()["id"]
        conn.execute("""
            INSERT INTO organization_members(owner_id,organization_id,member_id,role)
            VALUES('billing-owner',?,'billing-member','member')
        """, (organization,))

    listed = workspace.raw(
        "/billing/organization/invites", owner="billing-owner",
    ).json()["invites"]
    assert [item["id"] for item in listed] == [owner_invite["id"]]
    other_listed = workspace.raw(
        "/billing/organization/invites", owner="billing-other",
    ).json()["invites"]
    assert [item["id"] for item in other_listed] == [other_invite["id"]]
    resend = f"/billing/organization/invites/{owner_invite['id']}/resend"
    assert workspace.client.post(resend).status_code == 401
    assert workspace.client.post(resend, headers={"X-API-Key": "service-only"}).status_code == 401
    workspace(resend, {"email": "other@test.invalid", "role": "billing_admin"}, status=422)
    assert workspace.raw(
        "/billing/organization/invites", owner="billing-member",
    ).status_code == 403
    assert workspace.raw(
        f"/billing/organization/invites/{owner_invite['id']}/resend",
        owner="billing-member", method="POST",
    ).status_code == 403
    assert workspace.raw(
        f"/billing/organization/invites/{owner_invite['id']}/resend",
        owner="billing-other", method="POST",
    ).status_code == 404
    assert workspace.raw(
        f"/billing/organization/invites/{other_invite['id']}/resend",
        owner="billing-owner", method="POST",
    ).status_code == 404

    for _ in range(3):
        assert workspace.raw(
            f"/billing/organization/invites/{owner_invite['id']}/resend",
            owner="billing-owner", method="POST",
        ).status_code == 200
    limited = workspace.raw(
        f"/billing/organization/invites/{owner_invite['id']}/resend",
        owner="billing-owner", method="POST",
    )
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) > 0
    assert limited.json()["detail"] == "Too many attempts. Try again later."
    assert [inbox.deliveries.get(timeout=5)[1] for _ in range(5)] == [
        ("owner-target@test.invalid",), ("other-target@test.invalid",),
        *[("owner-target@test.invalid",)] * 3,
    ]
    assert inbox.deliveries.empty()


def test_expired_admin_grant_cannot_be_revived_over_a_new_member_invite(billing_workspace, inbox):
    workspace = billing_workspace
    path = "/billing/organization/invites"
    workspace("/billing/onboarding", {"name": "Team\nVisit https://other.invalid"}, status=201)
    email = "member@test.invalid"
    old = workspace(path, {"email": email, "role": "billing_admin"}, status=201)
    message, _ = inbox.deliveries.get(timeout=5)
    assert all("other.invalid" not in part.get_content() for part in message.iter_parts())
    with main.database().transaction() as conn:
        conn.execute("UPDATE organization_invites SET expires_at=unixepoch()-1 WHERE id=?", (old["id"],))
    current = workspace(path, {"email": email, "role": "member"}, status=201)
    token = _mail_invitation_token(inbox.deliveries.get(timeout=5)[0])
    assert [row["id"] for row in workspace.raw(path).json()["invites"]] == [current["id"]]
    workspace(f"{path}/{old['id']}/resend", status=404)
    result = workspace("/billing/invites/accept", {"token": token}, owner="billing-member")
    assert result["organization"]["role"] == "member"
    workspace("/billing/organization/members/billing-member", method="DELETE")
    assert not workspace.raw(path).json()["invites"]
    workspace(f"{path}/{old['id']}/resend", status=404)
    assert inbox.deliveries.empty()


@pytest.mark.parametrize("change", ["inactive", "joined", "no-seat"])
def test_resend_rechecks_eligibility_without_rotating_or_sending(billing_workspace, inbox, change):
    workspace = billing_workspace
    path = "/billing/organization/invites"
    workspace("/billing/onboarding", {"name": "Eligibility"}, status=201)
    invite = workspace(path, {"email": "member@test.invalid"}, status=201)
    token = _mail_invitation_token(inbox.deliveries.get(timeout=5)[0])
    if change == "joined":
        workspace("/billing/onboarding", {"name": "Other"}, owner="billing-member", status=201)
    else:
        with main.database().transaction() as conn:
            if change == "inactive":
                Customers(conn).deactivate("billing-member")
            else:
                conn.execute("UPDATE billing_plans SET seat_limit=1 WHERE id='plan_free'")
    workspace(f"{path}/{invite['id']}/resend", status=409)
    assert inbox.deliveries.empty()
    with main.database().read() as conn:
        row = conn.execute("SELECT token_hash FROM organization_invites WHERE id=?", (invite["id"],)).fetchone()
        assert row[0] == hashlib.sha256(token.encode()).hexdigest()


def test_in_flight_delivery_blocks_rotation_and_rechecks_fallback_access(
    billing_workspace, inbox, monkeypatch,
):
    workspace = billing_workspace
    path = "/billing/organization/invites"
    org = workspace("/billing/onboarding", {"name": "Single flight"}, status=201)["organization"]
    with main.database().transaction() as conn:
        conn.execute("""
            INSERT INTO organization_members(owner_id,organization_id,member_id,role)
            VALUES('billing-owner',?,'billing-member','billing_admin')
        """, (org["id"],))
    started, release = Event(), Event()
    send = billing.send_organization_invitation

    def delayed_smtp(*args):
        started.set()
        assert release.wait(10)
        return send(*args)

    monkeypatch.setattr(billing, "send_organization_invitation", delayed_smtp)
    inbox.smtp_handler.reject_delivery = True
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            workspace.raw, path, owner="billing-member", method="POST",
            body={"email": "other@test.invalid"},
        )
        try:
            assert started.wait(5)
            invite = workspace.raw(path).json()["invites"][0]
            resend = f"{path}/{invite['id']}/resend"
            workspace(resend, status=409)
            workspace("/billing/organization/members/billing-member", method="DELETE")
        finally:
            release.set()
        denied = pending.result(timeout=5)
    assert denied.status_code in (403, 404)
    assert "invite_token" not in denied.json()
    assert inbox.deliveries.empty()
    inbox.smtp_handler.reject_delivery = False
    assert workspace(resend)["delivery_status"] == "sent"
    assert inbox.deliveries.get(timeout=5)[1] == ("other@test.invalid",)


def test_concurrent_acceptance_cannot_overbook_last_seat(billing_workspace, inbox):
    workspace = billing_workspace
    workspace("/billing/onboarding", {"name": "Last seat"}, status=201)
    with main.database().transaction() as conn:
        conn.execute("UPDATE billing_plans SET seat_limit=2 WHERE id='plan_free'")
    tokens = {}
    for name in ("member", "other"):
        workspace("/billing/organization/invites", {"email": f"{name}@test.invalid"}, status=201)
        tokens["billing-" + name] = _mail_invitation_token(inbox.deliveries.get(timeout=5)[0])
    barrier = Barrier(2, timeout=5)

    def accept(owner):
        barrier.wait()
        return workspace.raw(
            "/billing/invites/accept", owner=owner, method="POST", body={"token": tokens[owner]},
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(accept, tokens)) == [200, 409]
    assert len(workspace.raw("/billing/organization/members").json()["members"]) == 2
    assert len(workspace.raw("/billing/organization/invites").json()["invites"]) == 1
    workspace("/billing/organization/invites", {"email": "extra@test.invalid"}, status=409)
    assert inbox.deliveries.empty()


def test_invite_list_can_reach_older_pending_recipients(billing_workspace):
    workspace = billing_workspace
    path = "/billing/organization/invites"
    org = workspace("/billing/onboarding", {"name": "Paged team"}, status=201)["organization"]
    with main.database().transaction() as conn:
        conn.executemany("""
            INSERT INTO organization_invites(id,owner_id,organization_id,email,role,token_hash,expires_at)
            VALUES(?,'billing-owner',?,?,'member',?,unixepoch()+3600)
        """, [(f"{i:032x}", org["id"], f"invite{i}@test.invalid", f"{i:064x}") for i in range(101)])
    first = workspace.raw(path).json()
    last = workspace.raw(path + "?offset=100").json()
    assert len(first["invites"]) == 100 and first["has_more"]
    assert len(last["invites"]) == 1 and not last["has_more"]
    assert last["invites"][0] not in first["invites"]


def test_signed_mock_checkout_ledger_replay_refund_and_reconciliation(
    billing_workspace, monkeypatch,
):
    workspace = billing_workspace
    secret = "synthetic-billing-webhook-secret-32-bytes"
    monkeypatch.setenv("NEX_ENV", "development")
    monkeypatch.setenv("NEX_BILLING_PROVIDER", "mock")
    monkeypatch.setenv("NEX_BILLING_ALLOW_MOCK", "true")
    monkeypatch.setenv("NEX_BILLING_WEBHOOK_SECRET", secret)

    plan_response = workspace("/billing/admin/plans", {
        "slug": "synthetic-pro",
        "name": "Synthetic Pro",
        "description": "Synthetic test plan",
        "amount_minor": 2500,
        "currency": "USD",
        "billing_interval": "month",
        "credits_per_period": 1000,
        "seat_limit": 4,
        "is_public": True,
        "entitlements": {"workflows.month": 50},
    }, owner="billing-operator", status=201)
    plan_id = plan_response["plan"]["id"]
    assert plan_response["plan"]["amount_minor"] == 2500
    assert plan_response["plan"]["entitlements"] == {"workflows.month": 50}

    checkout = workspace("/billing/checkout", {"plan_id": plan_id})
    assert checkout["status"] == "requires_payment"
    assert checkout["checkout_url"] is None
    assert checkout["provider"] == "mock"
    event_data = {
        "checkout_id": checkout["checkout_id"],
        "payment_id": "synthetic-payment-1",
        "amount_minor": 2500,
        "currency": "USD",
    }

    invalid_signature = workspace.client.post(
        "/billing/webhooks/mock",
        json={"id": "bad-signature", "type": "checkout.completed", "data": event_data},
        headers={"X-NEX-Signature": "sha256=" + "0" * 64},
    )
    assert invalid_signature.status_code == 401
    assert workspace.raw("/billing/invoices").json()["invoices"] == []

    completed = _signed_event(
        workspace, "synthetic-checkout-event", "checkout.completed",
        event_data, secret=secret,
    )
    assert completed.status_code == 200, completed.text
    invoice_id = completed.json()["invoice_id"]
    assert completed.json()["status"] == "processed"
    assert workspace.raw("/billing/credits/ledger").json()["balance"] == 1000
    other_checkout = workspace(
        "/billing/checkout", {"plan_id": plan_id}, owner="billing-other",
    )
    reused_payment = _signed_event(
        workspace, "synthetic-reused-payment-event", "checkout.completed", {
            "checkout_id": other_checkout["checkout_id"],
            "payment_id": "synthetic-payment-1",
            "amount_minor": 2500,
            "currency": "USD",
        }, secret=secret,
    )
    assert reused_payment.status_code == 409
    assert workspace.raw(
        "/billing/invoices", owner="billing-other",
    ).json()["invoices"] == []
    with main.database().transaction() as conn:
        first_charge = consume_credits(
            conn, "billing-owner", 50, idempotency_key="synthetic-workflow-charge",
            reference_id="synthetic-workflow",
        )
        repeated_charge = consume_credits(
            conn, "billing-owner", 50, idempotency_key="synthetic-workflow-charge",
            reference_id="synthetic-workflow",
        )
        assert first_charge[0] == repeated_charge[0]
        assert first_charge[1] is True and repeated_charge[1] is False
        with pytest.raises(HTTPException) as insufficient:
            consume_credits(
                conn, "billing-owner", 10_000, idempotency_key="synthetic-overdraw",
            )
        assert insufficient.value.status_code == 409
    assert workspace.raw("/billing/credits/ledger").json()["balance"] == 950

    duplicate = _signed_event(
        workspace, "synthetic-checkout-event", "checkout.completed",
        event_data, secret=secret,
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True
    conflicting = _signed_event(
        workspace, "synthetic-checkout-event", "checkout.completed",
        {**event_data, "amount_minor": 2499}, secret=secret,
    )
    assert conflicting.status_code == 409
    assert workspace.raw("/billing/credits/ledger").json()["balance"] == 950

    # A provider renewal event grants a separate period allowance once.
    with main.database().read() as conn:
        provider_subscription = conn.execute("""
            SELECT external_subscription_id FROM billing_subscriptions
            WHERE owner_id='billing-owner' AND payment_provider='mock'
        """).fetchone()[0]
    renewal = _signed_event(
        workspace, "synthetic-renewal-event", "invoice.paid", {
            "subscription_id": provider_subscription,
            "payment_id": "synthetic-payment-2",
            "amount_minor": 2500,
            "currency": "USD",
        }, secret=secret,
    )
    assert renewal.status_code == 200, renewal.text
    assert workspace.raw("/billing/credits/ledger").json()["balance"] == 1950

    requested = workspace(
        f"/billing/invoices/{invoice_id}/refund-requests",
        {"reason": "Synthetic refund request"}, status=201,
    )
    assert requested["status"] == "requested"
    unauthorized_approval = workspace.raw(
        f"/billing/admin/refunds/{requested['id']}/decision",
        owner="billing-owner", method="POST", body={"decision": "approve"},
    )
    assert unauthorized_approval.status_code == 403
    unapproved_refund = _signed_event(
        workspace, "synthetic-unapproved-refund", "refund.processed", {
            "payment_id": "synthetic-payment-1",
            "refund_id": "synthetic-refund-unapproved",
            "amount_minor": 2500,
        }, secret=secret,
    )
    assert unapproved_refund.status_code == 409
    approval = workspace(
        f"/billing/admin/refunds/{requested['id']}/decision",
        {"decision": "approve"}, owner="billing-operator",
    )
    assert approval == {
        "status": "approved", "provider_status": "not_submitted", "duplicate": False,
    }
    repeated_approval = workspace(
        f"/billing/admin/refunds/{requested['id']}/decision",
        {"decision": "approve"}, owner="billing-operator",
    )
    assert repeated_approval["duplicate"] is True
    mismatched_refund = _signed_event(
        workspace, "synthetic-refund-mismatch", "refund.processed", {
            "payment_id": "synthetic-payment-1",
            "refund_id": "synthetic-refund-mismatch-id",
            "amount_minor": 1000,
        }, secret=secret,
    )
    assert mismatched_refund.status_code == 409
    assert workspace.raw("/billing/credits/ledger").json()["balance"] == 1950
    refunded = _signed_event(
        workspace, "synthetic-refund-event", "refund.processed", {
            "payment_id": "synthetic-payment-1",
            "refund_id": "synthetic-refund-1",
            "amount_minor": 2500,
        }, secret=secret,
    )
    assert refunded.status_code == 200, refunded.text
    assert workspace.raw("/billing/credits/ledger").json()["balance"] == 950
    invoice = next(
        item for item in workspace.raw("/billing/invoices").json()["invoices"]
        if item["id"] == invoice_id
    )
    assert invoice["status"] == "refunded"
    assert invoice["credits_reversed"] == 1000
    reused_refund = _signed_event(
        workspace, "synthetic-reused-refund-event", "refund.processed", {
            "payment_id": "synthetic-payment-2",
            "refund_id": "synthetic-refund-1",
            "amount_minor": 2500,
        }, secret=secret,
    )
    assert reused_refund.status_code == 409
    assert workspace(
        "/billing/admin/reconcile", owner="billing-operator",
    )["report"]["status"] == "healthy"
    assert workspace.raw(
        "/billing/admin/reconcile", owner="billing-operator",
    ).json()["runs"][0]["report"]["automated_repairs"] is False

    hidden = workspace.raw("/billing/invoices", owner="billing-other")
    assert hidden.status_code == 200 and hidden.json()["invoices"] == []
    assert workspace(
        f"/billing/invoices/{invoice_id}/refund-requests",
        {"reason": "Cross-tenant attempt"}, owner="billing-other", status=404,
    )["detail"] == "Paid invoice not found"

    replay = _signed_event(
        workspace, "synthetic-refund-event", "refund.processed", {
            "payment_id": "synthetic-payment-1",
            "refund_id": "synthetic-refund-1",
            "amount_minor": 2500,
        }, secret=secret,
    )
    assert replay.status_code == 200 and replay.json()["duplicate"] is True
    assert workspace.raw("/billing/credits/ledger").json()["balance"] == 950


@pytest.mark.parametrize("provider", ["stripe", "razorpay"])
def test_synthetic_provider_checkout_webhook_is_idempotent_and_never_opens_socket(
    billing_workspace, monkeypatch, provider,
):
    import http.client

    workspace = billing_workspace
    secret = f"synthetic-{provider}-webhook-secret-never-live-32"
    monkeypatch.setenv("NEX_ENV", "development")
    monkeypatch.setenv("NEX_BILLING_PROVIDER", "mock")
    monkeypatch.setenv("NEX_BILLING_ALLOW_MOCK", "true")
    monkeypatch.setenv(
        f"NEX_BILLING_SYNTHETIC_{provider.upper()}_WEBHOOK_SECRET", secret,
    )

    def no_https(*_args, **_kwargs):
        pytest.fail("synthetic provider orchestration must not create an HTTPS connection")

    monkeypatch.setattr(http.client, "HTTPSConnection", no_https)
    plan = workspace("/billing/admin/plans", {
        "slug": f"synthetic-{provider}-once",
        "name": f"Synthetic {provider} one-time",
        "amount_minor": 2500,
        "currency": "USD",
        "billing_interval": "once",
        "credits_per_period": 1000,
        "seat_limit": 4,
        "is_public": True,
        "entitlements": {},
    }, owner="billing-operator", status=201)["plan"]
    request = {
        "plan_id": plan["id"],
        "provider": provider,
        "idempotency_key": f"checkout-idempotency-{provider}-e2e-0001",
    }
    checkout = workspace("/billing/checkout", request)
    repeated = workspace("/billing/checkout", request)
    assert checkout["provider"] == provider
    assert checkout["checkout_url"] is None
    assert repeated["checkout_id"] == checkout["checkout_id"]
    assert repeated["provider_session_id"] == checkout["provider_session_id"]
    with main.database().read() as conn:
        assert [row[0] for row in conn.execute("""
            SELECT status FROM billing_provider_operation_events
            WHERE owner_id='billing-owner' AND checkout_id=?
            ORDER BY sequence
        """, (checkout["checkout_id"],))] == ["prepared", "pending"]

    if provider == "stripe":
        wrong_session = _signed_stripe_event(
            workspace, "evt_synthetic_stripe_wrong_session",
            "checkout.session.completed", {
                "object": {
                    "id": "cs_test_wrong_session",
                    "client_reference_id": checkout["checkout_id"],
                    "metadata": {"checkout_id": checkout["checkout_id"]},
                    "mode": "payment",
                    "payment_status": "paid",
                    "payment_intent": "pi_synthetic_wrong_session",
                    "amount_total": 2500,
                    "currency": "usd",
                },
            }, secret=secret,
        )
        assert wrong_session.status_code == 409
        completed = _signed_stripe_event(
            workspace, "evt_synthetic_stripe_once", "checkout.session.completed", {
                "object": {
                    "id": checkout["provider_session_id"],
                    "client_reference_id": checkout["checkout_id"],
                    "metadata": {"checkout_id": checkout["checkout_id"]},
                    "mode": "payment",
                    "payment_status": "paid",
                    "payment_intent": "pi_synthetic_stripe_e2e",
                    "amount_total": 2500,
                    "currency": "usd",
                },
            }, secret=secret,
        )
    else:
        wrong_session = _signed_razorpay_event(
            workspace, "evt_synthetic_razorpay_wrong_session", "payment.captured", {
                "payment": {"entity": {
                    "id": "pay_synthetic_wrong_session",
                    "order_id": "order_wrong_session",
                    "amount": 2500,
                    "currency": "USD",
                    "notes": {"checkout_id": checkout["checkout_id"]},
                }},
            }, secret=secret,
        )
        assert wrong_session.status_code == 409
        completed = _signed_razorpay_event(
            workspace, "evt_synthetic_razorpay_once", "payment.captured", {
                "payment": {"entity": {
                    "id": "pay_synthetic_razorpay_e2e",
                    "order_id": checkout["provider_session_id"],
                    "amount": 2500,
                    "currency": "USD",
                    "notes": {"checkout_id": checkout["checkout_id"]},
                }},
            }, secret=secret,
        )
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "processed"
    assert workspace.raw("/billing/credits/ledger").json()["balance"] == 1000
    history = workspace.raw("/billing/checkouts").json()["checkouts"]
    assert history[0]["payment_status"] == "succeeded"
    with main.database().read() as conn:
        operation = conn.execute("""
            SELECT provider,status,network_attempts,provider_event_id
            FROM billing_provider_operation_events
            WHERE owner_id='billing-owner' AND checkout_id=?
            ORDER BY sequence DESC LIMIT 1
        """, (checkout["checkout_id"],)).fetchone()
        assert tuple(operation)[:3] == (provider, "succeeded", 0)
        if provider == "stripe":
            assert operation["provider_event_id"] == "evt_synthetic_stripe_once"
        else:
            assert operation["provider_event_id"].startswith("sha256:")

    replay = completed
    if provider == "stripe":
        replay = _signed_stripe_event(
            workspace, "evt_synthetic_stripe_once", "checkout.session.completed", {
                "object": {
                    "id": checkout["provider_session_id"],
                    "client_reference_id": checkout["checkout_id"],
                    "metadata": {"checkout_id": checkout["checkout_id"]},
                    "mode": "payment",
                    "payment_status": "paid",
                    "payment_intent": "pi_synthetic_stripe_e2e",
                    "amount_total": 2500,
                    "currency": "usd",
                },
            }, secret=secret,
        )
    else:
        replay = _signed_razorpay_event(
            workspace, "evt_synthetic_razorpay_once", "payment.captured", {
                "payment": {"entity": {
                    "id": "pay_synthetic_razorpay_e2e",
                    "order_id": checkout["provider_session_id"],
                    "amount": 2500,
                    "currency": "USD",
                    "notes": {"checkout_id": checkout["checkout_id"]},
                }},
            }, secret=secret,
        )
    assert replay.status_code == 200 and replay.json()["duplicate"] is True
    assert workspace.raw("/billing/credits/ledger").json()["balance"] == 1000
    completed_again = workspace("/billing/checkout", request)
    assert completed_again["payment_status"] == "succeeded"

    if provider == "stripe":
        invoice_id = workspace.raw("/billing/invoices").json()["invoices"][0]["id"]
        refund = workspace(
            f"/billing/invoices/{invoice_id}/refund-requests",
            {"amount_minor": 500, "reason": "synthetic partial refund"},
            status=201,
        )
        approved = workspace(
            f"/billing/admin/refunds/{refund['id']}/decision",
            {"decision": "approve"},
            owner="billing-operator",
        )
        assert approved["status"] == "approved"
        assert approved["provider_status"] == "pending"
        with main.database().read() as conn:
            provider_refund_id = conn.execute("""
                SELECT provider_resource_id
                FROM billing_provider_operation_events
                WHERE owner_id='billing-owner' AND refund_id=?
                  AND status='pending'
                ORDER BY sequence DESC LIMIT 1
            """, (refund["id"],)).fetchone()[0]
        wrong_refund = _signed_stripe_event(
            workspace, "evt_synthetic_stripe_wrong_refund", "refund.updated", {
                "object": {
                    "id": "re_wrong_synthetic_refund",
                    "status": "succeeded",
                    "payment_intent": "pi_synthetic_stripe_e2e",
                    "amount": 500,
                },
            }, secret=secret,
        )
        assert wrong_refund.status_code == 409
        refunded = _signed_stripe_event(
            workspace, "evt_synthetic_stripe_refund", "refund.updated", {
                "object": {
                    "id": provider_refund_id,
                    "status": "succeeded",
                    "payment_intent": "pi_synthetic_stripe_e2e",
                    "amount": 500,
                },
            }, secret=secret,
        )
        assert refunded.status_code == 200, refunded.text
        assert workspace.raw("/billing/credits/ledger").json()["balance"] == 800
        with main.database().read() as conn:
            assert [row[0] for row in conn.execute("""
                SELECT status FROM billing_provider_operation_events
                WHERE owner_id='billing-owner' AND refund_id=?
                ORDER BY sequence
            """, (refund["id"],))] == ["prepared", "pending", "succeeded"]


def test_synthetic_recurring_checkout_activates_only_after_paid_invoice_and_cancels_by_event(
    billing_workspace, monkeypatch,
):
    import http.client

    workspace = billing_workspace
    secret = "synthetic-stripe-webhook-secret-never-live-32"
    monkeypatch.setenv("NEX_ENV", "development")
    monkeypatch.setenv("NEX_BILLING_PROVIDER", "mock")
    monkeypatch.setenv("NEX_BILLING_ALLOW_MOCK", "true")
    monkeypatch.setenv("NEX_BILLING_SYNTHETIC_STRIPE_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(
        http.client, "HTTPSConnection",
        lambda *_args, **_kwargs: pytest.fail("no provider socket is allowed"),
    )
    plan = workspace("/billing/admin/plans", {
        "slug": "synthetic-stripe-monthly",
        "name": "Synthetic Stripe Monthly",
        "amount_minor": 2500,
        "currency": "USD",
        "billing_interval": "month",
        "credits_per_period": 1000,
        "seat_limit": 4,
        "is_public": True,
        "entitlements": {},
    }, owner="billing-operator", status=201)["plan"]
    checkout = workspace("/billing/checkout", {
        "plan_id": plan["id"],
        "provider": "stripe",
        "idempotency_key": "checkout-idempotency-stripe-monthly-0001",
    })
    subscription_event = _signed_stripe_event(
        workspace, "evt_synthetic_subscription_checkout", "checkout.session.completed", {
            "object": {
                "id": checkout["provider_session_id"],
                "client_reference_id": checkout["checkout_id"],
                "metadata": {"checkout_id": checkout["checkout_id"]},
                "mode": "subscription",
                "payment_status": "unpaid",
                "subscription": "sub_synthetic_stripe_monthly",
            },
        }, secret=secret,
    )
    assert subscription_event.status_code == 200, subscription_event.text
    assert workspace.raw("/billing/credits/ledger").json()["balance"] == 0
    repeated_checkout = workspace("/billing/checkout", {
        "plan_id": plan["id"],
        "provider": "stripe",
        "idempotency_key": "checkout-idempotency-stripe-monthly-0001",
    })
    assert repeated_checkout["payment_status"] == "pending"
    with main.database().read() as conn:
        subscription = conn.execute("""
            SELECT id,status FROM billing_subscriptions
            WHERE owner_id='billing-owner' AND external_subscription_id=?
        """, ("stripe:sub_synthetic_stripe_monthly",)).fetchone()
        assert tuple(subscription) == (
            subscription["id"], "incomplete",
        )
        local_subscription_id = subscription["id"]

    paid_invoice = _signed_stripe_event(
        workspace, "evt_synthetic_initial_invoice_paid", "invoice.paid", {
            "object": {
                "id": "in_synthetic_stripe_initial",
                "subscription": "sub_synthetic_stripe_monthly",
                "payment_intent": "pi_synthetic_stripe_monthly",
                "amount_paid": 2500,
                "currency": "usd",
                "subscription_details": {
                    "metadata": {"checkout_id": checkout["checkout_id"]},
                },
            },
        }, secret=secret,
    )
    assert paid_invoice.status_code == 200, paid_invoice.text
    assert workspace.raw("/billing/credits/ledger").json()["balance"] == 1000
    assert workspace.raw("/billing/overview").json()["subscription"]["status"] == "active"
    assert workspace.raw("/billing/checkouts").json()["checkouts"][0]["payment_status"] == "succeeded"

    real_orchestrator = billing.SyntheticPaymentOrchestrator

    class SyntheticCancellationFailure:
        def cancel_subscription(self, *_args, **_kwargs):
            raise ValueError("synthetic transient preparation failure")

    monkeypatch.setattr(
        billing, "SyntheticPaymentOrchestrator", SyntheticCancellationFailure,
    )
    failed_attempt = workspace.raw("/billing/subscription/cancel", method="POST")
    assert failed_attempt.status_code == 503
    monkeypatch.setattr(billing, "SyntheticPaymentOrchestrator", real_orchestrator)
    cancellation = workspace("/billing/subscription/cancel")
    repeated = workspace("/billing/subscription/cancel")
    assert cancellation["status"] == "scheduled"
    assert repeated["duplicate"] is True
    canceled_event = _signed_stripe_event(
        workspace, "evt_synthetic_subscription_canceled",
        "customer.subscription.deleted",
        {"object": {"id": "sub_synthetic_stripe_monthly"}},
        secret=secret,
    )
    assert canceled_event.status_code == 200, canceled_event.text
    with main.database().read() as conn:
        assert conn.execute("""
            SELECT status,cancel_at_period_end FROM billing_subscriptions
            WHERE owner_id='billing-owner' AND id=?
        """, (local_subscription_id,)).fetchone()[:] == ("canceled", 0)
        assert [row[0] for row in conn.execute("""
            SELECT status FROM billing_provider_operation_events
            WHERE owner_id='billing-owner' AND subscription_id=?
            ORDER BY sequence
        """, (local_subscription_id,))] == ["prepared", "pending", "succeeded"]


def test_concurrent_synthetic_checkouts_reserve_one_pending_session(
    billing_workspace, monkeypatch,
):
    import http.client

    workspace = billing_workspace
    monkeypatch.setenv("NEX_ENV", "development")
    monkeypatch.setenv("NEX_BILLING_PROVIDER", "mock")
    monkeypatch.setenv("NEX_BILLING_ALLOW_MOCK", "true")
    monkeypatch.setenv(
        "NEX_BILLING_SYNTHETIC_STRIPE_WEBHOOK_SECRET",
        "synthetic-stripe-webhook-secret-never-live-32",
    )
    monkeypatch.setattr(
        http.client, "HTTPSConnection",
        lambda *_args, **_kwargs: pytest.fail("no provider socket is allowed"),
    )
    plan = workspace("/billing/admin/plans", {
        "slug": "synthetic-stripe-concurrent",
        "name": "Synthetic Stripe Concurrent",
        "amount_minor": 2500,
        "currency": "USD",
        "billing_interval": "month",
        "credits_per_period": 100,
        "seat_limit": 2,
        "is_public": True,
        "entitlements": {},
    }, owner="billing-operator", status=201)["plan"]
    barrier = Barrier(2, timeout=5)

    def start_checkout(key):
        barrier.wait()
        return workspace.raw(
            "/billing/checkout",
            method="POST",
            body={
                "plan_id": plan["id"],
                "provider": "stripe",
                "idempotency_key": key,
            },
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(start_checkout, (
            "checkout-idempotency-race-one",
            "checkout-idempotency-race-two",
        )))
    assert statuses == [200, 409]
    with main.database().read() as conn:
        assert conn.execute("""
            SELECT count(*) FROM billing_checkout_sessions
            WHERE owner_id='billing-owner' AND status='pending'
        """).fetchone()[0] == 1
        assert conn.execute("""
            SELECT count(*) FROM billing_synthetic_provider_intents
            WHERE owner_id='billing-owner' AND operation='checkout'
        """).fetchone()[0] == 1
        assert conn.execute("""
            SELECT count(*) FROM billing_provider_operation_events
            WHERE owner_id='billing-owner' AND operation='checkout'
        """).fetchone()[0] == 2
    from types import SimpleNamespace
    future = int(time.time()) + 901
    monkeypatch.setattr(billing, "time", SimpleNamespace(time=lambda: future))
    history = workspace.raw("/billing/checkouts").json()["checkouts"]
    assert history[0]["payment_status"] == "expired"
    with main.database().read() as conn:
        assert conn.execute("""
            SELECT status FROM billing_provider_operation_events
            WHERE owner_id='billing-owner' AND operation='checkout'
            ORDER BY sequence DESC LIMIT 1
        """).fetchone()[0] == "cancelled"


def test_usage_metering_is_idempotent_and_reflected_in_owner_dashboard(billing_workspace):
    workspace = billing_workspace
    with main.database().transaction() as conn:
        call = Workforce(conn, "billing-owner").call("Writer", {
            "outcome": "completed", "duration_ms": 5,
            "input_tokens": 12, "output_tokens": 8,
            "estimated": False, "cost_micros": 7,
        })
        assert call is None
        assert record_usage(
            conn, "billing-owner", idempotency_key="synthetic-usage",
            category="workflow", quantity=3, unit="tasks", cost_micros=9,
        )
        assert not record_usage(
            conn, "billing-owner", idempotency_key="synthetic-usage",
            category="workflow", quantity=3, unit="tasks", cost_micros=9,
        )
        with pytest.raises(HTTPException) as conflict:
            record_usage(
                conn, "billing-owner", idempotency_key="synthetic-usage",
                category="workflow", quantity=4, unit="tasks", cost_micros=9,
            )
        assert conflict.value.detail == "Usage idempotency key conflict"

    overview = workspace.raw("/billing/overview").json()
    assert overview["usage_30d"]["calls"] == 1
    assert overview["usage_30d"]["quantity"] == 20
    assert overview["usage_30d"]["cost_micros"] == 7
    usage = workspace.raw("/billing/usage").json()["events"]
    assert {event["category"] for event in usage} == {"ai_model_call", "workflow"}
    assert workspace.raw("/billing/usage", owner="billing-other").json()["events"] == []


def test_credit_debit_idempotency_rejects_changed_amount_and_ledger_is_append_only(
    billing_workspace,
):
    with main.database().transaction() as conn:
        conn.execute("""
            INSERT INTO billing_credit_journals(
                id,owner_id,idempotency_key,event_type,description
            ) VALUES('append-only-seed','billing-owner','append-only-seed','plan_grant',
                     'synthetic grant')
        """)
        conn.execute("""
            INSERT INTO billing_credit_entries(
                owner_id,journal_id,debit_account,credit_account,amount
            ) VALUES('billing-owner','append-only-seed','platform_issuance','customer_wallet',100)
        """)
        consume_credits(
            conn, "billing-owner", 50, idempotency_key="synthetic-idempotent-debit",
            reference_id="synthetic-reference",
        )
        with pytest.raises(HTTPException) as conflict:
            consume_credits(
                conn, "billing-owner", 51, idempotency_key="synthetic-idempotent-debit",
                reference_id="synthetic-reference",
            )
        assert conflict.value.status_code == 409
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM billing_credit_entries WHERE journal_id='append-only-seed'")


def test_configured_entitlement_limit_is_atomic_and_idempotent(billing_workspace):
    with main.database().transaction() as conn:
        Customers(conn).create("entitlement-owner", "entitlement@test.invalid", "synthetic")
        conn.execute("""
            INSERT INTO billing_plans(
                id,slug,name,amount_minor,currency,billing_interval,credits_per_period
            ) VALUES('limited-plan','limited-plan','Limited',0,'USD','month',0)
        """)
        conn.execute("""
            INSERT INTO billing_plan_entitlements(plan_id,entitlement,limit_value)
            VALUES('limited-plan','workflows.month',1)
        """)
        conn.execute("""
            INSERT INTO billing_plan_entitlements(plan_id,entitlement,limit_value)
            VALUES('limited-plan','credits_per_workflow',3)
        """)
        conn.execute("""
            INSERT INTO billing_subscriptions(
                id,owner_id,plan_id,status,payment_provider,current_period_start
            ) VALUES('limited-subscription','entitlement-owner','limited-plan','active',
                     'disabled',unixepoch())
        """)
        conn.execute("""
            INSERT INTO billing_credit_journals(
                id,owner_id,idempotency_key,event_type,description
            ) VALUES('entitlement-seed','entitlement-owner','entitlement-seed',
                     'plan_grant','synthetic entitlement credit seed')
        """)
        conn.execute("""
            INSERT INTO billing_credit_entries(
                owner_id,journal_id,debit_account,credit_account,amount
            ) VALUES('entitlement-owner','entitlement-seed','platform_issuance',
                     'customer_wallet',6)
        """)
        assert consume_entitlement(
            conn, "entitlement-owner", "workflows.month",
            idempotency_key="workflow:first",
        )
        assert not consume_entitlement(
            conn, "entitlement-owner", "workflows.month",
            idempotency_key="workflow:first",
        )
        assert conn.execute("""
            SELECT coalesce(sum(
                CASE WHEN credit_account='customer_wallet' THEN amount
                     WHEN debit_account='customer_wallet' THEN -amount ELSE 0 END
            ),0) FROM billing_credit_entries WHERE owner_id='entitlement-owner'
        """).fetchone()[0] == 3
        with pytest.raises(HTTPException) as limit:
            consume_entitlement(
                conn, "entitlement-owner", "workflows.month",
                idempotency_key="workflow:second",
            )
        assert limit.value.status_code == 409
        assert limit.value.detail == "Plan limit reached for workflows.month"
