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
    plan_id=None, billing_interval=None,
):
    """Describe a local synthetic request without a URL, secret, or network call."""
    if not isinstance(provider, str) or provider not in {"stripe", "razorpay"}:
        raise ValueError("Unsupported synthetic payment provider")
    if (
        not isinstance(checkout_id, str) or not _IDENTIFIER.fullmatch(checkout_id)
        or type(amount_minor) is not int or not 1 <= amount_minor <= 1_000_000_000_000
        or not isinstance(currency, str) or not _CURRENCY.fullmatch(currency)
        or not isinstance(idempotency_key, str)
        or not _IDENTIFIER.fullmatch(idempotency_key)
        or (plan_id is not None and (
            not isinstance(plan_id, str) or not _IDENTIFIER.fullmatch(plan_id)
        ))
        or (billing_interval is not None and (
            not isinstance(billing_interval, str)
            or billing_interval not in {"month", "year", "once"}
        ))
    ):
        raise ValueError("Invalid synthetic checkout data")
    intent = {
        "provider": provider,
        "operation": "checkout",
        "checkout_id": checkout_id,
        "amount_minor": amount_minor,
        "currency": currency,
        "idempotency_key": idempotency_key,
        "state": "not_submitted",
        "network_request_sent": False,
    }
    if plan_id is not None:
        intent["plan_id"] = plan_id
    if billing_interval is not None:
        intent["billing_interval"] = billing_interval
    return intent


def create_synthetic_operation_intent(
    provider, operation, *, idempotency_key, **fields,
):
    """Build a digest-only, no-network intent for a supported provider action."""
    if not isinstance(provider, str) or provider not in {"stripe", "razorpay"}:
        raise ValueError("Unsupported synthetic payment provider")
    if operation not in {"refund", "subscription_cancel"}:
        raise ValueError("Unsupported synthetic payment operation")
    if not isinstance(idempotency_key, str) or not _IDENTIFIER.fullmatch(idempotency_key):
        raise ValueError("Invalid synthetic idempotency key")
    if not fields or any(not isinstance(key, str) for key in fields):
        raise ValueError("Invalid synthetic payment operation")
    intent = {
        "provider": provider,
        "operation": operation,
        "idempotency_key": idempotency_key,
        "state": "not_submitted",
        "network_request_sent": False,
        **fields,
    }
    if any(
        value is None or isinstance(value, (dict, list, float))
        or (isinstance(value, str) and len(value) > 200)
        or (type(value) is int and not 0 <= value <= 1_000_000_000_000)
        for value in fields.values()
    ):
        raise ValueError("Invalid synthetic payment operation")
    return intent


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


