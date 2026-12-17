"""Sandbox adapter wiring is mocked; no test sends provider traffic."""

import base64
from contextlib import redirect_stdout
import io
import json
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

import payment_sandbox
from payment_sandbox import create_test_checkout
from payment_transports import TransportResponse


class MockTransport:
    def __init__(self, response_factory):
        self.response_factory = response_factory
        self.requests = []

    def request(self, method, url, headers, body, timeout):
        self.requests.append((method, url, headers, body, timeout))
        return TransportResponse(200, json.dumps(self.response_factory(
            method, url, headers, body,
        )).encode())


def environment(**updates):
    return {
        "NEX_ENV": "staging",
        "NEX_BILLING_PROVIDER": "disabled",
        "NEX_BILLING_LIVE_ENABLED": "false",
        "NEX_SANDBOX_PAYMENTS_ENABLED": "true",
        "NEX_PUBLIC_ORIGIN": "https://stage.test.invalid",
        "NEX_STRIPE_TEST_SECRET_KEY": "sk_test_synthetic_sandbox_key_123",
        "NEX_RAZORPAY_TEST_KEY_ID": "rzp_test_synthetic_key_id",
        "NEX_RAZORPAY_TEST_KEY_SECRET": "rzp_test_synthetic_key_secret",
        **updates,
    }


def test_stripe_sandbox_checkout_wires_mock_transport_and_returns_test_session():
    def response(_method, _url, _headers, raw):
        fields = parse_qs(raw.decode())
        checkout_id = fields["client_reference_id"][0]
        return {
            "id": "cs_test_synthetic",
            "status": "open",
            "url": "https://checkout.stripe.com/c/pay/cs_test_synthetic",
            "client_reference_id": checkout_id,
        }

    transport = MockTransport(response)
    result = create_test_checkout(
        "stripe", amount_minor=2500, currency="USD",
        description="Synthetic test plan", confirmed=True,
        env=environment(), transport=transport,
    )
    method, url, headers, body, timeout = transport.requests[0]
    fields = parse_qs(body.decode())
    assert (method, url, timeout) == (
        "POST", "https://api.stripe.com/v1/checkout/sessions", 8.0,
    )
    assert headers["Authorization"].startswith("Bearer sk_test_")
    assert headers["Idempotency-Key"].startswith("sandbox_")
    assert fields["success_url"] == ["https://stage.test.invalid/billing/sandbox-success"]
    assert fields["cancel_url"] == ["https://stage.test.invalid/billing/sandbox-cancel"]
    assert fields["line_items[0][price_data][unit_amount]"] == ["2500"]
    assert result.status == "open" and result.checkout_url.startswith("https://checkout.stripe.com/")


def test_sandbox_cli_never_prints_the_hosted_checkout_url(monkeypatch):
    hosted_url = "https://checkout.stripe.com/c/pay/synthetic-secret"
    monkeypatch.setattr(
        payment_sandbox,
        "create_test_checkout",
        lambda _provider, **_kwargs: SimpleNamespace(
            provider="stripe", status="open", checkout_url=hosted_url,
        ),
    )
    output = io.StringIO()
    with redirect_stdout(output):
        payment_sandbox.main([
            "--provider", "stripe", "--amount-minor", "100", "--confirm-network",
        ])
    assert "sandbox artifact created" in output.getvalue()
    assert hosted_url not in output.getvalue()
    assert "intentionally not printed" in output.getvalue()


def test_razorpay_sandbox_order_uses_test_basic_auth_and_stable_receipt():
    def response(_method, _url, _headers, raw):
        payload = json.loads(raw)
        return {
            "id": "order_synthetic",
            "status": "created",
            "amount": payload["amount"],
            "currency": payload["currency"],
            "receipt": payload["receipt"],
        }

    transport = MockTransport(response)
    result = create_test_checkout(
        "razorpay", amount_minor=1800, currency="USD",
        description="Synthetic test plan", confirmed=True,
        env=environment(), transport=transport,
    )
    method, url, headers, raw, _timeout = transport.requests[0]
    body = json.loads(raw)
    expected = base64.b64encode(
        b"rzp_test_synthetic_key_id:rzp_test_synthetic_key_secret",
    ).decode()
    assert (method, url) == ("POST", "https://api.razorpay.com/v1/orders")
    assert headers["Authorization"] == "Basic " + expected
    assert body["amount"] == 1800 and body["receipt"].startswith("nexai_")
    assert len(body["receipt"]) == 38
    assert body["notes"]["checkout_id"].startswith("sandbox_")
    assert result.status == "created" and result.checkout_url is None


@pytest.mark.parametrize("settings", [
    {"NEX_STRIPE_TEST_SECRET_KEY": ""},
    {"NEX_ENV": "production"},
    {"NEX_BILLING_PROVIDER": "stripe"},
    {"NEX_BILLING_LIVE_ENABLED": "true"},
    {"NEX_BILLING_LIVE_ENABLED": "enabled"},
    {"NEX_SANDBOX_PAYMENTS_ENABLED": "false"},
    {"NEX_STRIPE_TEST_SECRET_KEY": "sk_live_synthetic_not_allowed"},
])
def test_sandbox_payment_wiring_fails_closed_before_network(settings):
    transport = MockTransport(lambda *_: pytest.fail("provider request must not be sent"))
    with pytest.raises(ValueError):
        create_test_checkout(
            "stripe", amount_minor=100, currency="USD",
            description="Synthetic", confirmed=True,
            env=environment(**settings), transport=transport,
        )
    assert transport.requests == []


def test_sandbox_checkout_requires_explicit_consent_and_valid_return_origin():
    transport = MockTransport(lambda *_: pytest.fail("provider request must not be sent"))
    with pytest.raises(ValueError, match="confirmation"):
        create_test_checkout(
            "stripe", amount_minor=100, currency="USD",
            description="Synthetic", env=environment(), transport=transport,
        )
    with pytest.raises(ValueError, match="HTTPS public origin"):
        create_test_checkout(
            "stripe", amount_minor=100, currency="USD",
            description="Synthetic", confirmed=True,
            env=environment(NEX_PUBLIC_ORIGIN="https://attacker.test.invalid/path"),
            transport=transport,
        )
    assert transport.requests == []
