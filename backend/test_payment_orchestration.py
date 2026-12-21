"""Application payment orchestration is exercised with no-network providers."""

import hashlib
import hmac
import json
import time

import pytest

from payment_adapters import (
    RazorpaySyntheticAdapter,
    StripeSyntheticAdapter,
    WebhookVerificationError,
    create_checkout_intent,
)
from payment_orchestration import SyntheticPaymentOrchestrator


def _stripe_event(secret, event_id, event_type, data, *, timestamp):
    raw = json.dumps({
        "id": event_id, "type": event_type, "data": data,
    }, separators=(",", ":")).encode()
    signature = hmac.new(
        secret.encode(), str(timestamp).encode() + b"." + raw, hashlib.sha256,
    ).hexdigest()
    return raw, f"t={timestamp},v1={signature}"


@pytest.mark.parametrize(
    ("provider", "billing_interval"),
    [
        ("stripe", "month"),
        ("stripe", "once"),
        ("razorpay", "month"),
        ("razorpay", "once"),
    ],
)
def test_synthetic_checkout_uses_existing_adapters_without_socket_io(
    monkeypatch, provider, billing_interval,
):
    import http.client

    def no_https(*_args, **_kwargs):
        pytest.fail("synthetic checkout must not create an HTTPS connection")

    monkeypatch.setattr(http.client, "HTTPSConnection", no_https)
    gateway = SyntheticPaymentOrchestrator()
    result = gateway.create_checkout(
        provider,
        checkout_id="checkout_synthetic_1",
        amount_minor=2500,
        currency="USD",
        idempotency_key="checkout-idempotency-synthetic-1",
        description="Synthetic Pro",
        origin="https://app.test.invalid",
        billing_interval=billing_interval,
        provider_plan_id="plan_synthetic_1",
    )
    assert result["provider"] == provider
    assert result["status"] in {"open", "created"}
    assert result["resource_id"].startswith(("cs_test_nexai_", "order_nexai_", "sub_nexai_"))
    assert result["checkout_url"] is None
    transport = gateway._transports[provider]
    assert len(transport.requests) == 1
    assert transport.requests[0][0] == "POST"


def test_provider_intent_digest_binds_plan_and_interval():
    base = {
        "provider": "stripe",
        "checkout_id": "checkout_synthetic_1",
        "amount_minor": 2500,
        "currency": "USD",
        "idempotency_key": "checkout-idempotency-synthetic-1",
    }
    first = create_checkout_intent(**base, plan_id="plan_a", billing_interval="month")
    same = create_checkout_intent(**base, plan_id="plan_a", billing_interval="month")
    changed = create_checkout_intent(**base, plan_id="plan_b", billing_interval="month")
    assert first == same
    assert first != changed
    assert first["network_request_sent"] is False
    assert first["state"] == "not_submitted"


@pytest.mark.parametrize("provider", ["stripe", "razorpay"])
def test_equal_partial_refunds_have_distinct_ids_but_retries_are_stable(provider):
    gateway = SyntheticPaymentOrchestrator()
    first = gateway.create_refund(
        provider, payment_id="pay_synthetic", amount_minor=500, idempotency_key="refund:first",
    )
    retry = gateway.create_refund(
        provider, payment_id="pay_synthetic", amount_minor=500, idempotency_key="refund:first",
    )
    second = gateway.create_refund(
        provider, payment_id="pay_synthetic", amount_minor=500, idempotency_key="refund:second",
    )
    assert first == retry
    assert first["resource_id"] != second["resource_id"]


