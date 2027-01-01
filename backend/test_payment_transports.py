"""Provider transport contracts use mocked HTTP responses only."""

import base64
import hashlib
import json
from urllib.parse import parse_qs

import pytest

from payment_transports import (
    ProviderTransportError,
    RazorpayTransportAdapter,
    StripeTransportAdapter,
    TransportResponse,
    _HttpsTransport,
)


STRIPE_KEY = "sk_test_synthetic_release_key_123456"
RAZORPAY_KEY_ID = "rzp_test_synthetic_key_id"
RAZORPAY_KEY_SECRET = "rzp_test_synthetic_key_secret"


class MockTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def request(self, method, url, headers, body, timeout):
        self.requests.append({
            "method": method,
            "url": url,
            "headers": dict(headers),
            "body": body,
            "timeout": timeout,
        })
        if not self.responses:
            raise AssertionError("unexpected provider transport request")
        return self.responses.pop(0)


def response(payload, status=200):
    return TransportResponse(
        status,
        json.dumps(payload, separators=(",", ":")).encode("utf-8"),
    )


def test_stripe_test_checkout_form_and_idempotency():
    mocked = MockTransport(response({
        "id": "cs_test_synthetic_1",
        "status": "open",
        "url": "https://checkout.stripe.com/c/pay/cs_test_synthetic_1",
        "client_reference_id": "checkout_synthetic_1",
    }, status=200))
    adapter = StripeTransportAdapter(STRIPE_KEY, transport=mocked)

    result = adapter.create_checkout_session(
        checkout_id="checkout_synthetic_1",
        amount_minor=2500,
        currency="USD",
        idempotency_key="release-test-checkout-1",
        description="Synthetic monthly plan",
        success_url="https://nex-ai.test.invalid/billing/success",
        cancel_url="https://nex-ai.test.invalid/billing/cancel",
        recurring_interval="month",
    )

    request = mocked.requests[0]
    fields = parse_qs(request["body"].decode("ascii"))
    assert result.provider == "stripe"
    assert result.resource_id == "cs_test_synthetic_1"
    assert result.checkout_url == "https://checkout.stripe.com/c/pay/cs_test_synthetic_1"
    assert request["method"] == "POST"
    assert request["url"] == "https://api.stripe.com/v1/checkout/sessions"
    assert request["headers"]["Authorization"] == f"Bearer {STRIPE_KEY}"
    assert request["headers"]["Idempotency-Key"] == "release-test-checkout-1"
    assert fields["mode"] == ["subscription"]
    assert fields["line_items[0][price_data][unit_amount]"] == ["2500"]
    assert fields["line_items[0][price_data][recurring][interval]"] == ["month"]
    assert mocked.responses == []


def test_stripe_refund_and_period_end_cancellation_use_mocked_responses():
    mocked = MockTransport(
        response({
            "id": "re_synthetic_1",
            "status": "succeeded",
            "payment_intent": "pi_synthetic_1",
            "amount": 500,
        }),
        response({
            "id": "sub_synthetic_1",
            "status": "active",
            "cancel_at_period_end": True,
        }),
    )
    adapter = StripeTransportAdapter(STRIPE_KEY, transport=mocked)

    refund = adapter.create_refund(
        payment_intent_id="pi_synthetic_1",
        amount_minor=500,
        idempotency_key="release-test-refund-1",
        reason="requested_by_customer",
    )
    cancelled = adapter.cancel_subscription(
        subscription_id="sub_synthetic_1",
        idempotency_key="release-test-cancel-1",
        at_period_end=True,
    )

    refund_request, cancel_request = mocked.requests
    assert refund.resource_id == "re_synthetic_1"
    assert cancelled.cancel_at_period_end is True
    assert parse_qs(refund_request["body"].decode()) == {
        "payment_intent": ["pi_synthetic_1"],
        "amount": ["500"],
        "reason": ["requested_by_customer"],
    }
    assert cancel_request["url"].endswith("/v1/subscriptions/sub_synthetic_1")
    assert parse_qs(cancel_request["body"].decode()) == {
        "cancel_at_period_end": ["true"],
    }


def test_razorpay_order_has_stable_receipt_and_test_basic_auth():
    mocked = MockTransport(response({
        "id": "order_synthetic_1",
        "status": "created",
        "amount": 1800,
        "currency": "USD",
        "receipt": "nexai_" + hashlib.sha256(
            b"release-razorpay-order-1",
        ).hexdigest()[:32],
    }, status=200))
    adapter = RazorpayTransportAdapter(
        RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, transport=mocked,
    )

    result = adapter.create_order(
        checkout_id="checkout_synthetic_2",
        amount_minor=1800,
        currency="USD",
        idempotency_key="release-razorpay-order-1",
        description="Synthetic plan",
    )

    request = mocked.requests[0]
    payload = json.loads(request["body"])
    expected_auth = base64.b64encode(
        f"{RAZORPAY_KEY_ID}:{RAZORPAY_KEY_SECRET}".encode(),
    ).decode()
    assert result.provider == "razorpay"
    assert result.resource_id == "order_synthetic_1"
    assert request["url"] == "https://api.razorpay.com/v1/orders"
    assert request["headers"]["Authorization"] == f"Basic {expected_auth}"
    assert request["headers"]["Content-Type"] == "application/json"
    assert payload["amount"] == 1800
    assert payload["currency"] == "USD"
    assert len(payload["receipt"]) <= 40
    assert payload["notes"]["checkout_id"] == "checkout_synthetic_2"


