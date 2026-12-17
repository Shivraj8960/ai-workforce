"""Provider protocol fixtures are signed locally; no payment API is contacted."""

import hashlib
import hmac
import json
import sqlite3
from contextlib import closing

import pytest

from database import Database
from database.repositories import Customers
from payment_adapters import (
    IntentConflictError,
    RazorpaySyntheticAdapter,
    StripeSyntheticAdapter,
    WebhookVerificationError,
    create_checkout_intent,
    record_synthetic_intent,
)


def test_stripe_synthetic_signature_and_timestamp_validation():
    secret = "synthetic-stripe-webhook-key-never-live"
    now = 1_800_000_000
    body = json.dumps({
        "id": "evt_synthetic_1",
        "type": "checkout.session.completed",
        "data": {"object": {"id": "cs_synthetic_1"}},
    }, separators=(",", ":")).encode()
    signature = hmac.new(
        secret.encode(), str(now).encode() + b"." + body, hashlib.sha256,
    ).hexdigest()
    adapter = StripeSyntheticAdapter(secret, clock=lambda: now)

    event = adapter.verify_webhook(body, f"t={now},v1={signature}")
    assert event.provider == "stripe"
    assert event.event_id == "evt_synthetic_1"
    assert event.event_type == "checkout.session.completed"
    assert event.payload_sha256 == hashlib.sha256(body).hexdigest()

    with pytest.raises(WebhookVerificationError, match="invalid_signature"):
        adapter.verify_webhook(body, f"t={now},v1={'0' * 64}")
    with pytest.raises(WebhookVerificationError, match="stale_signature"):
        adapter.verify_webhook(body, f"t={now - 301},v1={signature}")
    with pytest.raises(WebhookVerificationError):
        adapter.verify_webhook(body + b" ", f"t={now},v1={signature}")


def test_razorpay_synthetic_signature_normalizes_synthetic_event():
    secret = "synthetic-razorpay-webhook-key-never-live"
    body = json.dumps({
        "event": "payment.captured",
        "payload": {"payment": {"entity": {"id": "pay_synthetic_1"}}},
    }, separators=(",", ":")).encode()
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    adapter = RazorpaySyntheticAdapter(secret)

    event = adapter.verify_webhook(body, signature, "evt_synthetic_razorpay_1")
    assert event.provider == "razorpay"
    assert event.event_type == "payment.captured"
    assert event.data["payment"]["entity"]["id"] == "pay_synthetic_1"
    with pytest.raises(WebhookVerificationError, match="invalid_signature"):
        adapter.verify_webhook(body, "0" * 64, "evt_synthetic_razorpay_1")
    with pytest.raises(WebhookVerificationError, match="invalid_webhook"):
        adapter.verify_webhook(body, signature, "")


def test_checkout_intents_never_send_requests_and_are_idempotent(tmp_path):
    database = Database(tmp_path / "synthetic-payments.db")
    database.initialize()
    with database.transaction() as conn:
        Customers(conn).create("synthetic-owner", "owner@test.invalid", "unused")
        intent = create_checkout_intent(
            "stripe",
            checkout_id="checkout-synthetic-1",
            amount_minor=2500,
            currency="USD",
            idempotency_key="checkout-key-synthetic-1",
        )
        assert intent["network_request_sent"] is False
        assert intent["state"] == "not_submitted"
        assert "checkout_url" not in intent
        row_id, created = record_synthetic_intent(conn, "synthetic-owner", intent)
        repeated_id, repeated = record_synthetic_intent(conn, "synthetic-owner", intent)
        assert row_id == repeated_id and created and not repeated

        changed = {**intent, "amount_minor": 3000}
        with pytest.raises(IntentConflictError):
            record_synthetic_intent(conn, "synthetic-owner", changed)

        row = conn.execute("""
            SELECT provider,state,network_attempts,length(request_sha256) AS digest_size
            FROM billing_synthetic_provider_intents WHERE id=?
        """, (row_id,)).fetchone()
        assert tuple(row) == ("stripe", "not_submitted", 0, 64)
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute("""
                UPDATE billing_synthetic_provider_intents
                SET state='submitted' WHERE id=?
            """, (row_id,))

    with closing(database.connect()) as conn:
        with pytest.raises(RuntimeError, match="transaction"):
            record_synthetic_intent(conn, "synthetic-owner", intent)


def test_checkout_intent_rejects_invalid_amount_currency_and_provider():
    with pytest.raises(ValueError):
        create_checkout_intent(
            "paypal", checkout_id="synthetic", amount_minor=10, currency="USD",
            idempotency_key="synthetic-key",
        )
    with pytest.raises(ValueError):
        create_checkout_intent(
            "razorpay", checkout_id="synthetic", amount_minor=True, currency="USD",
            idempotency_key="synthetic-key",
        )
    with pytest.raises(ValueError):
        create_checkout_intent(
            "razorpay", checkout_id="synthetic", amount_minor=10, currency="usd",
            idempotency_key="synthetic-key",
        )
