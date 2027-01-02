"""What AI calls cost each customer in a month, and the limits on it.

The account that pays, a team's owner, has up to two limits: its own, and one from the operator for
calls with the operator's keys. Every call first holds its highest expected cost in the same
transaction that checks the limits, so that calls at the same time cannot pass a limit together.
"""

import logging
import os
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

log = logging.getLogger("nex.spending")
MAX_LIMIT = 1_000_000_000_000
NEAR = 80  # Percent of a limit at which the customer is warned.
USEFUL_OUTPUT = 2048  # A shorter answer than this is not worth paying for.
MESSAGES = {
    "spending_limit": (
        "This month's AI spending limit is reached. Work can continue next month, "
        "or as soon as the limit is raised."
    ),
    "spending_held": (
        "Work that is running may need the rest of this month's AI spending limit. "
        "Try again when it has finished."
    ),
    "unpriced_model": (
        "A monthly AI spending limit is set, so a model without a known price cannot be used. "
        "Choose a model with a price under AI Models."
    ),
}
# Outcomes for which no provider charges: the request was refused, or never sent.
_FREE = frozenset({
    "authentication", "rate_limited", "quota_exhausted", "temporary", "request_rejected", "configuration", "circuit_open",
    "model_unavailable", "invalid_request", "input_limit", "unsent", "no_eligible_model", "manual_model_required",
    "provider_paused", "agent_unavailable", "unsupported_capability", "external_context_not_authorized",
    *MESSAGES,
})


class SpendingLimit(Exception):
    """A call that the limits do not allow. The text is for the customer."""

    def __init__(self, code):
        super().__init__(MESSAGES[code])
        self.code = code


