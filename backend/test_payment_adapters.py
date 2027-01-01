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
    append_provider_operation_event,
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


def test_provider_operation_events_are_tenant_scoped_append_only_and_no_network(tmp_path):
    database = Database(tmp_path / "synthetic-provider-events.db")
    database.initialize()
    checkout_id = "a" * 32
    with database.transaction() as conn:
        Customers(conn).create("synthetic-owner", "owner@test.invalid", "unused")
        Customers(conn).create("other-owner", "other@test.invalid", "unused")
        conn.execute("""
            INSERT INTO billing_checkout_sessions(
                id,owner_id,plan_id,payment_provider,expires_at
            ) VALUES(?,?,'plan_free','mock',unixepoch()+900)
        """, (checkout_id, "synthetic-owner"))
        intent = create_checkout_intent(
            "stripe",
            checkout_id=checkout_id,
            amount_minor=2500,
            currency="USD",
            idempotency_key=f"checkout:{checkout_id}",
            plan_id="plan_free",
            billing_interval="month",
        )
        record_synthetic_intent(conn, "synthetic-owner", intent)
        _, created = append_provider_operation_event(
            conn, "synthetic-owner",
            provider="stripe",
            operation="checkout",
            local_resource_id=checkout_id,
            idempotency_key=f"checkout:{checkout_id}",
            status="prepared",
            source="application",
            event_type="checkout.prepared",
            intent=intent,
        )
        assert created
        append_provider_operation_event(
            conn, "synthetic-owner",
            provider="stripe",
            operation="checkout",
            local_resource_id=checkout_id,
            idempotency_key=f"checkout:{checkout_id}",
            status="pending",
            source="synthetic_transport",
            event_type="checkout.synthetic_response",
            provider_resource_id="cs_test_nexai_synthetic",
        )
        append_provider_operation_event(
            conn, "synthetic-owner",
            provider="stripe",
            operation="checkout",
            local_resource_id=checkout_id,
            idempotency_key=f"checkout:{checkout_id}",
            status="succeeded",
            source="verified_webhook",
            event_type="checkout.session.completed",
            provider_event_id="evt_synthetic_checkout_1",
            payload_sha256="b" * 64,
        )
        rows = conn.execute("""
            SELECT sequence,status,provider_resource_id,network_attempts,
                   length(request_sha256),length(idempotency_key_sha256)
            FROM billing_provider_operation_events
            WHERE owner_id=? AND checkout_id=? ORDER BY sequence
        """, ("synthetic-owner", checkout_id)).fetchall()
        assert [tuple(row) for row in rows] == [
            (1, "prepared", None, 0, 64, 64),
            (2, "pending", "cs_test_nexai_synthetic", 0, 64, 64),
            (3, "succeeded", "cs_test_nexai_synthetic", 0, 64, 64),
        ]
        terminal_id, terminal_created = append_provider_operation_event(
            conn, "synthetic-owner",
            provider="stripe",
            operation="checkout",
            local_resource_id=checkout_id,
            idempotency_key=f"checkout:{checkout_id}",
            status="pending",
            source="synthetic_transport",
            event_type="checkout.late_pending",
        )
        assert not terminal_created and terminal_id
        assert conn.execute("""
            SELECT count(*) FROM billing_provider_operation_events WHERE checkout_id=?
        """, (checkout_id,)).fetchone()[0] == 3
        digests = conn.execute("""
            SELECT idempotency_key_sha256,request_sha256
            FROM billing_provider_operation_events
            WHERE checkout_id=? ORDER BY sequence LIMIT 1
        """, (checkout_id,)).fetchone()
        with pytest.raises(sqlite3.IntegrityError, match="transition"):
            conn.execute("""
                INSERT INTO billing_provider_operation_events(
                    id,owner_id,provider,operation,checkout_id,sequence,
                    idempotency_key_sha256,request_sha256,status,source,event_type
                ) VALUES(?,?,'stripe','checkout',?,4,?,?,'pending','synthetic_transport',
                         'database-level-regression')
            """, (
                "9" * 32, "synthetic-owner", checkout_id,
                digests["idempotency_key_sha256"], digests["request_sha256"],
            ))
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("""
                UPDATE billing_provider_operation_events SET status='failed'
                WHERE checkout_id=?
            """, (checkout_id,))
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("""
                DELETE FROM billing_provider_operation_events WHERE checkout_id=?
            """, (checkout_id,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("""
                INSERT INTO billing_provider_operation_events(
                    id,owner_id,provider,operation,checkout_id,sequence,
                    idempotency_key_sha256,request_sha256,status,source,event_type
                ) VALUES(?,?,'stripe','checkout',?,1,?,?,'prepared','application','cross-tenant')
            """, (
                "c" * 32, "other-owner", checkout_id, "d" * 64, "e" * 64,
            ))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("""
                INSERT INTO billing_provider_operation_events(
                    id,owner_id,provider,operation,checkout_id,sequence,
                    idempotency_key_sha256,request_sha256,status,source,event_type,
                    network_attempts
                ) VALUES(?,?,'stripe','checkout',?,1,?,?,'prepared','application',
                         'network-attempt-forbidden',1)
            """, (
                "f" * 32, "synthetic-owner", checkout_id, "1" * 64, "2" * 64,
            ))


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