def append_provider_operation_event(
    conn, owner_id, *, provider, operation, local_resource_id,
    idempotency_key, status, source, event_type, intent=None,
    provider_resource_id=None, provider_event_id=None, payload_sha256=None,
):
    """Append one digest-only provider operation transition in the caller's transaction."""
    if not conn.in_transaction:
        raise RuntimeError("Provider operation events require an active transaction")
    if (
        not isinstance(owner_id, str) or not owner_id
        or not isinstance(provider, str) or provider not in {"stripe", "razorpay"}
        or not isinstance(operation, str)
        or operation not in {"checkout", "refund", "subscription_cancel"}
        or not isinstance(local_resource_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", local_resource_id)
        or not isinstance(idempotency_key, str)
        or not _IDENTIFIER.fullmatch(idempotency_key)
        or not isinstance(status, str)
        or status not in {"prepared", "pending", "succeeded", "failed", "cancelled", "unknown"}
        or not isinstance(source, str)
        or source not in {"application", "synthetic_transport", "verified_webhook", "reconciliation"}
        or not isinstance(event_type, str) or not 1 <= len(event_type) <= 100
    ):
        raise ValueError("Invalid provider operation event")
    if provider_resource_id is not None and (
        not isinstance(provider_resource_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_]{1,128}", provider_resource_id)
    ):
        raise ValueError("Invalid provider resource identifier")
    if provider_event_id is not None and (
        not isinstance(provider_event_id, str)
        or not _IDENTIFIER.fullmatch(provider_event_id)
    ):
        raise ValueError("Invalid provider event identifier")
    if payload_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", payload_sha256):
        raise ValueError("Invalid provider payload digest")
    if (provider_event_id is None) != (payload_sha256 is None):
        raise ValueError("Provider event identifiers require a payload digest")
    if (source == "verified_webhook") != (provider_event_id is not None):
        raise ValueError("Verified webhook events require provider event evidence")

    resource_columns = {
        "checkout": ("checkout_id", local_resource_id),
        "refund": ("refund_id", local_resource_id),
        "subscription_cancel": ("subscription_id", local_resource_id),
    }
    ref_column, _ = resource_columns[operation]
    idempotency_digest = hashlib.sha256(idempotency_key.encode("ascii")).hexdigest()
    if intent is not None:
        if (
            not isinstance(intent, dict)
            or intent.get("provider") != provider
            or intent.get("operation") != operation
            or intent.get("idempotency_key") != idempotency_key
            or intent.get("state") != "not_submitted"
            or intent.get("network_request_sent") is not False
        ):
            raise ValueError("Provider operation intent does not match its event")
        canonical = json.dumps(
            intent, ensure_ascii=False, separators=(",", ":"),
            sort_keys=True, allow_nan=False,
        ).encode("utf-8")
        request_sha256 = hashlib.sha256(canonical).hexdigest()
    else:
        previous = conn.execute("""
            SELECT request_sha256 FROM billing_provider_operation_events
            WHERE owner_id=? AND provider=? AND operation=?
              AND idempotency_key_sha256=?
            ORDER BY sequence DESC LIMIT 1
        """, (owner_id, provider, operation, idempotency_digest)).fetchone()
        if not previous:
            raise ValueError("Provider operation has no prepared intent")
        request_sha256 = previous["request_sha256"]

    if provider_event_id is not None:
        existing_event = conn.execute("""
            SELECT id,owner_id,operation,idempotency_key_sha256,payload_sha256
            FROM billing_provider_operation_events
            WHERE provider=? AND provider_event_id=?
        """, (provider, provider_event_id)).fetchone()
        if existing_event:
            if (
                existing_event["owner_id"] != owner_id
                or existing_event["operation"] != operation
                or existing_event["idempotency_key_sha256"] != idempotency_digest
                or existing_event["payload_sha256"] != payload_sha256
            ):
                raise IntentConflictError("Provider event identifier conflict")
            return existing_event["id"], False

    last = conn.execute("""
        SELECT id,sequence,status,request_sha256,checkout_id,subscription_id,refund_id,
               provider_resource_id,provider_event_id,payload_sha256
        FROM billing_provider_operation_events
        WHERE owner_id=? AND provider=? AND operation=?
          AND idempotency_key_sha256=?
        ORDER BY sequence DESC LIMIT 1
    """, (owner_id, provider, operation, idempotency_digest)).fetchone()
    if last and provider_resource_id is None:
        provider_resource_id = last["provider_resource_id"]
    resource_ids = {
        "checkout_id": local_resource_id if ref_column == "checkout_id" else None,
        "subscription_id": local_resource_id if ref_column == "subscription_id" else None,
        "refund_id": local_resource_id if ref_column == "refund_id" else None,
    }
    if last:
        if (
            last["request_sha256"] != request_sha256
            or any(last[key] != resource_ids[key] for key in resource_ids)
        ):
            raise IntentConflictError("Provider operation idempotency conflict")
        if (
            last["status"] in {"succeeded", "failed", "cancelled"}
            and status in {"prepared", "pending", "unknown"}
        ):
            # Late nonterminal notifications never regress a finished operation;
            # their signed payloads are still retained in the webhook ledger.
            return last["id"], False
        # An idempotent request may observe the same terminal or pending result
        # more than once. Do not manufacture an invalid second state transition.
        if last["status"] == status:
            if last["provider_resource_id"] != provider_resource_id and status != "pending":
                raise IntentConflictError("Provider operation result conflict")
            if status != "pending" or (
                last["provider_resource_id"] == provider_resource_id
                and provider_event_id is None
            ):
                return last["id"], False
        if last["status"] in {"succeeded", "failed", "cancelled"}:
            raise IntentConflictError("Provider operation is already terminal")
        sequence = last["sequence"] + 1
    else:
        if intent is None or status != "prepared":
            raise ValueError("Provider operation must start with its prepared intent")
        sequence = 1

    event_row_id = uuid.uuid4().hex
    conn.execute(f"""
        INSERT INTO billing_provider_operation_events(
            id,owner_id,provider,operation,checkout_id,subscription_id,refund_id,
            sequence,idempotency_key_sha256,request_sha256,status,source,event_type,
            provider_resource_id,provider_event_id,payload_sha256,network_attempts
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)
    """, (
        event_row_id, owner_id, provider, operation,
        resource_ids["checkout_id"], resource_ids["subscription_id"], resource_ids["refund_id"],
        sequence, idempotency_digest, request_sha256, status, source, event_type,
        provider_resource_id, provider_event_id, payload_sha256,
    ))
    return event_row_id, True
