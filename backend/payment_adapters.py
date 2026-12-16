"""Synthetic-only payment protocol helpers. This module never performs I/O."""

from dataclasses import dataclass
import hashlib
import hmac
import json
import re
import time
import uuid


MAX_WEBHOOK_BYTES = 1024 * 1024
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")


class WebhookVerificationError(ValueError):
    """Fixed error for invalid synthetic provider webhook fixtures."""


class IntentConflictError(ValueError):
    """An idempotency key was reused with different request content."""


@dataclass(frozen=True)
class ProviderEvent:
    provider: str
    event_id: str
    event_type: str
    data: dict
    payload_sha256: str


def _decode_event(raw_body, event_id, event_type, data, provider):
    if (
        not isinstance(raw_body, bytes) or not raw_body
        or len(raw_body) > MAX_WEBHOOK_BYTES
        or not isinstance(event_id, str) or not _IDENTIFIER.fullmatch(event_id)
        or not isinstance(event_type, str) or not _IDENTIFIER.fullmatch(event_type)
        or not isinstance(data, dict)
    ):
        raise WebhookVerificationError("invalid_webhook")
    return ProviderEvent(
        provider=provider,
        event_id=event_id,
        event_type=event_type,
        data=data,
        payload_sha256=hashlib.sha256(raw_body).hexdigest(),
    )


