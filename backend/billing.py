"""Owner-scoped SaaS billing, credits, team management and synthetic payments.

Payment processing is deliberately opt-in. This checkout implements a
signature-verified mock provider for isolated development and tests; it never
contacts a payment processor or performs a live charge.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from threading import Lock
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field, field_validator

import accounts
from accounts import Address, Input
from mailer import send_organization_invitation
from security import limit_auth


PUBLIC_ROUTES = frozenset({"/billing/plans", "/billing/webhooks/mock"})
_PLAN_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_ENTITLEMENT = re.compile(r"^[a-z][a-z0-9_.-]{0,79}$")
_INVITE_ID = re.compile(r"^[0-9a-f]{32}$")
_MAX_CREDITS = 1_000_000_000_000
_INVITE_DELIVERY_LOCK = Lock()
_INVITES_IN_FLIGHT = set()


@contextmanager
def _invite_delivery(invite_id):
    # Database.exclusive enforces one worker. Reserve before the row becomes
    # visible and reject overlaps, without tying up writers during SMTP.
    with _INVITE_DELIVERY_LOCK:
        if invite_id in _INVITES_IN_FLIGHT:
            raise HTTPException(409, "An invitation email is already being sent. Try again later.")
        _INVITES_IN_FLIGHT.add(invite_id)
    try:
        yield
    finally:
        with _INVITE_DELIVERY_LOCK:
            _INVITES_IN_FLIGHT.remove(invite_id)


class OrganizationCreate(Input):
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def trim_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Organization name cannot be blank")
        return value


class OrganizationUpdate(Input):
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def trim_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Organization name cannot be blank")
        return value


class PlanCreate(Input):
    slug: str = Field(min_length=1, max_length=64, pattern=_PLAN_SLUG.pattern)
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)
    amount_minor: int = Field(default=0, ge=0, le=_MAX_CREDITS)
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    billing_interval: Literal["month", "year", "once"] = "month"
    credits_per_period: int = Field(default=0, ge=0, le=_MAX_CREDITS)
    seat_limit: int = Field(default=1, ge=1, le=1_000_000)
    is_public: bool = True
    entitlements: dict[str, int] = Field(default_factory=dict, max_length=64)

    @field_validator("slug", "name")
    @classmethod
    def trim_required_text(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Plan slug and name cannot be blank")
        return value

    @field_validator("description")
    @classmethod
    def trim_description(cls, value):
        return value.strip()

    @field_validator("entitlements")
    @classmethod
    def validate_entitlements(cls, value):
        if any(
            not isinstance(key, str)
            or not _ENTITLEMENT.fullmatch(key)
            or type(limit) is not int
            or not 0 <= limit <= _MAX_CREDITS
            for key, limit in value.items()
        ):
            raise ValueError("Invalid entitlement")
        return value


class Checkout(Input):
    plan_id: str = Field(min_length=1, max_length=128)


class Invite(Address):
    role: Literal["billing_admin", "member"] = "member"


class AcceptInvite(Input):
    token: str = Field(min_length=32, max_length=128, repr=False)


class RefundRequest(Input):
    reason: str = Field(default="", max_length=500)

    @field_validator("reason")
    @classmethod
    def trim_reason(cls, value):
        return value.strip()


class WebhookEnvelope(Input):
    id: str = Field(min_length=1, max_length=200)
    type: str = Field(min_length=1, max_length=100)
    data: dict


def mock_provider_enabled():
    """Mock payments require explicit development-only opt-in."""
    return (
        os.getenv("NEX_ENV", "production").strip().lower() == "development"
        and os.getenv("NEX_BILLING_PROVIDER", "disabled").strip().lower() == "mock"
        and os.getenv("NEX_BILLING_ALLOW_MOCK", "").strip().lower() == "true"
    )


def _period_end(interval, now):
    if interval == "month":
        return now + 30 * 86400
    if interval == "year":
        return now + 365 * 86400
    return None


def _billing_owner(conn, actor_id):
    row = conn.execute("""
        SELECT owner_id FROM organization_members WHERE member_id=?
    """, (actor_id,)).fetchone()
    return row["owner_id"] if row else actor_id


def _organization(conn, actor_id):
    row = conn.execute("""
        SELECT o.id,o.owner_id,o.name,m.role
        FROM organizations o
        JOIN organization_members m
          ON m.owner_id=o.owner_id AND m.organization_id=o.id
        WHERE m.member_id=?
    """, (actor_id,)).fetchone()
    return dict(row) if row else None


def _can_manage_billing(conn, actor_id, owner_id):
    if actor_id == owner_id:
        return True
    membership = conn.execute("""
        SELECT role FROM organization_members
        WHERE owner_id=? AND member_id=?
    """, (owner_id, actor_id)).fetchone()
    return bool(membership and membership["role"] in {"owner", "billing_admin"})


def _require_billing_manager(conn, actor_id, owner_id):
    if not _can_manage_billing(conn, actor_id, owner_id):
        raise HTTPException(403, "Organization billing permission required")


def _invite_organization(conn, customer, *, creating=False):
    organization = _organization(conn, customer["id"])
    if not organization:
        if creating:
            raise HTTPException(409, "Complete organization setup first")
        raise HTTPException(404, "Organization not found")
    _require_billing_manager(conn, customer["id"], organization["owner_id"])
    return organization


def _recheck_inviter(conn, customer, expected):
    accounts.recheck(conn, customer)
    current = _invite_organization(conn, customer)
    if current["owner_id"] != expected["owner_id"] or current["id"] != expected["id"]:
        raise HTTPException(403, "Organization billing permission required")
    return current


def _require_invitable_recipient(conn, email):
    recipient = conn.execute("""
        SELECT id,is_active FROM customers WHERE email=? COLLATE NOCASE
    """, (email,)).fetchone()
    if recipient and not recipient["is_active"]:
        raise HTTPException(409, "The invited account is inactive")
    if recipient and conn.execute("""
        SELECT 1 FROM organization_members WHERE member_id=?
    """, (recipient["id"],)).fetchone():
        raise HTTPException(409, "This account already belongs to an organization")


def _require_available_seat(conn, owner_id, organization_id):
    subscription = conn.execute("""
        SELECT p.seat_limit FROM billing_subscriptions s
        JOIN billing_plans p ON p.id=s.plan_id
        WHERE s.owner_id=? AND s.status IN ('active','trialing','past_due')
        ORDER BY s.created_at DESC LIMIT 1
    """, (owner_id,)).fetchone()
    seat_limit = subscription["seat_limit"] if subscription else 1
    seats = conn.execute("""
        SELECT count(*) FROM organization_members
        WHERE owner_id=? AND organization_id=?
    """, (owner_id, organization_id)).fetchone()[0]
    if seats >= seat_limit:
        raise HTTPException(409, "The organization has reached its seat limit")


def _issue_invite(db, customer, organization, invite_id, body, *, previous_hash=None):
    owner_id, organization_id = organization["owner_id"], organization["id"]
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with db.transaction() as conn:
        organization = _recheck_inviter(conn, customer, organization)
        # A new invitation may follow an expired one. Older grants (possibly
        # for a different role) must never become renewable again.
        latest = conn.execute("""
            SELECT id,accepted_at,expires_at,token_hash,role FROM organization_invites
            WHERE owner_id=? AND organization_id=? AND email=? COLLATE NOCASE
            ORDER BY created_at DESC,rowid DESC LIMIT 1
        """, (owner_id, organization_id, body.email)).fetchone()
        now = int(time.time())
        expires_at = now + 7 * 86400
        if previous_hash is not None:
            if not latest or latest["id"] != invite_id or latest["accepted_at"] is not None:
                raise HTTPException(404, "Pending invitation not found")
            if latest["token_hash"] != previous_hash or latest["role"] != body.role:
                raise HTTPException(409, "Invitation changed. Refresh the invitation list.")
        elif latest and latest["accepted_at"] is None and latest["expires_at"] > now:
            raise HTTPException(409, "A pending invitation already exists")
        _require_invitable_recipient(conn, body.email)
        _require_available_seat(conn, owner_id, organization_id)
        if previous_hash is None:
            conn.execute("""
                INSERT INTO organization_invites(
                    id,owner_id,organization_id,email,role,token_hash,expires_at
                ) VALUES(?,?,?,?,?,?,?)
            """, (invite_id, owner_id, organization_id, body.email, body.role, token_hash, expires_at))
        else:
            changed = conn.execute("""
                UPDATE organization_invites SET token_hash=?,expires_at=?
                WHERE id=? AND owner_id=? AND organization_id=?
                  AND accepted_at IS NULL AND token_hash=?
            """, (token_hash, expires_at, invite_id, owner_id, organization_id, previous_hash)).rowcount
            if changed != 1:
                raise HTTPException(409, "Invitation changed. Refresh the invitation list.")

    delivery = send_organization_invitation(
        db, owner_id, body.email, organization["name"], body.role, token,
    )
    result = {
        "id": invite_id, "email": body.email, "role": body.role,
        "expires_at": expires_at, "delivery_status": delivery,
    }
    if delivery == "failed":
        # The session or billing role may have been revoked while SMTP was
        # in progress. Only release a still-current fallback to a manager.
        with db.transaction() as conn:
            _recheck_inviter(conn, customer, organization)
            if not conn.execute("""
                SELECT 1 FROM organization_invites
                WHERE id=? AND owner_id=? AND organization_id=? AND token_hash=?
                  AND accepted_at IS NULL AND expires_at>unixepoch()
            """, (invite_id, owner_id, organization_id, token_hash)).fetchone():
                raise HTTPException(409, "Invitation is no longer pending")
            result["invite_token"] = token
    return result


def _plan(conn, plan_id):
    row = conn.execute("""
        SELECT id,slug,name,description,amount_minor,currency,billing_interval,
               credits_per_period,seat_limit,is_public,is_active
        FROM billing_plans WHERE id=?
    """, (plan_id,)).fetchone()
    return dict(row) if row else None


def _entitlements(conn, plan_id):
    return {
        row["entitlement"]: row["limit_value"]
        for row in conn.execute("""
            SELECT entitlement,limit_value FROM billing_plan_entitlements
            WHERE plan_id=? ORDER BY entitlement
        """, (plan_id,))
    }


def _public_plan(conn, row):
    return {
        **dict(row),
        "is_public": bool(row["is_public"]),
        "is_active": bool(row["is_active"]),
        "entitlements": _entitlements(conn, row["id"]),
    }


def _credit_balance(conn, owner_id):
    row = conn.execute("""
        SELECT coalesce(sum(
            CASE
              WHEN credit_account='customer_wallet' THEN amount
              WHEN debit_account='customer_wallet' THEN -amount
              ELSE 0
            END
        ),0) AS balance
        FROM billing_credit_entries WHERE owner_id=?
    """, (owner_id,)).fetchone()
    return int(row["balance"])


def _post_credit_transfer(
    conn, owner_id, *, idempotency_key, event_type, debit_account,
    credit_account, amount, reference_id=None, description="",
):
    if type(amount) is not int or not 1 <= amount <= _MAX_CREDITS:
        raise ValueError("Invalid credit amount")
    existing = conn.execute("""
        SELECT j.id,j.event_type,j.reference_id,e.debit_account,e.credit_account,e.amount
        FROM billing_credit_journals j
        JOIN billing_credit_entries e
          ON e.owner_id=j.owner_id AND e.journal_id=j.id
        WHERE j.owner_id=? AND j.idempotency_key=?
    """, (owner_id, idempotency_key)).fetchone()
    if existing:
        if (
            existing["event_type"] != event_type
            or existing["reference_id"] != reference_id
            or existing["debit_account"] != debit_account
            or existing["credit_account"] != credit_account
            or existing["amount"] != amount
        ):
            raise HTTPException(409, "Credit idempotency key conflict")
        return existing["id"], False

    if debit_account == "customer_wallet" and _credit_balance(conn, owner_id) < amount:
        raise HTTPException(409, "Insufficient credits")
    journal_id = uuid.uuid4().hex
    conn.execute("""
        INSERT INTO billing_credit_journals(
            id,owner_id,idempotency_key,event_type,reference_id,description
        ) VALUES(?,?,?,?,?,?)
    """, (journal_id, owner_id, idempotency_key, event_type, reference_id, description[:300]))
    conn.execute("""
        INSERT INTO billing_credit_entries(
            owner_id,journal_id,debit_account,credit_account,amount
        ) VALUES(?,?,?,?,?)
    """, (owner_id, journal_id, debit_account, credit_account, amount))
    return journal_id, True


def consume_credits(
    conn, owner_id, amount, *, idempotency_key, reference_id=None,
    description="Usage",
):
    """Debit an owner's wallet exactly once; caller owns the transaction."""
    owner_id = _billing_owner(conn, owner_id)
    return _post_credit_transfer(
        conn, owner_id,
        idempotency_key=idempotency_key,
        event_type="usage",
        debit_account="customer_wallet",
        credit_account="usage_expense",
        amount=amount,
        reference_id=reference_id,
        description=description,
    )