def test_stripe_webhook_verification_normalizes_paid_one_time_checkout():
    secret = "synthetic-stripe-webhook-secret"
    now = int(time.time())
    raw, signature = _stripe_event(secret, "evt_synthetic_checkout", "checkout.session.completed", {
        "object": {
            "id": "cs_test_synthetic",
            "client_reference_id": "checkout_synthetic_1",
            "metadata": {"checkout_id": "checkout_synthetic_1"},
            "mode": "payment",
            "payment_status": "paid",
            "payment_intent": "pi_synthetic_1",
            "amount_total": 2500,
            "currency": "usd",
        },
    }, timestamp=now)
    gateway = SyntheticPaymentOrchestrator()
    event = gateway.verify_webhook("stripe", raw, signature, secret=secret)
    assert event.provider == "stripe"
    assert gateway.normalize_event("stripe", event) == (
        "checkout.completed",
        {
            "checkout_id": "checkout_synthetic_1",
            "payment_id": "pi_synthetic_1",
            "amount_minor": 2500,
            "currency": "USD",
            "provider_session_id": "cs_test_synthetic",
        },
    )


def test_stripe_subscription_checkout_waits_for_paid_invoice_event():
    secret = "synthetic-stripe-webhook-secret"
    raw, signature = _stripe_event(
        secret, "evt_synthetic_subscription_checkout",
        "checkout.session.completed", {"object": {
            "id": "cs_test_subscription",
            "client_reference_id": "checkout_synthetic_subscription",
            "metadata": {"checkout_id": "checkout_synthetic_subscription"},
            "mode": "subscription",
            "payment_status": "unpaid",
            "subscription": "sub_synthetic_subscription",
        }}, timestamp=int(time.time()),
    )
    gateway = SyntheticPaymentOrchestrator()
    event = gateway.verify_webhook("stripe", raw, signature, secret=secret)
    assert gateway.normalize_event("stripe", event) == (
        "subscription.checkout_completed",
        {
            "checkout_id": "checkout_synthetic_subscription",
            "subscription_id": "sub_synthetic_subscription",
            "provider_session_id": "cs_test_subscription",
        },
    )


def test_razorpay_webhook_verification_normalizes_captured_order():
    secret = "synthetic-razorpay-webhook-secret"
    raw = json.dumps({
        "event": "payment.captured",
        "payload": {"payment": {"entity": {
            "id": "pay_synthetic_1",
            "order_id": "order_nexai_synthetic_2",
            "amount": 1800,
            "currency": "usd",
            "notes": {"checkout_id": "checkout_synthetic_2"},
        }}},
    }, separators=(",", ":")).encode()
    signature = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    gateway = SyntheticPaymentOrchestrator()
    event = gateway.verify_webhook(
        "razorpay", raw, signature, event_id="evt_synthetic_rzp_1", secret=secret,
    )
    assert gateway.normalize_event("razorpay", event) == (
        "checkout.completed",
        {
            "checkout_id": "checkout_synthetic_2",
            "payment_id": "pay_synthetic_1",
            "amount_minor": 1800,
            "currency": "USD",
            "provider_session_id": "order_nexai_synthetic_2",
        },
    )


def test_webhook_adapters_reject_invalid_signatures_before_normalization():
    gateway = SyntheticPaymentOrchestrator()
    with pytest.raises(WebhookVerificationError):
        gateway.verify_webhook(
            "stripe", b"{}", "t=1800000000,v1=" + "0" * 64,
            secret="synthetic-stripe-webhook-secret",
        )
    with pytest.raises(WebhookVerificationError):
        gateway.verify_webhook(
            "razorpay", b"{}", "0" * 64, event_id="evt_synthetic_bad",
            secret="synthetic-razorpay-webhook-secret",
        )


def test_checkout_return_origin_rejects_untrusted_schemes_and_paths():
    gateway = SyntheticPaymentOrchestrator()
    with pytest.raises(ValueError, match="origin"):
        gateway.create_checkout(
            "stripe",
            checkout_id="checkout_synthetic_1",
            amount_minor=100,
            currency="USD",
            idempotency_key="checkout-idempotency-synthetic-1",
            description="Synthetic",
            origin="https://app.test.invalid/attacker",
            billing_interval="month",
        )