def _json_object(raw_body):
    def reject_constant(_value):
        raise ValueError("Invalid JSON constant")

    try:
        payload = json.loads(
            raw_body.decode("utf-8"),
            parse_constant=reject_constant,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise WebhookVerificationError("invalid_webhook") from None
    if not isinstance(payload, dict):
        raise WebhookVerificationError("invalid_webhook")
    return payload


class StripeSyntheticAdapter:
    """Verify Stripe-compatible synthetic fixture signatures; never calls Stripe."""

    provider = "stripe"

    def __init__(self, webhook_secret, *, clock=time.time, tolerance_seconds=300):
        if not isinstance(webhook_secret, str) or len(webhook_secret.encode()) < 16:
            raise ValueError("A synthetic webhook secret must contain at least 16 bytes")
        if type(tolerance_seconds) is not int or not 1 <= tolerance_seconds <= 3600:
            raise ValueError("Invalid webhook tolerance")
        self._secret = webhook_secret.encode("utf-8")
        self._clock = clock
        self._tolerance = tolerance_seconds

    def verify_webhook(self, raw_body, signature_header):
        if (
            not isinstance(raw_body, bytes) or not raw_body
            or len(raw_body) > MAX_WEBHOOK_BYTES
            or not isinstance(signature_header, str) or len(signature_header) > 1024
        ):
            raise WebhookVerificationError("invalid_signature")
        fields = {}
        for part in signature_header.split(","):
            key, separator, value = part.partition("=")
            if not separator or key not in {"t", "v1"} or not value:
                raise WebhookVerificationError("invalid_signature")
            fields.setdefault(key, []).append(value)
        timestamps = fields.get("t", [])
        signatures = fields.get("v1", [])
        if len(timestamps) != 1 or not signatures:
            raise WebhookVerificationError("invalid_signature")
        try:
            timestamp = int(timestamps[0])
        except ValueError:
            raise WebhookVerificationError("invalid_signature") from None
        now = int(self._clock())
        if abs(now - timestamp) > self._tolerance:
            raise WebhookVerificationError("stale_signature")

        signed = str(timestamp).encode("ascii") + b"." + raw_body
        expected = hmac.new(self._secret, signed, hashlib.sha256).hexdigest()
        valid = False
        for signature in signatures:
            if not re.fullmatch(r"[0-9a-fA-F]{64}", signature):
                continue
            valid = hmac.compare_digest(expected, signature.lower()) or valid
        if not valid:
            raise WebhookVerificationError("invalid_signature")

        payload = _json_object(raw_body)
        return _decode_event(
            raw_body, payload.get("id"), payload.get("type"),
            payload.get("data"), self.provider,
        )


class RazorpaySyntheticAdapter:
    """Verify Razorpay-compatible synthetic fixtures; never calls Razorpay."""

    provider = "razorpay"

    def __init__(self, webhook_secret):
        if not isinstance(webhook_secret, str) or len(webhook_secret.encode()) < 16:
            raise ValueError("A synthetic webhook secret must contain at least 16 bytes")
        self._secret = webhook_secret.encode("utf-8")

    def verify_webhook(self, raw_body, signature_header, event_id):
        if (
            not isinstance(raw_body, bytes) or not raw_body
            or len(raw_body) > MAX_WEBHOOK_BYTES
            or not isinstance(signature_header, str)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", signature_header)
        ):
            raise WebhookVerificationError("invalid_signature")
        expected = hmac.new(self._secret, raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature_header.lower()):
            raise WebhookVerificationError("invalid_signature")
        payload = _json_object(raw_body)
        event_type = payload.get("event")
        data = payload.get("payload")
        return _decode_event(raw_body, event_id, event_type, data, self.provider)


def create_checkout_intent(
    provider, *, checkout_id, amount_minor, currency, idempotency_key,
):
    """Describe a local synthetic request without a URL, secret, or network call."""
    if provider not in {"stripe", "razorpay"}:
        raise ValueError("Unsupported synthetic payment provider")
    if (
        not isinstance(checkout_id, str) or not _IDENTIFIER.fullmatch(checkout_id)
        or type(amount_minor) is not int or not 1 <= amount_minor <= 1_000_000_000_000
        or not isinstance(currency, str) or not _CURRENCY.fullmatch(currency)
        or not isinstance(idempotency_key, str)
        or not _IDENTIFIER.fullmatch(idempotency_key)
    ):
        raise ValueError("Invalid synthetic checkout data")
    return {
        "provider": provider,
        "operation": "checkout",
        "checkout_id": checkout_id,
        "amount_minor": amount_minor,
        "currency": currency,
        "idempotency_key": idempotency_key,
        "state": "not_submitted",
        "network_request_sent": False,
    }


def record_synthetic_intent(conn, owner_id, intent):
    """Persist only the canonical digest of a synthetic intent, never its payload."""
    if not conn.in_transaction:
        raise RuntimeError("Synthetic provider intents require an active transaction")
    if (
        not isinstance(owner_id, str) or not owner_id
        or not isinstance(intent, dict)
        or not isinstance(intent.get("provider"), str)
        or intent["provider"] not in {"stripe", "razorpay"}
        or not isinstance(intent.get("operation"), str)
        or intent["operation"] not in {"checkout", "refund", "subscription_cancel"}
        or intent.get("state") != "not_submitted"
        or intent.get("network_request_sent") is not False
    ):
        raise ValueError("Invalid synthetic provider intent")
    body = json.dumps(
        intent, ensure_ascii=False, separators=(",", ":"),
        sort_keys=True, allow_nan=False,
    ).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    key = intent.get("idempotency_key")
    if not isinstance(key, str) or not _IDENTIFIER.fullmatch(key):
        raise ValueError("Invalid synthetic idempotency key")
    existing = conn.execute("""
        SELECT id,request_sha256 FROM billing_synthetic_provider_intents
        WHERE owner_id=? AND provider=? AND operation=? AND idempotency_key=?
    """, (owner_id, intent["provider"], intent["operation"], key)).fetchone()
    if existing:
        if existing["request_sha256"] != digest:
            raise IntentConflictError("Synthetic provider idempotency conflict")
        return existing["id"], False

    intent_id = uuid.uuid4().hex
    conn.execute("""
        INSERT INTO billing_synthetic_provider_intents(
            id,owner_id,provider,operation,idempotency_key,request_sha256
        ) VALUES(?,?,?,?,?,?)
    """, (intent_id, owner_id, intent["provider"], intent["operation"], key, digest))
    return intent_id, True