def record_usage(
    conn, owner_id, *, idempotency_key, category, quantity, unit,
    cost_micros=None, details=None,
):
    """Persist model/feature usage inside the caller's existing transaction."""
    owner_id = _billing_owner(conn, owner_id)
    if (
        not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 200
        or not isinstance(category, str) or not 1 <= len(category) <= 80
        or type(quantity) is not int or not 0 <= quantity <= _MAX_CREDITS
        or not isinstance(unit, str) or not 1 <= len(unit) <= 32
        or (cost_micros is not None and (
            type(cost_micros) is not int or not 0 <= cost_micros <= _MAX_CREDITS
        ))
    ):
        raise ValueError("Invalid usage event")
    detail_json = json.dumps(details or {}, ensure_ascii=False, separators=(",", ":"))
    if len(detail_json) > 4096:
        detail_json = "{}"
    existing = conn.execute("""
        SELECT category,quantity,unit,cost_micros FROM billing_usage_events
        WHERE owner_id=? AND idempotency_key=?
    """, (owner_id, idempotency_key)).fetchone()
    values = (category, quantity, unit, cost_micros)
    if existing:
        if tuple(existing) != values:
            raise HTTPException(409, "Usage idempotency key conflict")
        return False
    conn.execute("""
        INSERT INTO billing_usage_events(
            id,owner_id,idempotency_key,category,quantity,unit,cost_micros,details_json
        ) VALUES(?,?,?,?,?,?,?,?)
    """, (uuid.uuid4().hex, owner_id, idempotency_key, category, quantity, unit,
          cost_micros, detail_json))
    return True