@dataclass(frozen=True)
class Rate:
    """Micro-dollars for a million tokens, or None when nobody configured a price."""
    input: int | None
    output: int | None
    server: bool = True  # The operator's key pays, not the customer's own.

    @property
    def known(self):
        return self.input is not None and self.output is not None

    def cost(self, input_tokens, output_tokens):
        if not self.known:
            return None
        return -(-(max(0, input_tokens) * self.input + max(0, output_tokens) * self.output) // 1_000_000)


@dataclass(frozen=True)
class Limits:
    payer: str
    customer: int | None
    platform: int | None


@dataclass(frozen=True)
class Hold:
    output_tokens: int
    cost: int | None
    platform: int | None


def default_limit(env=None):
    """The operator's limit for every customer without one of their own, in micro-dollars."""
    value = (os.environ if env is None else env).get("NEX_AI_MONTHLY_LIMIT_USD", "").strip()
    if not value:
        return None
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError("NEX_AI_MONTHLY_LIMIT_USD must be an amount in US dollars") from None
    if not amount.is_finite() or not 0 <= amount * 1_000_000 <= MAX_LIMIT:
        raise ValueError("NEX_AI_MONTHLY_LIMIT_USD must be between 0 and 1000000")
    return int(amount * 1_000_000)


def limits(conn, owner):
    from billing import _billing_owner

    payer = _billing_owner(conn, owner)
    row = conn.execute("""
        SELECT customer_micros,platform_micros FROM ai_spending_limits WHERE owner_id=?
    """, (payer,)).fetchone()
    platform = row["platform_micros"] if row else None
    return Limits(payer, row["customer_micros"] if row else None,
                  platform if platform is not None else default_limit())


def spent(conn, payer):
    """This month in UTC. Held costs of running calls are part of the totals."""
    return conn.execute("""
        SELECT coalesce(sum(cost_micros),0) customer,coalesce(sum(platform_micros),0) platform,
               coalesce(sum(CASE WHEN settled=0 THEN cost_micros END),0) customer_held,
               coalesce(sum(CASE WHEN settled=0 THEN platform_micros END),0) platform_held,
               coalesce(sum(settled=1 AND cost_micros IS NULL),0) unknown
        FROM ai_spending WHERE owner_id=? AND month=strftime('%Y-%m','now')
    """, (payer,)).fetchone()


def _rooms(limit, used, rates):
    """For each limit that applies: the rates it covers, what is left, and what running work holds."""
    rooms = []
    if limit.customer is not None:
        rooms.append((rates, limit.customer - used["customer"], used["customer_held"]))
    server = [rate for rate in rates if rate.server]
    if limit.platform is not None and server:
        rooms.append((server, limit.platform - used["platform"], used["platform_held"]))
    return rooms


def _highest(rates, input_tokens, output_tokens):
    costs = [rate.cost(input_tokens, output_tokens) for rate in rates]
    return None if None in costs else max(costs, default=0)


def _refusal(rooms, input_tokens, output_tokens):
    for covered, left, held in rooms:
        needed = _highest(covered, input_tokens, min(output_tokens, USEFUL_OUTPUT))
        if needed is None:
            return "unpriced_model"
        if needed > max(0, left):
            return "spending_held" if needed <= left + held else "spending_limit"
    return None


def refusal(limit, used, rate, input_tokens, output_tokens=None):
    """Why a model cannot be used within the limits, or None."""
    return _refusal(_rooms(limit, used, [rate]), input_tokens, output_tokens or USEFUL_OUTPUT)


def fit(conn, owner, rates, input_tokens, output_tokens):
    """What a call may cost at most. Shortens a long answer to the money that is left."""
    limit = limits(conn, owner)
    rates = list(rates)
    rooms = _rooms(limit, spent(conn, limit.payer), rates)
    reason = _refusal(rooms, input_tokens, output_tokens)
    if reason:
        raise SpendingLimit(reason)
    for covered, left, _ in rooms:
        for rate in covered:
            if rate.output:
                # Rounding up can add one micro-dollar, so one is kept back.
                room = (left - 1) * 1_000_000 - input_tokens * rate.input
                output_tokens = max(min(output_tokens, USEFUL_OUTPUT), min(output_tokens, room // rate.output))
    if not rooms:
        return Hold(output_tokens, None, None)
    return Hold(output_tokens, _highest(rates, input_tokens, output_tokens),
                _highest([rate for rate in rates if rate.server], input_tokens, output_tokens))


def hold(conn, owner, kind, amount):
    """Record a call before it is made. Returns its number, or None for a deleted account."""
    row = conn.execute("""
        INSERT INTO ai_spending(owner_id,member_id,month,kind,cost_micros,platform_micros)
        VALUES (?,?,strftime('%Y-%m','now'),?,?,?) RETURNING id
    """, (limits(conn, owner).payer, owner, kind[:40], amount.cost, amount.platform)).fetchall()
    return row[0]["id"] if row else None


def priced(info, rates, input_tokens, output_tokens):
    """Add to a provider's report what the calls in it cost, as far as anyone can know."""
    rate = rates.get(info.get("provider"))
    if rate is None:
        return info
    amount = 0
    # Nobody reports the usage of an attempt that broke off. It counts as a full answer.
    unclear = info.get("uncertain_attempts", 0)
    if unclear:
        amount = rate.cost(input_tokens, output_tokens)
        amount = None if amount is None else amount * unclear
    if info.get("outcome") == "completed":
        known = rate.cost(info.get("input_tokens", 0), info.get("output_tokens", 0))
        amount = None if amount is None or known is None else amount + known
    return {**info, "spent_micros": amount, "server_key": rate.server}


def free(info):
    """Whether a provider surely charges nothing for this call."""
    return info.get("outcome") in _FREE and not info.get("uncertain_attempts")


def settle(conn, number, reports):
    """Replace the held cost of a call by its real cost. Without one, the held cost stays."""
    if number is None:
        return
    row = conn.execute("""
        SELECT owner_id,cost_micros,platform_micros FROM ai_spending WHERE id=? AND settled=0
    """, (number,)).fetchone()
    if not row:
        return
    total = platform = 0
    for info in reports:
        amount = info.get("spent_micros")
        if "spent_micros" not in info and info.get("outcome") in _FREE:
            amount = 0
        if amount is None:
            total, platform = row["cost_micros"], row["platform_micros"]
            break
        total += amount
        platform += amount if info.get("server_key", True) else 0
    conn.execute("""
        UPDATE ai_spending SET cost_micros=?,platform_micros=?,settled=1 WHERE id=?
    """, (total, platform, number))
    _notice(conn, limits(conn, row["owner_id"]))


def refused(conn, owner):
    """Tell the customer that the limit stopped their work."""
    _notice(conn, limits(conn, owner), stopped=True)


def _dollars(micros):
    return f"${micros / 1_000_000:,.2f}"


def _level(limit, used, stopped=False):
    """0, 1 for near a limit or 2 for reached, with the amounts of the limit that is closest."""
    pairs = [(used[name], value) for name, value in
             (("customer", limit.customer), ("platform", limit.platform)) if value is not None]
    if not pairs:
        return 0, 0, 0
    amount, value = max(pairs, key=lambda pair: (pair[0] / pair[1]) if pair[1] else float("inf"))
    level = 2 if stopped or amount >= value else 1 if amount * 100 >= value * NEAR else 0
    return level, amount, value


def _notice(conn, limit, stopped=False):
    """At most one warning and one stop notice in a month, to the people who manage the money."""
    level, amount, value = _level(limit, spent(conn, limit.payer), stopped)
    if not level or (not stopped and not amount):
        return
    changed = conn.execute("""
        INSERT INTO ai_spending_limits(owner_id,noticed_month,noticed_level)
        VALUES (?,strftime('%Y-%m','now'),?)
        ON CONFLICT(owner_id) DO UPDATE SET noticed_month=excluded.noticed_month,
            noticed_level=excluded.noticed_level
        WHERE ai_spending_limits.noticed_month IS NOT excluded.noticed_month
           OR ai_spending_limits.noticed_level<excluded.noticed_level
    """, (limit.payer, level)).rowcount
    if not changed:
        return
    kind, title, detail = (
        ("ai_spending_reached", "Your monthly AI spending limit is reached",
         f"{_dollars(amount)} of {_dollars(value)} is used. New AI work stops until next month, "
         "or until the limit is raised.")
        if level == 2 else
        ("ai_spending_near", "Your monthly AI spending limit is almost reached",
         f"{_dollars(amount)} of {_dollars(value)} is used. New AI work stops when the limit is reached."))
    managers = {limit.payer} | {row["member_id"] for row in conn.execute("""
        SELECT member_id FROM organization_members WHERE owner_id=? AND role IN ('owner','billing_admin')
    """, (limit.payer,))}
    for manager in sorted(managers):
        conn.execute("""
            INSERT INTO billing_notifications(id,owner_id,recipient_id,kind,title,detail) VALUES (?,?,?,?,?,?)
        """, (uuid.uuid4().hex, limit.payer, manager, kind, title, detail))


@dataclass
class Meter:
    output_tokens: int
    rates: dict
    input_tokens: int
    reports: list = field(default_factory=list)

    def observe(self, info):
        info = priced(info, self.rates, self.input_tokens, self.output_tokens)
        self.reports.append(info)
        return info


@contextmanager
def metered(db, owner, kind, rates, input_tokens, output_tokens):
    """Hold the cost of a call, run it, and record what it cost.

    rates maps each provider that may answer to its Rate. The caller passes every report of a
    provider to observe(), and must not ask for more than output_tokens.
    """
    try:
        with db.transaction() as conn:
            amount = fit(conn, owner, rates.values(), input_tokens, output_tokens)
            number = hold(conn, owner, kind, amount)
    except SpendingLimit as exc:
        if exc.code == "spending_limit":
            with db.transaction() as conn:
                refused(conn, owner)
        raise
    meter = Meter(amount.output_tokens, rates, input_tokens)
    try:
        yield meter
    finally:
        try:
            with db.transaction() as conn:
                settle(conn, number, meter.reports)
        except sqlite3.Error:
            # The answer is there and paid for. Its held cost keeps counting.
            log.exception("Could not record the cost of an AI call")


def status(conn, actor):
    """This month's spending, as far as this person may see it."""
    from billing import _can_manage_billing

    limit = limits(conn, actor)
    used = spent(conn, limit.payer)
    level = _level(limit, used)[0]
    manages = _can_manage_billing(conn, actor, limit.payer)
    own = conn.execute("""
        SELECT coalesce(sum(cost_micros),0) cost,coalesce(sum(settled=1 AND cost_micros IS NULL),0) unknown
        FROM ai_spending WHERE owner_id=? AND month=strftime('%Y-%m','now') AND member_id=?
    """, (limit.payer, actor)).fetchone()
    return {
        "month": conn.execute("SELECT strftime('%Y-%m','now')").fetchone()[0],
        "state": ("ok", "near", "reached")[level],
        "limited": limit.customer is not None or limit.platform is not None,
        "team": limit.payer != actor,
        "can_change": manages,
        "own_micros": own["cost"],
        # The team's amounts are for the people who manage its money.
        "spent_micros": used["customer"] if manages else own["cost"],
        "held_micros": used["customer_held"] if manages else None,
        "unknown_cost_calls": used["unknown"] if manages else own["unknown"],
        "limit_micros": limit.customer if manages else None,
        "platform_limit_micros": limit.platform if manages else None,
        "platform_spent_micros": used["platform"] if manages else None,
    }


def set_limit(conn, payer, column, micros):
    if column not in ("customer_micros", "platform_micros"):
        raise ValueError("Unknown limit")
    # A new limit starts with new warnings.
    conn.execute(f"""
        INSERT INTO ai_spending_limits(owner_id,{column}) VALUES (?,?)
        ON CONFLICT(owner_id) DO UPDATE SET {column}=excluded.{column},noticed_month=NULL,
            noticed_level=0,updated_at=unixepoch()
    """, (payer, micros))
