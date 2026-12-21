"""Dormant, test-mode-only Stripe and Razorpay HTTP transports.

These clients are deliberately not connected to billing routes or runtime
configuration. They accept only provider test credentials; tests inject a
mocked transport and never send requests to a provider.
"""

from dataclasses import dataclass
import base64
import hashlib
import http.client
import json
import re
import ssl
from urllib.parse import urlencode, urlsplit


MAX_RESPONSE_BYTES = 1024 * 1024
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_PROVIDER_ID = re.compile(r"^[A-Za-z0-9_]{1,128}$")
_IDEMPOTENCY = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")
_REFUND_REASONS = frozenset({
    "duplicate", "fraudulent", "requested_by_customer",
})


class ProviderTransportError(RuntimeError):
    """Sanitized provider transport failure; response bodies are never exposed."""

    def __init__(self, provider, code, status_code=None):
        self.provider = provider
        self.code = code
        self.status_code = status_code
        suffix = f" (HTTP {status_code})" if status_code is not None else ""
        super().__init__(f"{provider} request failed: {code}{suffix}")


@dataclass(frozen=True)
class TransportResponse:
    status_code: int
    body: bytes


@dataclass(frozen=True)
class CheckoutResult:
    provider: str
    resource_id: str
    status: str
    checkout_url: str | None = None


@dataclass(frozen=True)
class RefundResult:
    provider: str
    resource_id: str
    status: str


@dataclass(frozen=True)
class SubscriptionResult:
    provider: str
    resource_id: str
    status: str
    cancel_at_period_end: bool


class _HttpsTransport:
    """Minimal HTTPS transport pinned to one provider host; never follows redirects."""

    def __init__(self, provider, hostname):
        self.provider = provider
        self.hostname = hostname

    def request(self, method, url, headers, body, timeout):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != self.hostname
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise ProviderTransportError(self.provider, "invalid_endpoint")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        connection = http.client.HTTPSConnection(
            self.hostname,
            port=443,
            timeout=timeout,
            context=ssl.create_default_context(),
        )
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            payload = response.read(MAX_RESPONSE_BYTES + 1)
            if len(payload) > MAX_RESPONSE_BYTES:
                raise ProviderTransportError(self.provider, "response_too_large")
            # Redirects are intentionally surfaced as errors; credentials and
            # request bodies are never forwarded to a second host.
            return TransportResponse(response.status, payload)
        except ProviderTransportError:
            raise
        except (OSError, http.client.HTTPException, ssl.SSLError):
            raise ProviderTransportError(self.provider, "transport_unavailable") from None
        finally:
            connection.close()


def _validate_checkout(
    checkout_id, amount_minor, currency, idempotency_key, description,
):
    if (
        not isinstance(checkout_id, str)
        or not _IDENTIFIER.fullmatch(checkout_id)
        or type(amount_minor) is not int
        or not 1 <= amount_minor <= 1_000_000_000_000
        or not isinstance(currency, str)
        or not _CURRENCY.fullmatch(currency)
        or not isinstance(idempotency_key, str)
        or not _IDEMPOTENCY.fullmatch(idempotency_key)
        or not isinstance(description, str)
        or not description.strip()
        or len(description) > 500
    ):
        raise ValueError("Invalid checkout request")