def consume_entitlement(
    conn, owner_id, entitlement, *, idempotency_key, quantity=1,
):
    """Atomically meter a configured plan limit; absent limits stay unmetered."""
    if (
        not isinstance(entitlement, str) or not _ENTITLEMENT.fullmatch(entitlement)
        or type(quantity) is not int or not 1 <= quantity <= _MAX_CREDITS
        or not isinstance(idempotency_key, str)
        or not 1 <= len(idempotency_key) <= 180
    ):
        raise ValueError("Invalid entitlement usage")
    owner_id = _billing_owner(conn, owner_id)
    unit = entitlement.split(".", 1)[0]
    prior = conn.execute("""
        SELECT category,quantity,unit FROM billing_usage_events
        WHERE owner_id=? AND idempotency_key=?
    """, (owner_id, idempotency_key)).fetchone()
    if prior:
        if tuple(prior) != (entitlement, quantity, unit):
            raise HTTPException(409, "Entitlement idempotency key conflict")
        return False

    plan = conn.execute("""
        SELECT s.current_period_start,s.plan_id,e.limit_value
        FROM billing_subscriptions s
        JOIN billing_plans p ON p.id=s.plan_id
        LEFT JOIN billing_plan_entitlements e
          ON e.plan_id=p.id AND e.entitlement=?
        WHERE s.owner_id=? AND s.status IN ('active','trialing','past_due')
        ORDER BY s.created_at DESC LIMIT 1
    """, (entitlement, owner_id)).fetchone()
    limit_value = plan["limit_value"] if plan else None
    if limit_value is not None:
        if limit_value == 0:
            raise HTTPException(403, f"Plan does not include {entitlement}")
        used = conn.execute("""
            SELECT coalesce(sum(quantity),0) FROM billing_usage_events
            WHERE owner_id=? AND category=? AND created_at>=?
        """, (owner_id, entitlement, plan["current_period_start"])).fetchone()[0]
        if used + quantity > limit_value:
            raise HTTPException(409, f"Plan limit reached for {entitlement}")

    if plan:
        unit = entitlement.split(".", 1)[0]
        singular = unit[:-1] if unit.endswith("s") else unit
        credit_cost = conn.execute("""
            SELECT limit_value FROM billing_plan_entitlements
            WHERE plan_id=? AND entitlement=?
        """, (plan["plan_id"], f"credits_per_{singular}")).fetchone()
        if credit_cost and credit_cost["limit_value"]:
            total_cost = credit_cost["limit_value"] * quantity
            if total_cost > _MAX_CREDITS:
                raise HTTPException(422, "Entitlement credit cost exceeds supported limit")
            consume_credits(
                conn, owner_id, total_cost,
                idempotency_key=f"entitlement:{idempotency_key}",
                reference_id=idempotency_key,
                description=f"Credit cost for {entitlement}",
            )

    return record_usage(
        conn, owner_id, idempotency_key=idempotency_key,
        category=entitlement, quantity=quantity, unit=unit,
    )


def _grant_credits(conn, owner_id, plan, reference_id):
    credits = int(plan["credits_per_period"])
    if not credits:
        return False
    _post_credit_transfer(
        conn, owner_id,
        idempotency_key=f"invoice:{reference_id}:grant",
        event_type="plan_grant",
        debit_account="platform_issuance",
        credit_account="customer_wallet",
        amount=credits,
        reference_id=reference_id,
        description=f"{plan['name']} plan credit allowance",
    )
    return True


def _create_subscription(conn, owner_id, plan, provider, external_id, now):
    current = conn.execute("""
        SELECT s.id,p.amount_minor
        FROM billing_subscriptions s JOIN billing_plans p ON p.id=s.plan_id
        WHERE s.owner_id=? AND s.status IN ('active','trialing','past_due')
        ORDER BY s.created_at DESC LIMIT 1
    """, (owner_id,)).fetchone()
    if current:
        if current["amount_minor"] != 0:
            raise HTTPException(409, "An active paid subscription already exists")
        conn.execute("""
            UPDATE billing_subscriptions
            SET status='canceled',cancel_at_period_end=0,canceled_at=?,updated_at=?
            WHERE owner_id=? AND id=?
        """, (now, now, owner_id, current["id"]))

    subscription_id = uuid.uuid4().hex
    period_end = _period_end(plan["billing_interval"], now)
    conn.execute("""
        INSERT INTO billing_subscriptions(
            id,owner_id,plan_id,status,payment_provider,external_subscription_id,
            current_period_start,current_period_end
        ) VALUES(?,?,?,'active',?,?,?,?)
    """, (
        subscription_id, owner_id, plan["id"], provider, external_id, now, period_end,
    ))
    return subscription_id, period_end


def _create_notification(conn, owner_id, kind, title, detail):
    members = conn.execute("""
        SELECT member_id FROM organization_members WHERE owner_id=?
    """, (owner_id,)).fetchall()
    recipients = {row["member_id"] for row in members} or {owner_id}
    for recipient_id in recipients:
        conn.execute("""
            INSERT INTO billing_notifications(id,owner_id,recipient_id,kind,title,detail)
            VALUES(?,?,?,?,?,?)
        """, (uuid.uuid4().hex, owner_id, recipient_id, kind, title[:120], detail[:500]))


def _int_field(data, name, *, minimum=0, maximum=_MAX_CREDITS):
    value = data.get(name)
    if type(value) is not int or not minimum <= value <= maximum:
        raise HTTPException(422, "Invalid payment event")
    return value


def _string_field(data, name, *, maximum=200):
    value = data.get(name)
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise HTTPException(422, "Invalid payment event")
    return value


def _exact_fields(data, fields):
    if not isinstance(data, dict) or set(data) != set(fields):
        raise HTTPException(422, "Invalid payment event")


def _handle_checkout_completed(conn, data, now):
    _exact_fields(data, {"checkout_id", "payment_id", "amount_minor", "currency"})
    checkout_id = _string_field(data, "checkout_id")
    payment_id = _string_field(data, "payment_id")
    amount = _int_field(data, "amount_minor", minimum=1)
    currency = _string_field(data, "currency", maximum=3)
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise HTTPException(422, "Invalid payment event")

    checkout = conn.execute("""
        SELECT c.id,c.owner_id,c.plan_id,c.status,c.expires_at
        FROM billing_checkout_sessions c WHERE c.id=? AND c.payment_provider='mock'
    """, (checkout_id,)).fetchone()
    if not checkout:
        raise HTTPException(404, "Checkout not found")
    if checkout["status"] == "completed":
        invoice = conn.execute("""
            SELECT id,provider_payment_id FROM billing_invoices
            WHERE owner_id=? AND payment_provider='mock' AND provider_payment_id=?
        """, (checkout["owner_id"], payment_id)).fetchone()
        if invoice:
            return {"owner_id": checkout["owner_id"], "invoice_id": invoice["id"], "duplicate": True}
        raise HTTPException(409, "Checkout was already completed")
    if checkout["status"] != "pending" or checkout["expires_at"] <= now:
        raise HTTPException(409, "Checkout is no longer active")
    reused_payment = conn.execute("""
        SELECT 1 FROM billing_invoices
        WHERE payment_provider='mock' AND provider_payment_id=?
    """, (payment_id,)).fetchone()
    if reused_payment:
        raise HTTPException(409, "Payment identifier is already in use")

    plan = _plan(conn, checkout["plan_id"])
    if not plan or not plan["is_active"] or not plan["is_public"]:
        raise HTTPException(409, "Selected plan is unavailable")
    seats = conn.execute("""
        SELECT count(*) FROM organization_members WHERE owner_id=?
    """, (checkout["owner_id"],)).fetchone()[0]
    if seats > plan["seat_limit"]:
        raise HTTPException(409, "The selected plan does not cover current organization seats")
    if plan["amount_minor"] != amount or plan["currency"] != currency:
        raise HTTPException(409, "Payment amount does not match the selected plan")

    external_subscription_id = "mock-sub-" + checkout_id
    subscription_id, period_end = _create_subscription(
        conn, checkout["owner_id"], plan, "mock", external_subscription_id, now,
    )
    invoice_id = uuid.uuid4().hex
    conn.execute("""
        INSERT INTO billing_invoices(
            id,owner_id,subscription_id,payment_provider,provider_payment_id,status,
            amount_minor,currency,credits_granted,period_start,period_end,paid_at
        ) VALUES(?,?,?,'mock',?,'paid',?,?,?,?,?,?)
    """, (
        invoice_id, checkout["owner_id"], subscription_id, payment_id, amount, currency,
        plan["credits_per_period"], now, period_end, now,
    ))
    conn.execute("""
        UPDATE billing_checkout_sessions SET status='completed',completed_at=?
        WHERE id=? AND status='pending'
    """, (now, checkout_id))
    _grant_credits(conn, checkout["owner_id"], plan, invoice_id)
    _create_notification(
        conn, checkout["owner_id"], "subscription.activated",
        "Subscription activated", f"{plan['name']} is now active.",
    )
    return {"owner_id": checkout["owner_id"], "invoice_id": invoice_id, "duplicate": False}


