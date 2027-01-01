"""Provider-independent billing orchestration backed by a no-network simulator.

The application may exercise provider request construction in development, but
this gateway never opens a socket and never exposes a hosted checkout URL.
"""

from __future__ import annotations

import hashlib
import json
from urllib.parse import parse_qs, urlsplit

from payment_adapters import (
    RazorpaySyntheticAdapter,
    StripeSyntheticAdapter,
    WebhookVerificationError,
)
from payment_transports import (
    RazorpayTransportAdapter,
    StripeTransportAdapter,
    TransportResponse,
)


_SYNTHETIC_STRIPE_KEY = "sk_test_nexai_local_simulation_only"
_SYNTHETIC_RAZORPAY_KEY_ID = "rzp_test_nexai_local_simulation"
_SYNTHETIC_RAZORPAY_KEY_SECRET = "rzp_test_nexai_local_secret"


class SyntheticTransport:
    """Deterministic provider-shaped responses; it has no network capability."""

    _HOSTS = {
        "stripe": "api.stripe.com",
        "razorpay": "api.razorpay.com",
    }

    def __init__(self, provider: str):
        if provider not in self._HOSTS:
            raise ValueError("Unsupported synthetic payment provider")
        self.provider = provider
        self.requests: list[tuple[str, str]] = []

    @staticmethod
    def _id(prefix: str, value: str) -> str:
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]
        return f"{prefix}_{digest}"

    @staticmethod
    def _json(status: int, data: dict) -> TransportResponse:
        return TransportResponse(
            status,
            json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8"),
        )

    def request(self, method, url, headers, body, timeout):
        parsed = urlsplit(url)
        expected_host = self._HOSTS[self.provider]
        if (
            method != "POST" or parsed.scheme != "https"
            or parsed.hostname != expected_host or parsed.port not in (None, 443)
            or parsed.username is not None or parsed.password is not None
            or parsed.fragment or not isinstance(body, bytes)
        ):
            raise ValueError("Unsupported synthetic provider request")

        # Keep no authorization header, request body, or payment details after
        # constructing the fixed local response.
        self.requests.append((method, parsed.path))

        if self.provider == "stripe":
            fields = parse_qs(body.decode("ascii"), strict_parsing=True)
            if parsed.path == "/v1/checkout/sessions":
                checkout_id = fields.get("client_reference_id", [None])[0]
                if not checkout_id:
                    raise ValueError("Invalid synthetic checkout request")
                session_id = self._id("cs_test_nexai", checkout_id)
                return self._json(200, {
                    "id": session_id,
                    "status": "open",
                    "url": f"https://checkout.stripe.com/c/pay/{session_id}",
                    "client_reference_id": checkout_id,
                })
            if parsed.path == "/v1/refunds":
                payment_id = fields.get("payment_intent", [None])[0]
                amount = fields.get("amount", [None])[0]
                if not payment_id or not amount or not amount.isdecimal():
                    raise ValueError("Invalid synthetic refund request")
                refund_id = self._id("re_test_nexai", headers["Idempotency-Key"])
                return self._json(200, {
                    "id": refund_id,
                    "status": "pending",
                    "payment_intent": payment_id,
                    "amount": int(amount),
                })
            if parsed.path.startswith("/v1/subscriptions/"):
                subscription_id = parsed.path.rsplit("/", 1)[-1]
                end_of_period = fields.get("cancel_at_period_end", ["false"])[0] == "true"
                return self._json(200, {
                    "id": subscription_id,
                    "status": "active",
                    "cancel_at_period_end": end_of_period,
                })
            raise ValueError("Unsupported synthetic Stripe operation")

        payload = json.loads(body.decode("ascii"))
        if parsed.path == "/v1/orders":
            receipt = payload.get("receipt")
            if not isinstance(receipt, str):
                raise ValueError("Invalid synthetic order request")
            return self._json(201, {
                "id": self._id("order_nexai", receipt),
                "status": "created",
                "amount": payload.get("amount"),
                "currency": payload.get("currency"),
                "receipt": receipt,
            })
        if parsed.path == "/v1/subscriptions":
            notes = payload.get("notes")
            if not isinstance(notes, dict) or not isinstance(notes.get("checkout_id"), str):
                raise ValueError("Invalid synthetic subscription request")
            return self._json(201, {
                "id": self._id("sub_nexai", notes["checkout_id"]),
                "status": "created",
                "plan_id": payload.get("plan_id"),
                "quantity": payload.get("quantity"),
                "notes": notes,
            })
        if parsed.path.endswith("/cancel"):
            subscription_id = parsed.path.split("/")[-2]
            return self._json(200, {
                "id": subscription_id,
                "status": "active",
                "cancel_at_cycle_end": bool(payload.get("cancel_at_cycle_end")),
            })
        if parsed.path.endswith("/refund"):
            payment_id = parsed.path.split("/")[-2]
            amount = payload.get("amount")
            if type(amount) is not int:
                raise ValueError("Invalid synthetic refund request")
            return self._json(200, {
                "id": self._id("rfnd_nexai", json.dumps(payload, sort_keys=True)),
                "status": "pending",
                "payment_id": payment_id,
                "amount": amount,
            })
        raise ValueError("Unsupported synthetic Razorpay operation")