def test_razorpay_refund_and_subscription_cancel_use_mocked_responses():
    mocked = MockTransport(
        response({
            "id": "rfnd_synthetic_1",
            "status": "processed",
            "payment_id": "pay_synthetic_1",
            "amount": 900,
        }),
        response({
            "id": "sub_synthetic_2",
            "status": "active",
            "cancel_at_cycle_end": True,
        }),
    )
    adapter = RazorpayTransportAdapter(
        RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, transport=mocked,
    )

    refund = adapter.create_refund(
        payment_id="pay_synthetic_1",
        amount_minor=900,
        idempotency_key="release-razorpay-refund-1",
    )
    cancelled = adapter.cancel_subscription(
        subscription_id="sub_synthetic_2",
        idempotency_key="release-razorpay-cancel-1",
        at_period_end=True,
    )

    refund_request, cancel_request = mocked.requests
    assert refund.resource_id == "rfnd_synthetic_1"
    assert cancelled.cancel_at_period_end is True
    assert refund_request["url"].endswith("/v1/payments/pay_synthetic_1/refund")
    assert json.loads(refund_request["body"])["amount"] == 900
    assert cancel_request["url"].endswith("/v1/subscriptions/sub_synthetic_2/cancel")
    assert json.loads(cancel_request["body"])["cancel_at_cycle_end"] is True


def test_razorpay_subscription_creation_binds_checkout_and_idempotency_digest():
    mocked = MockTransport(response({
        "id": "sub_synthetic_3",
        "status": "created",
        "plan_id": "plan_synthetic_3",
        "quantity": 1,
        "notes": {"checkout_id": "checkout_synthetic_3"},
    }, status=201))
    adapter = RazorpayTransportAdapter(
        RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, transport=mocked,
    )

    result = adapter.create_subscription(
        checkout_id="checkout_synthetic_3",
        plan_id="plan_synthetic_3",
        idempotency_key="release-razorpay-subscription-3",
        description="Synthetic recurring plan",
        total_count=24,
        quantity=1,
    )

    request = mocked.requests[0]
    body = json.loads(request["body"])
    assert result.resource_id == "sub_synthetic_3"
    assert request["url"] == "https://api.razorpay.com/v1/subscriptions"
    assert body["plan_id"] == "plan_synthetic_3"
    assert body["total_count"] == 24 and body["customer_notify"] == 0
    assert body["notes"]["checkout_id"] == "checkout_synthetic_3"
    assert len(body["notes"]["idempotency_digest"]) == 64


@pytest.mark.parametrize("key", [
    "sk_live_not-allowed",
    "synthetic-stripe-secret",
    "sk_test_short",
])
def test_stripe_transport_rejects_non_test_or_malformed_credentials(key):
    with pytest.raises(ValueError, match="test-mode"):
        StripeTransportAdapter(key, transport=MockTransport())


def test_razorpay_transport_rejects_non_test_credentials():
    with pytest.raises(ValueError, match="test-mode"):
        RazorpayTransportAdapter(
            "rzp_live_key_id", "rzp_live_key_secret",
            transport=MockTransport(),
        )


def test_invalid_inputs_fail_before_any_mock_transport_request():
    mocked = MockTransport()
    adapter = StripeTransportAdapter(STRIPE_KEY, transport=mocked)

    with pytest.raises(ValueError, match="checkout"):
        adapter.create_checkout_session(
            checkout_id="checkout",
            amount_minor=True,
            currency="USD",
            idempotency_key="release-test-1",
            description="Synthetic",
            success_url="https://nex-ai.test.invalid/ok",
            cancel_url="https://nex-ai.test.invalid/cancel",
        )
    with pytest.raises(ValueError, match="return URL"):
        adapter.create_checkout_session(
            checkout_id="checkout",
            amount_minor=100,
            currency="USD",
            idempotency_key="release-test-2",
            description="Synthetic",
            success_url="http://nex-ai.test.invalid/ok",
            cancel_url="https://nex-ai.test.invalid/cancel",
        )
    assert mocked.requests == []


def test_provider_errors_never_include_response_body_or_credentials():
    secret_response = (
        '{"error":"private synthetic response and credential sk_test_fake"}'
    ).encode()
    mocked = MockTransport(TransportResponse(401, secret_response))
    adapter = StripeTransportAdapter(STRIPE_KEY, transport=mocked)

    with pytest.raises(ProviderTransportError) as raised:
        adapter.create_refund(
            payment_intent_id="pi_synthetic_1",
            idempotency_key="release-test-refund-error",
        )

    message = str(raised.value)
    assert "HTTP 401" in message
    assert "private synthetic response" not in message
    assert "sk_test_fake" not in message


def test_provider_response_must_match_requested_resource():
    mocked = MockTransport(response({
        "id": "re_synthetic_2",
        "status": "succeeded",
        "payment_intent": "pi_another_synthetic_payment",
        "amount": 500,
    }))
    adapter = StripeTransportAdapter(STRIPE_KEY, transport=mocked)

    with pytest.raises(ProviderTransportError, match="response_mismatch"):
        adapter.create_refund(
            payment_intent_id="pi_synthetic_1",
            amount_minor=500,
            idempotency_key="release-test-refund-mismatch",
        )


def test_default_transport_pins_https_provider_host_without_network():
    pinned = _HttpsTransport("stripe", "api.stripe.com")

    with pytest.raises(ProviderTransportError, match="invalid_endpoint"):
        pinned.request(
            "POST",
            "https://attacker.invalid/v1/refunds",
            {},
            b"",
            1.0,
        )