def _handle_invoice_paid(conn, data, now):
    _exact_fields(data, {"subscription_id", "payment_id", "amount_minor", "currency"})
    external_subscription_id = _string_field(data, "subscription_id")
    payment_id = _string_field(data, "payment_id")
    amount = _int_field(data, "amount_minor", minimum=1)
    currency = _string_field(data, "currency", maximum=3)
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise HTTPException(422, "Invalid payment event")

    existing = conn.execute("""
        SELECT i.id,i.owner_id,i.amount_minor,i.currency,s.external_subscription_id
        FROM billing_invoices i
        JOIN billing_subscriptions s
          ON s.owner_id=i.owner_id AND s.id=i.subscription_id
        WHERE i.payment_provider='mock' AND i.provider_payment_id=?
    """, (payment_id,)).fetchone()
    if existing:
        if (
            existing["external_subscription_id"] != external_subscription_id
            or existing["amount_minor"] != amount
            or existing["currency"] != currency
        ):
            raise HTTPException(409, "Payment identifier is already in use")
        return {"owner_id": existing["owner_id"], "invoice_id": existing["id"], "duplicate": True}

    subscription = conn.execute("""
        SELECT s.id,s.owner_id,s.plan_id,s.status,s.current_period_end,p.amount_minor,
               p.currency,p.billing_interval,p.credits_per_period,p.name
        FROM billing_subscriptions s JOIN billing_plans p ON p.id=s.plan_id
        WHERE s.payment_provider='mock' AND s.external_subscription_id=?
    """, (external_subscription_id,)).fetchone()
    if not subscription or subscription["status"] not in {"active", "past_due"}:
        raise HTTPException(404, "Subscription not found")
    if subscription["amount_minor"] != amount or subscription["currency"] != currency:
        raise HTTPException(409, "Payment amount does not match the subscription")

    period_start = max(now, int(subscription["current_period_end"] or now))
    period_end = _period_end(subscription["billing_interval"], period_start)
    invoice_id = uuid.uuid4().hex
    conn.execute("""
        INSERT INTO billing_invoices(
            id,owner_id,subscription_id,payment_provider,provider_payment_id,status,
            amount_minor,currency,credits_granted,period_start,period_end,paid_at
        ) VALUES(?,?,?,'mock',?,'paid',?,?,?,?,?,?)
    """, (
        invoice_id, subscription["owner_id"], subscription["id"], payment_id, amount,
        currency, subscription["credits_per_period"], period_start, period_end, now,
    ))
    conn.execute("""
        UPDATE billing_subscriptions
        SET status='active',current_period_start=?,current_period_end=?,updated_at=?
        WHERE owner_id=? AND id=?
    """, (period_start, period_end, now, subscription["owner_id"], subscription["id"]))
    _grant_credits(conn, subscription["owner_id"], dict(subscription), invoice_id)
    _create_notification(
        conn, subscription["owner_id"], "invoice.paid",
        "Invoice paid", f"Your {subscription['name']} subscription renewed.",
    )
    return {"owner_id": subscription["owner_id"], "invoice_id": invoice_id, "duplicate": False}


def _handle_refund_processed(conn, data, now):
    _exact_fields(data, {"payment_id", "refund_id", "amount_minor"})
    payment_id = _string_field(data, "payment_id")
    provider_refund_id = _string_field(data, "refund_id")
    amount = _int_field(data, "amount_minor", minimum=1)

    already = conn.execute("""
        SELECT r.id,r.owner_id,r.invoice_id,r.amount_minor,i.provider_payment_id
        FROM billing_refunds r
        JOIN billing_invoices i ON i.owner_id=r.owner_id AND i.id=r.invoice_id
        WHERE r.payment_provider='mock' AND r.provider_refund_id=?
    """, (provider_refund_id,)).fetchone()
    if already:
        if already["provider_payment_id"] != payment_id or already["amount_minor"] != amount:
            raise HTTPException(409, "Refund identifier is already in use")
        return {"owner_id": already["owner_id"], "refund_id": already["id"], "duplicate": True}

    invoice = conn.execute("""
        SELECT i.id,i.owner_id,i.amount_minor,i.credits_granted,i.credits_reversed,
               i.status,i.payment_provider,i.provider_payment_id
        FROM billing_invoices i
        WHERE i.payment_provider='mock' AND i.provider_payment_id=?
    """, (payment_id,)).fetchone()
    if not invoice or invoice["status"] not in {"paid", "partially_refunded"}:
        raise HTTPException(404, "Paid invoice not found")
    already_refunded = conn.execute("""
        SELECT coalesce(sum(amount_minor),0) FROM billing_refunds
        WHERE owner_id=? AND invoice_id=? AND status='processed'
    """, (invoice["owner_id"], invoice["id"])).fetchone()[0]
    if amount > invoice["amount_minor"] - already_refunded:
        raise HTTPException(409, "Refund exceeds the remaining invoice amount")
    pending_request = conn.execute("""
        SELECT id,requested_by,amount_minor FROM billing_refunds
        WHERE owner_id=? AND invoice_id=? AND status='requested'
        ORDER BY created_at LIMIT 1
    """, (invoice["owner_id"], invoice["id"])).fetchone()
    if pending_request and pending_request["amount_minor"] != amount:
        raise HTTPException(409, "Refund amount does not match the pending request")

    total_refunded = already_refunded + amount
    target_reversal = (
        invoice["credits_granted"] if total_refunded == invoice["amount_minor"]
        else invoice["credits_granted"] * total_refunded // invoice["amount_minor"]
    )
    credits_to_reverse = target_reversal - invoice["credits_reversed"]
    if credits_to_reverse and _credit_balance(conn, invoice["owner_id"]) < credits_to_reverse:
        raise HTTPException(409, "Refund requires review because the issued credits were spent")

    refund_id = uuid.uuid4().hex
    requested = pending_request
    if requested:
        refund_id = requested["id"]
        requested_by = requested["requested_by"]
        conn.execute("""
            UPDATE billing_refunds SET status='processed',provider_refund_id=?,
                credits_reversed=?,processed_at=?
            WHERE owner_id=? AND id=? AND status='requested'
        """, (provider_refund_id, credits_to_reverse, now, invoice["owner_id"], refund_id))
    else:
        requested_by = invoice["owner_id"]
        conn.execute("""
            INSERT INTO billing_refunds(
                id,owner_id,invoice_id,requested_by,payment_provider,provider_refund_id,
                status,amount_minor,credits_reversed,reason,processed_at
            ) VALUES(?,?,?,?,? ,?,'processed',?,?,?,?)
        """, (
            refund_id, invoice["owner_id"], invoice["id"], requested_by, "mock",
            provider_refund_id, amount, credits_to_reverse, "Provider-confirmed refund", now,
        ))

    if credits_to_reverse:
        _post_credit_transfer(
            conn, invoice["owner_id"],
            idempotency_key=f"refund:mock:{provider_refund_id}",
            event_type="refund",
            debit_account="customer_wallet",
            credit_account="refund_reserve",
            amount=credits_to_reverse,
            reference_id=refund_id,
            description="Provider-confirmed credit reversal",
        )
    status = "refunded" if total_refunded == invoice["amount_minor"] else "partially_refunded"
    conn.execute("""
        UPDATE billing_invoices SET status=?,credits_reversed=?
        WHERE owner_id=? AND id=?
    """, (status, target_reversal, invoice["owner_id"], invoice["id"]))
    _create_notification(
        conn, invoice["owner_id"], "refund.processed",
        "Refund processed", f"A refund was processed for invoice {invoice['id'][:8]}.",
    )
    return {"owner_id": invoice["owner_id"], "refund_id": refund_id, "duplicate": False}