class SyntheticPaymentOrchestrator:
    """Use the existing provider clients without ever using their HTTPS default."""

    def __init__(self):
        self._transports = {
            "stripe": SyntheticTransport("stripe"),
            "razorpay": SyntheticTransport("razorpay"),
        }

    def _client(self, provider):
        transport = self._transports.get(provider)
        if transport is None:
            raise ValueError("Unsupported synthetic payment provider")
        if provider == "stripe":
            return StripeTransportAdapter(
                _SYNTHETIC_STRIPE_KEY, transport=transport,
            )
        return RazorpayTransportAdapter(
            _SYNTHETIC_RAZORPAY_KEY_ID,
            _SYNTHETIC_RAZORPAY_KEY_SECRET,
            transport=transport,
        )

    def create_checkout(
        self, provider, *, checkout_id, amount_minor, currency, idempotency_key,
        description, origin, billing_interval, provider_plan_id=None,
    ):
        origin_parts = urlsplit(origin)
        if (
            origin_parts.scheme != "https" or not origin_parts.hostname
            or origin_parts.username is not None or origin_parts.password is not None
            or origin_parts.path or origin_parts.query or origin_parts.fragment
        ):
            raise ValueError("Invalid synthetic checkout origin")
        base = f"{origin_parts.scheme}://{origin_parts.netloc}"
        client = self._client(provider)
        if provider == "stripe":
            result = client.create_checkout_session(
                checkout_id=checkout_id,
                amount_minor=amount_minor,
                currency=currency,
                idempotency_key=idempotency_key,
                description=description,
                success_url=f"{base}/billing",
                cancel_url=f"{base}/billing",
                recurring_interval=(
                    billing_interval if billing_interval in {"month", "year"} else None
                ),
            )
        elif billing_interval in {"month", "year"}:
            if not isinstance(provider_plan_id, str) or not provider_plan_id:
                raise ValueError("Synthetic Razorpay recurring checkout needs a plan")
            result = client.create_subscription(
                checkout_id=checkout_id,
                plan_id=provider_plan_id,
                idempotency_key=idempotency_key,
                description=description,
            )
        else:
            result = client.create_order(
                checkout_id=checkout_id,
                amount_minor=amount_minor,
                currency=currency,
                idempotency_key=idempotency_key,
                description=description,
            )

        # The simulator intentionally never presents a provider-hosted URL to
        # a browser. The resource id is safe for synthetic correlation only.
        return {
            "provider": provider,
            "resource_id": result.resource_id,
            "status": result.status,
            "checkout_url": None,
        }

    def create_refund(
        self, provider, *, payment_id, amount_minor, idempotency_key,
    ):
        client = self._client(provider)
        if provider == "stripe":
            result = client.create_refund(
                payment_intent_id=payment_id,
                amount_minor=amount_minor,
                idempotency_key=idempotency_key,
            )
        else:
            result = client.create_refund(
                payment_id=payment_id,
                amount_minor=amount_minor,
                idempotency_key=idempotency_key,
            )
        return {"provider": provider, "resource_id": result.resource_id, "status": result.status}

    def cancel_subscription(
        self, provider, *, subscription_id, idempotency_key, at_period_end=True,
    ):
        result = self._client(provider).cancel_subscription(
            subscription_id=subscription_id,
            idempotency_key=idempotency_key,
            at_period_end=at_period_end,
        )
        return {
            "provider": provider,
            "resource_id": result.resource_id,
            "status": result.status,
            "cancel_at_period_end": result.cancel_at_period_end,
        }

    def verify_webhook(self, provider, raw_body, signature, *, event_id=None, secret):
        if provider == "stripe":
            return StripeSyntheticAdapter(secret).verify_webhook(raw_body, signature)
        if provider == "razorpay":
            if not isinstance(event_id, str) or not event_id:
                raise WebhookVerificationError("invalid_webhook")
            return RazorpaySyntheticAdapter(secret).verify_webhook(
                raw_body, signature, event_id,
            )
        raise WebhookVerificationError("unsupported_provider")

    @staticmethod
    def normalize_event(provider, event):
        """Normalize only explicit provider event shapes to internal events."""
        if provider == "stripe":
            obj = event.data.get("object")
            if not isinstance(obj, dict):
                raise WebhookVerificationError("invalid_webhook")
            event_type = event.event_type
            if event_type.startswith("checkout.session."):
                metadata = obj.get("metadata")
                checkout_id = obj.get("client_reference_id")
                if not checkout_id and isinstance(metadata, dict):
                    checkout_id = metadata.get("checkout_id")
                if not isinstance(checkout_id, str):
                    raise WebhookVerificationError("invalid_webhook")
                if event_type in {
                    "checkout.session.completed",
                    "checkout.session.async_payment_succeeded",
                }:
                    if obj.get("mode") == "subscription":
                        subscription_id = obj.get("subscription")
                        if not isinstance(subscription_id, str):
                            raise WebhookVerificationError("invalid_webhook")
                        return "subscription.checkout_completed", {
                            "checkout_id": checkout_id,
                            "subscription_id": subscription_id,
                            "provider_session_id": obj.get("id"),
                        }
                    if obj.get("payment_status") != "paid":
                        return None, None
                    payment_id = obj.get("payment_intent")
                    amount = obj.get("amount_total")
                    currency = obj.get("currency")
                    data = {
                        "checkout_id": checkout_id,
                        "payment_id": payment_id,
                        "amount_minor": amount,
                        "currency": currency.upper() if isinstance(currency, str) else currency,
                        "provider_session_id": obj.get("id"),
                    }
                    return "checkout.completed", data
                if event_type == "checkout.session.expired":
                    return "checkout.expired", {
                        "checkout_id": checkout_id,
                        "provider_session_id": obj.get("id"),
                    }
                if event_type == "checkout.session.async_payment_failed":
                    return "checkout.failed", {
                        "checkout_id": checkout_id,
                        "provider_session_id": obj.get("id"),
                    }
                return None, None
            if event_type in {"invoice.paid", "invoice.payment_failed"}:
                subscription_id = obj.get("subscription")
                payment_id = obj.get("payment_intent") or obj.get("id")
                amount = obj.get("amount_paid") if event_type == "invoice.paid" else obj.get("amount_due")
                currency = obj.get("currency")
                data = {
                    "subscription_id": subscription_id,
                    "payment_id": payment_id,
                    "amount_minor": amount,
                    "currency": currency.upper() if isinstance(currency, str) else currency,
                }
                metadata = obj.get("subscription_details")
                metadata = metadata.get("metadata") if isinstance(metadata, dict) else None
                if not isinstance(metadata, dict):
                    metadata = obj.get("metadata")
                if isinstance(metadata, dict) and isinstance(metadata.get("checkout_id"), str):
                    data["checkout_id"] = metadata["checkout_id"]
                return (
                    "invoice.paid" if event_type == "invoice.paid" else "invoice.failed",
                    data,
                )
            if event_type in {"refund.updated", "refund.created"}:
                if obj.get("status") not in {"succeeded", "failed"}:
                    return None, None
                payment_id = obj.get("payment_intent")
                return (
                    "refund.processed" if obj["status"] == "succeeded" else "refund.failed",
                    {
                        "payment_id": payment_id,
                        "refund_id": obj.get("id"),
                        "amount_minor": obj.get("amount"),
                    },
                )
            if event_type == "customer.subscription.deleted":
                return "subscription.cancelled", {"subscription_id": obj.get("id")}
            return None, None

        if provider == "razorpay":
            data = event.data
            if not isinstance(data, dict):
                raise WebhookVerificationError("invalid_webhook")
            if event.event_type == "subscription.activated":
                container = data.get("subscription")
                subscription = container.get("entity") if isinstance(container, dict) else None
                notes = subscription.get("notes") if isinstance(subscription, dict) else None
                checkout_id = notes.get("checkout_id") if isinstance(notes, dict) else None
                if (
                    not isinstance(subscription, dict)
                    or not isinstance(subscription.get("id"), str)
                    or not isinstance(checkout_id, str)
                ):
                    raise WebhookVerificationError("invalid_webhook")
                return "subscription.checkout_completed", {
                    "checkout_id": checkout_id,
                    "subscription_id": subscription["id"],
                    "provider_session_id": subscription["id"],
                }
            if event.event_type in {"payment.captured", "order.paid", "payment.failed"}:
                container = data.get("payment")
                entity = container.get("entity") if isinstance(container, dict) else None
                if not isinstance(entity, dict):
                    raise WebhookVerificationError("invalid_webhook")
                subscription_id = entity.get("subscription_id")
                notes = entity.get("notes")
                checkout_id = notes.get("checkout_id") if isinstance(notes, dict) else None
                currency = entity.get("currency")
                common = {
                    "payment_id": entity.get("id"),
                    "amount_minor": entity.get("amount"),
                    "currency": currency.upper() if isinstance(currency, str) else currency,
                }
                if event.event_type == "payment.failed":
                    if not isinstance(checkout_id, str):
                        return None, None
                    return "checkout.failed", {
                        "checkout_id": checkout_id,
                        "provider_session_id": entity.get("order_id"),
                    }
                if isinstance(subscription_id, str):
                    return "invoice.paid", {"subscription_id": subscription_id, **common}
                if not isinstance(checkout_id, str):
                    raise WebhookVerificationError("invalid_webhook")
                return "checkout.completed", {
                    "checkout_id": checkout_id,
                    "provider_session_id": entity.get("order_id"),
                    **common,
                }
            if event.event_type == "subscription.charged":
                payment_container = data.get("payment")
                payment = payment_container.get("entity") if isinstance(payment_container, dict) else None
                subscription_container = data.get("subscription")
                subscription = (
                    subscription_container.get("entity")
                    if isinstance(subscription_container, dict) else None
                )
                if not isinstance(payment, dict) or not isinstance(subscription, dict):
                    raise WebhookVerificationError("invalid_webhook")
                currency = payment.get("currency")
                return "invoice.paid", {
                    "subscription_id": subscription.get("id"),
                    "payment_id": payment.get("id"),
                    "amount_minor": payment.get("amount"),
                    "currency": currency.upper() if isinstance(currency, str) else currency,
                }
            if event.event_type in {"refund.processed", "refund.failed"}:
                container = data.get("refund")
                refund = container.get("entity") if isinstance(container, dict) else None
                if not isinstance(refund, dict):
                    raise WebhookVerificationError("invalid_webhook")
                return event.event_type, {
                    "payment_id": refund.get("payment_id"),
                    "refund_id": refund.get("id"),
                    "amount_minor": refund.get("amount"),
                }
            if event.event_type == "subscription.cancelled":
                container = data.get("subscription")
                subscription = container.get("entity") if isinstance(container, dict) else None
                if not isinstance(subscription, dict):
                    raise WebhookVerificationError("invalid_webhook")
                return "subscription.cancelled", {"subscription_id": subscription.get("id")}
            return None, None

        raise WebhookVerificationError("unsupported_provider")
