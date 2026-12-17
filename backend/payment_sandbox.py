"""Explicit test-credential checkout probe, separate from application billing.

The application remains configured with billing disabled. This utility only
creates Stripe test-mode Checkout Sessions or Razorpay test-mode Orders, never
completes a payment, and requires both test credentials and --confirm-network.
"""

import argparse
import os
import secrets
from urllib.parse import urlsplit

from payment_transports import RazorpayTransportAdapter, StripeTransportAdapter


def create_test_checkout(
    provider, *, amount_minor, currency, description, confirmed=False,
    env=None, transport=None,
):
    env = os.environ if env is None else env
    if not confirmed:
        raise ValueError("Explicit network confirmation is required")
    if (env.get("NEX_ENV", "").strip().lower() not in {"development", "testing", "staging"}
            or env.get("NEX_BILLING_PROVIDER", "disabled").strip().lower() != "disabled"
            or env.get("NEX_BILLING_LIVE_ENABLED", "false").strip().lower() != "false"
            or env.get("NEX_SANDBOX_PAYMENTS_ENABLED", "").strip().lower() != "true"):
        raise ValueError("Sandbox checkout requires non-production mode and disabled application billing")

    origin = env.get("NEX_PUBLIC_ORIGIN", "")
    try:
        parsed = urlsplit(origin)
        port = parsed.port
    except ValueError:
        raise ValueError("A valid HTTPS public origin is required") from None
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment or port == 0
            or origin != f"https://{parsed.netloc}"):
        raise ValueError("A valid HTTPS public origin is required")

    checkout_id = "sandbox_" + secrets.token_hex(16)
    idempotency_key = "sandbox_" + secrets.token_hex(24)
    if provider == "stripe":
        key = env.get("NEX_STRIPE_TEST_SECRET_KEY", "")
        adapter = StripeTransportAdapter(key, transport=transport)
        return adapter.create_checkout_session(
            checkout_id=checkout_id,
            amount_minor=amount_minor,
            currency=currency,
            idempotency_key=idempotency_key,
            description=description,
            success_url=origin + "/billing/sandbox-success",
            cancel_url=origin + "/billing/sandbox-cancel",
        )
    if provider == "razorpay":
        adapter = RazorpayTransportAdapter(
            env.get("NEX_RAZORPAY_TEST_KEY_ID", ""),
            env.get("NEX_RAZORPAY_TEST_KEY_SECRET", ""),
            transport=transport,
        )
        return adapter.create_order(
            checkout_id=checkout_id,
            amount_minor=amount_minor,
            currency=currency,
            idempotency_key=idempotency_key,
            description=description,
        )
    raise ValueError("Choose Stripe or Razorpay")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Create a sandbox checkout artifact only; this utility never completes a payment."
    )
    parser.add_argument("--provider", choices=("stripe", "razorpay"), required=True)
    parser.add_argument("--amount-minor", type=int, required=True)
    parser.add_argument("--currency", default="USD")
    parser.add_argument("--description", default="NEX AI synthetic sandbox test")
    parser.add_argument(
        "--confirm-network", action="store_true", required=True,
        help="authorize one request to the provider's fixed HTTPS API using test-mode credentials",
    )
    args = parser.parse_args(argv)
    try:
        result = create_test_checkout(
            args.provider,
            amount_minor=args.amount_minor,
            currency=args.currency,
            description=args.description,
            confirmed=args.confirm_network,
        )
    except Exception as exc:
        parser.exit(1, f"Sandbox checkout refused or failed ({type(exc).__name__}); details suppressed.\n")
    print(f"{result.provider} sandbox artifact created; status={result.status}.")
    if result.checkout_url:
        print("A hosted sandbox URL was returned but is intentionally not printed.")


if __name__ == "__main__":
    main()