def router(database, current_customer):
    api = APIRouter(tags=["billing"])
    current = Depends(current_customer)

    @api.get("/billing/plans")
    def public_plans():
        with database().read() as conn:
            rows = conn.execute("""
                SELECT id,slug,name,description,amount_minor,currency,billing_interval,
                       credits_per_period,seat_limit,is_public,is_active
                FROM billing_plans WHERE is_public=1 AND is_active=1
                ORDER BY amount_minor,name
            """).fetchall()
            return {"plans": [_public_plan(conn, row) for row in rows]}

    @api.get("/billing/overview")
    def overview(customer=current):
        actor_id = customer["id"]
        with database().read() as conn:
            owner_id = _billing_owner(conn, actor_id)
            organization = _organization(conn, actor_id)
            subscription = conn.execute("""
                SELECT s.id,s.plan_id,s.status,s.payment_provider,s.current_period_start,
                       s.current_period_end,s.cancel_at_period_end,s.created_at,
                       p.slug,p.name,p.amount_minor,p.currency,p.billing_interval,
                       p.credits_per_period,p.seat_limit
                FROM billing_subscriptions s JOIN billing_plans p ON p.id=s.plan_id
                WHERE s.owner_id=? AND s.status IN ('active','trialing','past_due')
                ORDER BY s.created_at DESC LIMIT 1
            """, (owner_id,)).fetchone()
            plan = None
            if subscription:
                plan = {
                    "id": subscription["plan_id"], "slug": subscription["slug"],
                    "name": subscription["name"], "amount_minor": subscription["amount_minor"],
                    "currency": subscription["currency"],
                    "billing_interval": subscription["billing_interval"],
                    "credits_per_period": subscription["credits_per_period"],
                    "seat_limit": subscription["seat_limit"],
                    "entitlements": _entitlements(conn, subscription["plan_id"]),
                }
            usage = conn.execute("""
                SELECT count(*) AS calls,coalesce(sum(quantity),0) AS quantity,
                       coalesce(sum(cost_micros),0) AS cost_micros
                FROM billing_usage_events
                WHERE owner_id=? AND category='ai_model_call'
                  AND created_at>=unixepoch()-2592000
            """, (owner_id,)).fetchone()
            invoices = conn.execute("""
                SELECT id,status,amount_minor,currency,credits_granted,credits_reversed,
                       period_start,period_end,paid_at,created_at
                FROM billing_invoices WHERE owner_id=?
                ORDER BY created_at DESC LIMIT 5
            """, (owner_id,)).fetchall()
            return {
                "organization": organization,
                "billing_role": organization["role"] if organization else "owner",
                "can_manage_billing": _can_manage_billing(conn, actor_id, owner_id),
                "is_platform_admin": (
                    customer["role"] == "platform_admin"
                    and customer["email_verified_at"] is not None
                ),
                "onboarding_required": organization is None,
                "subscription": ({
                    "id": subscription["id"], "status": subscription["status"],
                    "payment_provider": subscription["payment_provider"],
                    "current_period_start": subscription["current_period_start"],
                    "current_period_end": subscription["current_period_end"],
                    "cancel_at_period_end": bool(subscription["cancel_at_period_end"]),
                } if subscription else None),
                "plan": plan,
                "credits": {"available": _credit_balance(conn, owner_id)},
                "usage_30d": {
                    "calls": usage["calls"], "quantity": usage["quantity"],
                    "cost_micros": usage["cost_micros"],
                },
                "recent_invoices": [dict(row) for row in invoices],
                "payment_provider_enabled": mock_provider_enabled(),
            }

    @api.post("/billing/onboarding", status_code=201)
    def onboarding(body: OrganizationCreate, customer=current):
        now = int(time.time())
        with database().transaction() as conn:
            accounts.recheck(conn, customer)
            existing = _organization(conn, customer["id"])
            if existing:
                return {"organization": existing, "created": False}
            if conn.execute("""
                SELECT 1 FROM organization_members WHERE member_id=?
            """, (customer["id"],)).fetchone():
                raise HTTPException(409, "This account already belongs to an organization")
            organization_id = uuid.uuid4().hex
            conn.execute("""
                INSERT INTO organizations(id,owner_id,name) VALUES(?,?,?)
            """, (organization_id, customer["id"], body.name.strip()))
            conn.execute("""
                INSERT INTO organization_members(owner_id,organization_id,member_id,role)
                VALUES(?,?,?,'owner')
            """, (customer["id"], organization_id, customer["id"]))
            free_plan = _plan(conn, "plan_free")
            if free_plan and not conn.execute("""
                SELECT 1 FROM billing_subscriptions
                WHERE owner_id=? AND status IN ('active','trialing','past_due')
            """, (customer["id"],)).fetchone():
                subscription_id, period_end = _create_subscription(
                    conn, customer["id"], free_plan, "disabled", None, now,
                )
                _create_notification(
                    conn, customer["id"], "onboarding.completed",
                    "Workspace ready", "Your organization and billing workspace are ready.",
                )
                return {
                    "organization": _organization(conn, customer["id"]),
                    "subscription_id": subscription_id, "period_end": period_end,
                    "created": True,
                }
            return {"organization": _organization(conn, customer["id"]), "created": True}

    @api.put("/billing/organization")
    def update_organization(body: OrganizationUpdate, customer=current):
        with database().transaction() as conn:
            accounts.recheck(conn, customer)
            organization = _organization(conn, customer["id"])
            if not organization:
                raise HTTPException(404, "Organization not found")
            _require_billing_manager(conn, customer["id"], organization["owner_id"])
            conn.execute("""
                UPDATE organizations SET name=?,updated_at=unixepoch()
                WHERE owner_id=? AND id=?
            """, (body.name.strip(), organization["owner_id"], organization["id"]))
            return {"organization": _organization(conn, customer["id"])}

    @api.get("/billing/organization/members")
    def organization_members(customer=current):
        with database().read() as conn:
            organization = _organization(conn, customer["id"])
            if not organization:
                raise HTTPException(404, "Organization not found")
            owner_id = organization["owner_id"]
            rows = conn.execute("""
                SELECT m.member_id,m.role,m.created_at,c.email
                FROM organization_members m JOIN customers c ON c.id=m.member_id
                WHERE m.owner_id=? AND m.organization_id=?
                ORDER BY CASE m.role WHEN 'owner' THEN 0 WHEN 'billing_admin' THEN 1 ELSE 2 END,
                         c.email COLLATE NOCASE
            """, (owner_id, organization["id"])).fetchall()
            return {"members": [dict(row) for row in rows]}

    @api.post("/billing/organization/invites", status_code=201)
    def create_invite(body: Invite, request: Request, customer=current):
        db = database()
        with db.read() as conn:
            organization = _invite_organization(conn, customer, creating=True)
        limit_auth(
            db, request, "organization_invite_create",
            f"{organization['owner_id']}:{organization['id']}:{body.email}",
            per_identity=3, per_ip=20, window=3600,
        )
        invite_id = uuid.uuid4().hex
        with _invite_delivery(invite_id):
            return _issue_invite(db, customer, organization, invite_id, body)

    @api.get("/billing/organization/invites")
    def organization_invites(customer=current, offset: int = Query(default=0, ge=0, le=2147483647)):
        with database().read() as conn:
            organization = _invite_organization(conn, customer)
            rows = conn.execute("""
                SELECT id,email,role,expires_at,created_at
                FROM (
                    SELECT id,email,role,expires_at,created_at,accepted_at,
                           row_number() OVER (
                               PARTITION BY email COLLATE NOCASE ORDER BY created_at DESC,rowid DESC
                           ) AS recency
                    FROM organization_invites WHERE owner_id=? AND organization_id=?
                )
                WHERE recency=1 AND accepted_at IS NULL
                ORDER BY created_at DESC,id DESC LIMIT 101 OFFSET ?
            """, (organization["owner_id"], organization["id"], offset)).fetchall()
            now = int(time.time())
            return {
                "invites": [
                    {**dict(row), "expired": row["expires_at"] <= now}
                    for row in rows[:100]
                ],
                "has_more": len(rows) > 100,
            }

    @api.post("/billing/organization/invites/{invite_id}/resend")
    def resend_invite(invite_id: str, request: Request, body: Input | None = None, customer=current):
        if not _INVITE_ID.fullmatch(invite_id):
            raise HTTPException(404, "Pending invitation not found")
        db = database()
        with db.read() as conn:
            organization = _invite_organization(conn, customer)
            existing = conn.execute("""
                SELECT email,role,token_hash FROM organization_invites
                WHERE id=? AND owner_id=? AND organization_id=? AND accepted_at IS NULL
            """, (invite_id, organization["owner_id"], organization["id"])).fetchone()
            if not existing:
                raise HTTPException(404, "Pending invitation not found")
        # No caller-supplied recipient or role, even on a legacy invitation.
        try:
            invite = Invite(email=existing["email"], role=existing["role"])
        except ValueError:
            raise HTTPException(409, "Invalid invitation address or role") from None
        with _invite_delivery(invite_id):
            limit_auth(
                db, request, "organization_invite_resend",
                f"{organization['owner_id']}:{invite_id}",
                per_identity=3, per_ip=20, window=900,
            )
            return _issue_invite(
                db, customer, organization, invite_id, invite, previous_hash=existing["token_hash"],
            )

    @api.post("/billing/invites/accept")
    def accept_invite(body: AcceptInvite, customer=current):
        token_hash = hashlib.sha256(body.token.encode("utf-8")).hexdigest()
        with database().transaction() as conn:
            customer = accounts.recheck(conn, customer)
            if conn.execute("""
                SELECT 1 FROM organization_members WHERE member_id=?
            """, (customer["id"],)).fetchone():
                raise HTTPException(409, "This account already belongs to an organization")
            invite = conn.execute("""
                SELECT i.id,i.owner_id,i.organization_id,i.email,i.role,o.name
                FROM organization_invites i JOIN organizations o
                  ON o.owner_id=i.owner_id AND o.id=i.organization_id
                WHERE i.token_hash=? AND i.accepted_at IS NULL
                  AND i.expires_at>unixepoch() AND i.email=? COLLATE NOCASE
            """, (token_hash, customer["email"])).fetchone()
            if not invite:
                raise HTTPException(404, "Invitation not found or expired")
            _require_available_seat(conn, invite["owner_id"], invite["organization_id"])
            consumed = conn.execute("""
                UPDATE organization_invites SET accepted_at=unixepoch(),accepted_by=?
                WHERE id=? AND owner_id=? AND organization_id=? AND token_hash=?
                  AND accepted_at IS NULL AND expires_at>unixepoch()
            """, (
                customer["id"], invite["id"], invite["owner_id"], invite["organization_id"], token_hash,
            )).rowcount
            if consumed != 1:
                raise HTTPException(404, "Invitation not found or expired")
            conn.execute("""
                INSERT INTO organization_members(owner_id,organization_id,member_id,role)
                VALUES(?,?,?,?)
            """, (
                invite["owner_id"], invite["organization_id"], customer["id"], invite["role"],
            ))
            _create_notification(
                conn, invite["owner_id"], "organization.member_joined",
                "Team member joined", f"{customer['email']} joined {invite['name']}.",
            )
            return {"status": "accepted", "organization": _organization(conn, customer["id"])}

    @api.delete("/billing/organization/members/{member_id}")
    def remove_member(member_id: str, customer=current):
        with database().transaction() as conn:
            accounts.recheck(conn, customer)
            organization = _organization(conn, customer["id"])
            if not organization:
                raise HTTPException(404, "Organization not found")
            _require_billing_manager(conn, customer["id"], organization["owner_id"])
            row = conn.execute("""
                SELECT role FROM organization_members
                WHERE owner_id=? AND organization_id=? AND member_id=?
            """, (organization["owner_id"], organization["id"], member_id)).fetchone()
            if not row or row["role"] == "owner":
                raise HTTPException(404, "Organization member not found")
            conn.execute("""
                DELETE FROM organization_members
                WHERE owner_id=? AND organization_id=? AND member_id=?
            """, (organization["owner_id"], organization["id"], member_id))
            return {"status": "removed"}

    @api.post("/billing/checkout")
    def checkout(body: Checkout, customer=current):
        now = int(time.time())
        with database().transaction() as conn:
            accounts.recheck(conn, customer)
            owner_id = _billing_owner(conn, customer["id"])
            _require_billing_manager(conn, customer["id"], owner_id)
            plan = _plan(conn, body.plan_id)
            if not plan or not plan["is_active"] or not plan["is_public"]:
                raise HTTPException(404, "Plan not found")
            seats = conn.execute("""
                SELECT count(*) FROM organization_members WHERE owner_id=?
            """, (owner_id,)).fetchone()[0]
            if seats > plan["seat_limit"]:
                raise HTTPException(409, "The selected plan does not cover current organization seats")
            active = conn.execute("""
                SELECT s.id,p.amount_minor FROM billing_subscriptions s
                JOIN billing_plans p ON p.id=s.plan_id
                WHERE s.owner_id=? AND s.status IN ('active','trialing','past_due')
                ORDER BY s.created_at DESC LIMIT 1
            """, (owner_id,)).fetchone()
            if active and (active["amount_minor"] != 0 or plan["amount_minor"] == 0):
                raise HTTPException(409, "An active subscription already exists")
            pending = conn.execute("""
                SELECT 1 FROM billing_checkout_sessions
                WHERE owner_id=? AND status='pending' AND expires_at>?
            """, (owner_id, now)).fetchone()
            if pending:
                raise HTTPException(409, "A checkout is already pending")

            if plan["amount_minor"] == 0:
                subscription_id, period_end = _create_subscription(
                    conn, owner_id, plan, "disabled", None, now,
                )
                _create_notification(
                    conn, owner_id, "subscription.activated",
                    "Subscription activated", f"{plan['name']} is now active.",
                )
                return {
                    "status": "active", "subscription_id": subscription_id,
                    "provider": "disabled", "period_end": period_end,
                }
            if not mock_provider_enabled():
                raise HTTPException(503, "Payment processing is disabled")
            checkout_id = uuid.uuid4().hex
            conn.execute("""
                INSERT INTO billing_checkout_sessions(
                    id,owner_id,plan_id,payment_provider,expires_at
                ) VALUES(?,?,?,'mock',?)
            """, (checkout_id, owner_id, plan["id"], now + 900))
            return {
                "status": "requires_payment", "provider": "mock",
                "checkout_id": checkout_id, "checkout_url": None,
                "expires_at": now + 900,
            }

    @api.post("/billing/subscription/cancel")
    def cancel_subscription(customer=current):
        now = int(time.time())
        with database().transaction() as conn:
            accounts.recheck(conn, customer)
            owner_id = _billing_owner(conn, customer["id"])
            _require_billing_manager(conn, customer["id"], owner_id)
            subscription = conn.execute("""
                SELECT id FROM billing_subscriptions
                WHERE owner_id=? AND status IN ('active','trialing','past_due')
                ORDER BY created_at DESC LIMIT 1
            """, (owner_id,)).fetchone()
            if not subscription:
                raise HTTPException(404, "Active subscription not found")
            conn.execute("""
                UPDATE billing_subscriptions
                SET status='canceled',cancel_at_period_end=0,canceled_at=?,updated_at=?
                WHERE owner_id=? AND id=?
            """, (now, now, owner_id, subscription["id"]))
            _create_notification(
                conn, owner_id, "subscription.canceled",
                "Subscription canceled", "The active subscription was canceled.",
            )
            return {"status": "canceled"}

    @api.get("/billing/usage")
    def usage(customer=current):
        with database().read() as conn:
            owner_id = _billing_owner(conn, customer["id"])
            rows = conn.execute("""
                SELECT id,category,quantity,unit,cost_micros,details_json,created_at
                FROM billing_usage_events WHERE owner_id=?
                ORDER BY created_at DESC,id DESC LIMIT 100
            """, (owner_id,)).fetchall()
            events = []
            for row in rows:
                item = dict(row)
                item["details"] = json.loads(item.pop("details_json"))
                events.append(item)
            return {"events": events}

    @api.get("/billing/credits/ledger")
    def credit_ledger(customer=current):
        with database().read() as conn:
            owner_id = _billing_owner(conn, customer["id"])
            entries = conn.execute("""
                SELECT e.id,e.journal_id,e.debit_account,e.credit_account,e.amount,
                       j.event_type,j.reference_id,j.description,e.created_at
                FROM billing_credit_entries e
                JOIN billing_credit_journals j
                  ON j.owner_id=e.owner_id AND j.id=e.journal_id
                WHERE e.owner_id=? ORDER BY e.id DESC LIMIT 100
            """, (owner_id,)).fetchall()
            return {
                "balance": _credit_balance(conn, owner_id),
                "entries": [dict(row) for row in entries],
            }

    @api.get("/billing/invoices")
    def invoices(customer=current):
        with database().read() as conn:
            owner_id = _billing_owner(conn, customer["id"])
            rows = conn.execute("""
                SELECT id,subscription_id,status,amount_minor,currency,credits_granted,
                       credits_reversed,period_start,period_end,paid_at,created_at
                FROM billing_invoices WHERE owner_id=?
                ORDER BY created_at DESC LIMIT 100
            """, (owner_id,)).fetchall()
            return {"invoices": [dict(row) for row in rows]}

    @api.post("/billing/invoices/{invoice_id}/refund-requests", status_code=201)
    def request_refund(invoice_id: str, body: RefundRequest, customer=current):
        refund_id = uuid.uuid4().hex
        with database().transaction() as conn:
            accounts.recheck(conn, customer)
            owner_id = _billing_owner(conn, customer["id"])
            invoice = conn.execute("""
                SELECT id,amount_minor,status,payment_provider FROM billing_invoices
                WHERE owner_id=? AND id=?
            """, (owner_id, invoice_id)).fetchone()
            if not invoice or invoice["status"] not in {"paid", "partially_refunded"}:
                raise HTTPException(404, "Paid invoice not found")
            refunded = conn.execute("""
                SELECT coalesce(sum(amount_minor),0) FROM billing_refunds
                WHERE owner_id=? AND invoice_id=? AND status='processed'
            """, (owner_id, invoice_id)).fetchone()[0]
            remaining = invoice["amount_minor"] - refunded
            if remaining <= 0:
                raise HTTPException(409, "The invoice has already been fully refunded")
            if conn.execute("""
                SELECT 1 FROM billing_refunds
                WHERE owner_id=? AND invoice_id=? AND status='requested'
            """, (owner_id, invoice_id)).fetchone():
                raise HTTPException(409, "A refund request is already pending")
            if invoice["payment_provider"] == "disabled":
                raise HTTPException(409, "This invoice has no payment to refund")
            conn.execute("""
                INSERT INTO billing_refunds(
                id,owner_id,invoice_id,requested_by,payment_provider,status,amount_minor,reason
            ) VALUES(?,?,?,?,?,'requested',?,?)
            """, (
                refund_id, owner_id, invoice_id, customer["id"],
                invoice["payment_provider"], remaining, body.reason,
            ))
            _create_notification(
                conn, owner_id, "refund.requested",
                "Refund requested", f"A refund was requested for invoice {invoice_id[:8]}.",
            )
        return {"id": refund_id, "status": "requested"}

    @api.get("/billing/notifications")
    def notifications(customer=current):
        with database().read() as conn:
            owner_id = _billing_owner(conn, customer["id"])
            rows = conn.execute("""
                SELECT id,kind,title,detail,read_at,created_at
                FROM billing_notifications
                WHERE owner_id=? AND recipient_id=?
                ORDER BY created_at DESC,id DESC LIMIT 50
            """, (owner_id, customer["id"])).fetchall()
            return {"notifications": [dict(row) for row in rows]}

    @api.post("/billing/notifications/read-all")
    def read_all_notifications(customer=current):
        with database().transaction() as conn:
            accounts.recheck(conn, customer)
            owner_id = _billing_owner(conn, customer["id"])
            conn.execute("""
                UPDATE billing_notifications SET read_at=unixepoch()
                WHERE owner_id=? AND recipient_id=? AND read_at IS NULL
            """, (owner_id, customer["id"]))
            return {"status": "read"}

    @api.post("/billing/notifications/{notification_id}/read")
    def read_notification(notification_id: str, customer=current):
        with database().transaction() as conn:
            accounts.recheck(conn, customer)
            owner_id = _billing_owner(conn, customer["id"])
            changed = conn.execute("""
                UPDATE billing_notifications SET read_at=unixepoch()
                WHERE owner_id=? AND recipient_id=? AND id=?
            """, (owner_id, customer["id"], notification_id)).rowcount
            if not changed:
                raise HTTPException(404, "Notification not found")
            return {"status": "read"}

    @api.post("/billing/admin/plans", status_code=201)
    def create_plan(body: PlanCreate, customer=current):
        accounts.require_admin(customer, platform=True)
        plan_id = uuid.uuid4().hex
        with database().transaction() as conn:
            accounts.recheck(conn, customer)
            accounts.require_admin(accounts.recheck(conn, customer), platform=True)
            try:
                conn.execute("""
                    INSERT INTO billing_plans(
                        id,slug,name,description,amount_minor,currency,billing_interval,
                        credits_per_period,seat_limit,is_public
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)
                """, (
                    plan_id, body.slug, body.name, body.description, body.amount_minor,
                    body.currency, body.billing_interval, body.credits_per_period,
                    body.seat_limit, int(body.is_public),
                ))
            except sqlite3.IntegrityError:
                raise HTTPException(409, "Plan slug already exists") from None
            conn.executemany("""
                INSERT INTO billing_plan_entitlements(plan_id,entitlement,limit_value)
                VALUES(?,?,?)
            """, [(plan_id, key, value) for key, value in body.entitlements.items()])
            row = _plan(conn, plan_id)
            return {"plan": _public_plan(conn, row)}

    @api.post("/billing/admin/plans/{plan_id}/deactivate")
    def deactivate_plan(plan_id: str, customer=current):
        accounts.require_admin(customer, platform=True)
        with database().transaction() as conn:
            accounts.require_admin(accounts.recheck(conn, customer), platform=True)
            if plan_id == "plan_free":
                raise HTTPException(409, "The onboarding plan cannot be deactivated")
            changed = conn.execute("""
                UPDATE billing_plans SET is_active=0,updated_at=unixepoch()
                WHERE id=? AND is_active=1
            """, (plan_id,)).rowcount
            if not changed:
                raise HTTPException(404, "Plan not found")
            return {"status": "deactivated"}

    @api.post("/billing/admin/reconcile")
    def reconcile(customer=current):
        accounts.require_admin(customer, platform=True)
        run_id = uuid.uuid4().hex
        with database().transaction() as conn:
            accounts.require_admin(accounts.recheck(conn, customer), platform=True)
            negative_balances = []
            for row in conn.execute("""
                SELECT DISTINCT owner_id FROM billing_credit_entries
            """):
                balance = _credit_balance(conn, row["owner_id"])
                if balance < 0:
                    negative_balances.append(row["owner_id"])
            missing_grants = conn.execute("""
                SELECT count(*) FROM billing_invoices i
                WHERE i.credits_granted>0 AND i.status IN ('paid','partially_refunded','refunded')
                  AND NOT EXISTS(
                    SELECT 1 FROM billing_credit_journals j
                    WHERE j.owner_id=i.owner_id AND j.idempotency_key='invoice:'||i.id||':grant'
                  )
            """).fetchone()[0]
            oversized_refunds = conn.execute("""
                SELECT count(*) FROM billing_invoices i
                WHERE (SELECT coalesce(sum(r.amount_minor),0) FROM billing_refunds r
                       WHERE r.owner_id=i.owner_id AND r.invoice_id=i.id AND r.status='processed')
                      > i.amount_minor
            """).fetchone()[0]
            over_seat = conn.execute("""
                SELECT count(*) FROM organizations o
                WHERE (SELECT count(*) FROM organization_members m
                       WHERE m.owner_id=o.owner_id AND m.organization_id=o.id) >
                      coalesce((
                        SELECT p.seat_limit FROM billing_subscriptions s
                        JOIN billing_plans p ON p.id=s.plan_id
                        WHERE s.owner_id=o.owner_id AND s.status IN ('active','trialing','past_due')
                        ORDER BY s.created_at DESC LIMIT 1
                      ),1)
            """).fetchone()[0]
            report = {
                "status": "healthy" if not (
                    negative_balances or missing_grants or oversized_refunds or over_seat
                ) else "attention_required",
                "negative_wallet_count": len(negative_balances),
                "invoices_missing_credit_grants": missing_grants,
                "refunds_exceeding_invoice_amount": oversized_refunds,
                "organizations_over_seat_limit": over_seat,
                "checked_at": int(time.time()),
                "automated_repairs": False,
            }
            conn.execute("""
                INSERT INTO billing_reconciliation_runs(id,owner_id,report_json)
                VALUES(?,?,?)
            """, (
                run_id, customer["id"],
                json.dumps(report, separators=(",", ":"), sort_keys=True),
            ))
            return {"id": run_id, "report": report}

    @api.get("/billing/admin/reconcile")
    def reconciliation_history(customer=current):
        accounts.require_admin(customer, platform=True)
        with database().read() as conn:
            rows = conn.execute("""
                SELECT id,report_json,created_at FROM billing_reconciliation_runs
                WHERE owner_id=? ORDER BY created_at DESC LIMIT 20
            """, (customer["id"],)).fetchall()
            return {
                "runs": [
                    {"id": row["id"], "report": json.loads(row["report_json"]),
                     "created_at": row["created_at"]}
                    for row in rows
                ]
            }

    @api.post("/billing/webhooks/{provider}")
    async def webhook(provider: str, request: Request):
        if provider != "mock":
            raise HTTPException(404, "Payment provider is not supported")
        if not mock_provider_enabled():
            raise HTTPException(503, "Payment processing is disabled")
        secret = os.getenv("NEX_BILLING_WEBHOOK_SECRET", "")
        if len(secret) < 32:
            raise HTTPException(503, "Payment webhook verification is not configured")
        raw = await request.body()
        signature = request.headers.get("x-nex-signature", "")
        expected = "sha256=" + hmac.new(
            secret.encode("utf-8"), raw, hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise HTTPException(401, "Invalid payment signature")
        try:
            parsed = json.loads(raw.decode("utf-8"))
            event = WebhookEnvelope.model_validate(parsed)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise HTTPException(422, "Invalid payment event") from None

        payload_hash = hashlib.sha256(raw).hexdigest()
        now = int(time.time())
        with database().transaction() as conn:
            prior = conn.execute("""
                SELECT payload_sha256,status FROM billing_webhook_events
                WHERE payment_provider=? AND provider_event_id=?
            """, (provider, event.id)).fetchone()
            if prior:
                if prior["payload_sha256"] != payload_hash:
                    raise HTTPException(409, "Payment event replay conflict")
                return {"status": prior["status"], "duplicate": True}

            if event.type == "checkout.completed":
                result = _handle_checkout_completed(conn, event.data, now)
                status = "processed"
            elif event.type == "invoice.paid":
                result = _handle_invoice_paid(conn, event.data, now)
                status = "processed"
            elif event.type == "refund.processed":
                result = _handle_refund_processed(conn, event.data, now)
                status = "processed"
            else:
                result = None
                status = "ignored"
            conn.execute("""
                INSERT INTO billing_webhook_events(
                    payment_provider,provider_event_id,event_type,payload_sha256,status,processed_at
                ) VALUES(?,?,?,?,?,?)
            """, (
                provider, event.id, event.type, payload_hash, status,
                now if status == "processed" else None,
            ))
            response = {"status": status, "duplicate": False}
            if result:
                response.update({
                    key: value for key, value in result.items()
                    if key in {"invoice_id", "refund_id"}
                })
            return response

    return api