def _validate_https_return_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("Invalid checkout return URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ValueError("Invalid checkout return URL")
    return value


def _json_response(provider, response, expected_status=(200,)):
    if not isinstance(response, TransportResponse):
        raise ProviderTransportError(provider, "invalid_transport_response")
    if response.status_code not in expected_status:
        raise ProviderTransportError(provider, "provider_rejected_request", response.status_code)
    if not isinstance(response.body, bytes) or len(response.body) > MAX_RESPONSE_BYTES:
        raise ProviderTransportError(provider, "invalid_response")

    def reject_constant(_value):
        raise ValueError("Invalid JSON constant")

    try:
        payload = json.loads(response.body.decode("utf-8"), parse_constant=reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ProviderTransportError(provider, "invalid_response") from None
    if not isinstance(payload, dict):
        raise ProviderTransportError(provider, "invalid_response")
    return payload


def _provider_id(provider, payload, key="id"):
    value = payload.get(key)
    if not isinstance(value, str) or not _PROVIDER_ID.fullmatch(value):
        raise ProviderTransportError(provider, "invalid_response")
    return value


def _provider_status(provider, payload, allowed):
    value = payload.get("status")
    if not isinstance(value, str) or value not in allowed:
        raise ProviderTransportError(provider, "invalid_response")
    return value


class StripeTransportAdapter:
    """Stripe test-mode transport for Checkout, refunds, and cancellation.

    A request is sent only when one of the explicit methods is called. This
    adapter is not registered with the billing application.
    """

    provider = "stripe"
    _base_url = "https://api.stripe.com"

    def __init__(self, secret_key, *, transport=None, timeout=8.0):
        if (
            not isinstance(secret_key, str)
            or not secret_key.startswith("sk_test_")
            or len(secret_key) < 16
            or len(secret_key) > 512
            or "\r" in secret_key
            or "\n" in secret_key
        ):
            raise ValueError("A Stripe test-mode secret key is required")
        if type(timeout) not in (int, float) or not 0.1 <= timeout <= 30:
            raise ValueError("Invalid provider timeout")
        self._secret_key = secret_key
        self._transport = transport or _HttpsTransport(self.provider, "api.stripe.com")
        self._timeout = float(timeout)

    def __repr__(self):
        return "StripeTransportAdapter(test_key=[redacted])"

    def _post_form(self, path, fields, idempotency_key):
        body = urlencode(fields).encode("ascii")
        if len(body) > 16 * 1024:
            raise ValueError("Provider request is too large")
        response = self._transport.request(
            "POST",
            self._base_url + path,
            {
                "Authorization": f"Bearer {self._secret_key}",
                "Content-Type": "application/x-www-form-urlencoded",
                "Idempotency-Key": idempotency_key,
                "Accept": "application/json",
            },
            body,
            self._timeout,
        )
        return _json_response(self.provider, response, expected_status=(200,))

    def create_checkout_session(
        self, *, checkout_id, amount_minor, currency, idempotency_key,
        description, success_url, cancel_url, recurring_interval=None,
    ):
        _validate_checkout(
            checkout_id, amount_minor, currency, idempotency_key, description,
        )
        if recurring_interval not in (None, "month", "year"):
            raise ValueError("Invalid recurring interval")
        fields = [
            ("mode", "subscription" if recurring_interval else "payment"),
            ("line_items[0][quantity]", "1"),
            ("line_items[0][price_data][currency]", currency.lower()),
            ("line_items[0][price_data][unit_amount]", str(amount_minor)),
            ("line_items[0][price_data][product_data][name]", description.strip()),
            ("client_reference_id", checkout_id),
            ("metadata[checkout_id]", checkout_id),
            ("success_url", _validate_https_return_url(success_url)),
            ("cancel_url", _validate_https_return_url(cancel_url)),
        ]
        if recurring_interval:
            fields.append((
                "line_items[0][price_data][recurring][interval]",
                recurring_interval,
            ))
            fields.append((
                "subscription_data[metadata][checkout_id]", checkout_id,
            ))
        payload = self._post_form(
            "/v1/checkout/sessions", fields, idempotency_key,
        )
        resource_id = _provider_id(self.provider, payload)
        url = payload.get("url")
        parsed = urlsplit(url) if isinstance(url, str) else None
        if (
            parsed is None or parsed.scheme != "https"
            or parsed.hostname != "checkout.stripe.com"
            or parsed.username is not None or parsed.password is not None
            or payload.get("client_reference_id") != checkout_id
        ):
            raise ProviderTransportError(self.provider, "invalid_response")
        status = _provider_status(self.provider, payload, {"open", "complete", "expired"})
        return CheckoutResult(self.provider, resource_id, status, url)

    def create_refund(
        self, *, payment_intent_id, idempotency_key, amount_minor=None,
        reason=None,
    ):
        if (
            not isinstance(payment_intent_id, str)
            or not _PROVIDER_ID.fullmatch(payment_intent_id)
            or not isinstance(idempotency_key, str)
            or not _IDEMPOTENCY.fullmatch(idempotency_key)
            or (amount_minor is not None and (
                type(amount_minor) is not int
                or not 1 <= amount_minor <= 1_000_000_000_000
            ))
            or (reason is not None and reason not in _REFUND_REASONS)
        ):
            raise ValueError("Invalid refund request")
        fields = [("payment_intent", payment_intent_id)]
        if amount_minor is not None:
            fields.append(("amount", str(amount_minor)))
        if reason is not None:
            fields.append(("reason", reason))
        payload = self._post_form("/v1/refunds", fields, idempotency_key)
        refunded_amount = payload.get("amount")
        if (
            payload.get("payment_intent") != payment_intent_id
            or type(refunded_amount) is not int
            or refunded_amount < 1
            or (amount_minor is not None and refunded_amount != amount_minor)
        ):
            raise ProviderTransportError(self.provider, "response_mismatch")
        return RefundResult(
            self.provider,
            _provider_id(self.provider, payload),
            _provider_status(self.provider, payload, {
                "pending", "requires_action", "succeeded", "failed", "canceled",
            }),
        )

    def cancel_subscription(
        self, *, subscription_id, idempotency_key, at_period_end=True,
    ):
        if (
            not isinstance(subscription_id, str)
            or not _PROVIDER_ID.fullmatch(subscription_id)
            or not isinstance(idempotency_key, str)
            or not _IDEMPOTENCY.fullmatch(idempotency_key)
            or type(at_period_end) is not bool
        ):
            raise ValueError("Invalid subscription cancellation request")
        payload = self._post_form(
            f"/v1/subscriptions/{subscription_id}",
            [("cancel_at_period_end", "true" if at_period_end else "false")],
            idempotency_key,
        )
        if (
            _provider_id(self.provider, payload) != subscription_id
            or payload.get("cancel_at_period_end") is not at_period_end
        ):
            raise ProviderTransportError(self.provider, "response_mismatch")
        return SubscriptionResult(
            self.provider,
            subscription_id,
            _provider_status(self.provider, payload, {
                "incomplete", "incomplete_expired", "trialing", "active",
                "past_due", "canceled", "unpaid", "paused",
            }),
            at_period_end,
        )


class RazorpayTransportAdapter:
    """Razorpay test-mode transport for Orders, refunds, and cancellation."""

    provider = "razorpay"
    _base_url = "https://api.razorpay.com"

    def __init__(self, key_id, key_secret, *, transport=None, timeout=8.0):
        if (
            not isinstance(key_id, str)
            or not key_id.startswith("rzp_test_")
            or not isinstance(key_secret, str)
            or not key_secret.startswith("rzp_test_")
            or len(key_id) > 256 or len(key_secret) > 512
            or any(c in key_id + key_secret for c in "\r\n")
        ):
            raise ValueError("Razorpay test-mode credentials are required")
        if type(timeout) not in (int, float) or not 0.1 <= timeout <= 30:
            raise ValueError("Invalid provider timeout")
        self._key_id = key_id
        self._key_secret = key_secret
        self._transport = transport or _HttpsTransport(self.provider, "api.razorpay.com")
        self._timeout = float(timeout)

    def __repr__(self):
        return "RazorpayTransportAdapter(test_credentials=[redacted])"

    def _post_json(self, path, payload):
        body = json.dumps(
            payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False,
        ).encode("ascii")
        if len(body) > 16 * 1024:
            raise ValueError("Provider request is too large")
        token = base64.b64encode(
            f"{self._key_id}:{self._key_secret}".encode("ascii"),
        ).decode("ascii")
        response = self._transport.request(
            "POST",
            self._base_url + path,
            {
                "Authorization": f"Basic {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            body,
            self._timeout,
        )
        return _json_response(self.provider, response, expected_status=(200, 201))

    def create_order(
        self, *, checkout_id, amount_minor, currency, idempotency_key,
        description,
    ):
        _validate_checkout(
            checkout_id, amount_minor, currency, idempotency_key, description,
        )
        # Razorpay's receipt is a stable reconciliation reference. The client
        # must persist idempotency before sending and must not auto-retry an
        # ambiguous timeout; no undocumented idempotency header is assumed.
        receipt = "nexai_" + hashlib.sha256(
            idempotency_key.encode("ascii"),
        ).hexdigest()[:32]
        payload = self._post_json("/v1/orders", {
            "amount": amount_minor,
            "currency": currency,
            "receipt": receipt,
            "notes": {
                "checkout_id": checkout_id,
                "idempotency_digest": receipt,
                "description": description.strip()[:200],
            },
        })
        resource_id = _provider_id(self.provider, payload)
        status = _provider_status(self.provider, payload, {
            "created", "attempted", "paid",
        })
        if (
            type(payload.get("amount")) is not int
            or payload.get("amount") != amount_minor
            or payload.get("currency") != currency
            or payload.get("receipt") != receipt
        ):
            raise ProviderTransportError(self.provider, "response_mismatch")
        return CheckoutResult(self.provider, resource_id, status)

    def create_subscription(
        self, *, checkout_id, plan_id, idempotency_key, description,
        total_count=12, quantity=1,
    ):
        if (
            not isinstance(checkout_id, str) or not _IDENTIFIER.fullmatch(checkout_id)
            or not isinstance(plan_id, str) or not _PROVIDER_ID.fullmatch(plan_id)
            or not isinstance(idempotency_key, str)
            or not _IDEMPOTENCY.fullmatch(idempotency_key)
            or not isinstance(description, str) or not description.strip()
            or len(description) > 500
            or type(total_count) is not int or not 1 <= total_count <= 600
            or type(quantity) is not int or not 1 <= quantity <= 1000
        ):
            raise ValueError("Invalid subscription request")
        request_digest = hashlib.sha256(
            idempotency_key.encode("ascii"),
        ).hexdigest()
        payload = self._post_json("/v1/subscriptions", {
            "plan_id": plan_id,
            "total_count": total_count,
            "quantity": quantity,
            "customer_notify": 0,
            "notes": {
                "checkout_id": checkout_id,
                "idempotency_digest": request_digest,
                "description": description.strip()[:200],
            },
        })
        notes = payload.get("notes")
        if (
            payload.get("plan_id") != plan_id
            or not isinstance(notes, dict)
            or notes.get("checkout_id") != checkout_id
        ):
            raise ProviderTransportError(self.provider, "response_mismatch")
        return CheckoutResult(
            self.provider,
            _provider_id(self.provider, payload),
            _provider_status(self.provider, payload, {
                "created", "authenticated", "active", "pending",
                "halted", "cancelled", "completed", "expired",
            }),
        )

    def create_refund(
        self, *, payment_id, amount_minor, idempotency_key,
    ):
        if (
            not isinstance(payment_id, str)
            or not _PROVIDER_ID.fullmatch(payment_id)
            or type(amount_minor) is not int
            or not 1 <= amount_minor <= 1_000_000_000_000
            or not isinstance(idempotency_key, str)
            or not _IDEMPOTENCY.fullmatch(idempotency_key)
        ):
            raise ValueError("Invalid refund request")
        note = "nexai_" + hashlib.sha256(
            idempotency_key.encode("ascii"),
        ).hexdigest()[:32]
        payload = self._post_json(
            f"/v1/payments/{payment_id}/refund",
            {"amount": amount_minor, "notes": {"idempotency_digest": note}},
        )
        if (
            payload.get("payment_id") != payment_id
            or payload.get("amount") != amount_minor
        ):
            raise ProviderTransportError(self.provider, "response_mismatch")
        return RefundResult(
            self.provider,
            _provider_id(self.provider, payload),
            _provider_status(self.provider, payload, {
                "pending", "processed", "failed",
            }),
        )

    def cancel_subscription(
        self, *, subscription_id, idempotency_key, at_period_end=True,
    ):
        if (
            not isinstance(subscription_id, str)
            or not _PROVIDER_ID.fullmatch(subscription_id)
            or not isinstance(idempotency_key, str)
            or not _IDEMPOTENCY.fullmatch(idempotency_key)
            or type(at_period_end) is not bool
        ):
            raise ValueError("Invalid subscription cancellation request")
        payload = self._post_json(
            f"/v1/subscriptions/{subscription_id}/cancel",
            {"cancel_at_cycle_end": at_period_end},
        )
        if (
            _provider_id(self.provider, payload) != subscription_id
            or (
                "cancel_at_cycle_end" in payload
                and payload["cancel_at_cycle_end"] is not at_period_end
            )
        ):
            raise ProviderTransportError(self.provider, "response_mismatch")
        return SubscriptionResult(
            self.provider,
            subscription_id,
            _provider_status(self.provider, payload, {
                "created", "authenticated", "active", "pending",
                "halted", "cancelled", "completed", "expired",
            }),
            at_period_end,
        )
