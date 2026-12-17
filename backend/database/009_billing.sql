-- Tenant-scoped SaaS plans, organizations, subscriptions and immutable credit
-- journal entries. Payment provider activity is recorded only after signature
-- verification by the application; no provider is enabled by this migration.
CREATE TABLE billing_plans (
    id TEXT PRIMARY KEY NOT NULL,
    slug TEXT NOT NULL UNIQUE CHECK(length(slug) BETWEEN 1 AND 64),
    name TEXT NOT NULL CHECK(length(trim(name)) BETWEEN 1 AND 100),
    description TEXT NOT NULL DEFAULT '' CHECK(length(description)<=1000),
    amount_minor INTEGER NOT NULL DEFAULT 0
        CHECK(typeof(amount_minor)='integer' AND amount_minor BETWEEN 0 AND 1000000000000),
    currency TEXT NOT NULL DEFAULT 'USD' CHECK(currency GLOB '[A-Z][A-Z][A-Z]'),
    billing_interval TEXT NOT NULL DEFAULT 'month'
        CHECK(billing_interval IN ('month','year','once')),
    credits_per_period INTEGER NOT NULL DEFAULT 0
        CHECK(typeof(credits_per_period)='integer' AND credits_per_period BETWEEN 0 AND 1000000000000),
    seat_limit INTEGER NOT NULL DEFAULT 1 CHECK(seat_limit BETWEEN 1 AND 1000000),
    is_public INTEGER NOT NULL DEFAULT 1 CHECK(is_public IN (0,1)),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
);

CREATE TABLE billing_plan_entitlements (
    plan_id TEXT NOT NULL REFERENCES billing_plans(id) ON DELETE CASCADE,
    entitlement TEXT NOT NULL CHECK(length(entitlement) BETWEEN 1 AND 80),
    limit_value INTEGER NOT NULL CHECK(limit_value BETWEEN 0 AND 1000000000000),
    PRIMARY KEY(plan_id,entitlement)
);

-- The zero-price plan creates an onboarding path without implying a payment or
-- granting credits. Paid prices and credit allowances remain operator-defined.
INSERT INTO billing_plans(
    id,slug,name,description,amount_minor,currency,billing_interval,
    credits_per_period,seat_limit,is_public,is_active
) VALUES(
    'plan_free','free','Free','No-cost workspace; paid limits and credits are operator-configured.',
    0,'USD','month',0,1,1,1
);
INSERT INTO billing_plan_entitlements(plan_id,entitlement,limit_value)
VALUES('plan_free','seats',1);

CREATE TABLE organizations (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL UNIQUE REFERENCES customers(id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK(length(trim(name)) BETWEEN 1 AND 120),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id)
);

CREATE TABLE organization_members (
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    organization_id TEXT NOT NULL,
    member_id TEXT NOT NULL UNIQUE REFERENCES customers(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK(role IN ('owner','billing_admin','member')),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,organization_id,member_id),
    FOREIGN KEY(owner_id,organization_id) REFERENCES organizations(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX organization_members_by_owner ON organization_members(owner_id,organization_id,role);

CREATE TABLE organization_invites (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    organization_id TEXT NOT NULL,
    email TEXT NOT NULL CHECK(length(email) BETWEEN 5 AND 254),
    role TEXT NOT NULL CHECK(role IN ('billing_admin','member')),
    token_hash TEXT NOT NULL UNIQUE CHECK(length(token_hash)=64),
    expires_at INTEGER NOT NULL,
    accepted_at INTEGER,
    accepted_by TEXT REFERENCES customers(id),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    FOREIGN KEY(owner_id,organization_id) REFERENCES organizations(owner_id,id) ON DELETE CASCADE,
    CHECK((accepted_at IS NULL AND accepted_by IS NULL) OR
          (accepted_at IS NOT NULL AND accepted_by IS NOT NULL))
);
CREATE INDEX organization_invites_by_owner ON organization_invites(owner_id,created_at DESC);

CREATE TABLE billing_subscriptions (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES billing_plans(id),
    status TEXT NOT NULL CHECK(status IN ('active','trialing','past_due','canceled','incomplete')),
    payment_provider TEXT NOT NULL DEFAULT 'disabled'
        CHECK(payment_provider IN ('disabled','mock','stripe','paypal')),
    external_subscription_id TEXT,
    current_period_start INTEGER NOT NULL,
    current_period_end INTEGER,
    cancel_at_period_end INTEGER NOT NULL DEFAULT 0 CHECK(cancel_at_period_end IN (0,1)),
    canceled_at INTEGER,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    UNIQUE(payment_provider,external_subscription_id),
    CHECK(current_period_end IS NULL OR current_period_end>current_period_start)
);
CREATE INDEX billing_subscriptions_by_owner ON billing_subscriptions(owner_id,status,created_at DESC);

CREATE TABLE billing_checkout_sessions (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL REFERENCES billing_plans(id),
    payment_provider TEXT NOT NULL CHECK(payment_provider IN ('mock','stripe','paypal')),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','completed','expired','cancelled')),
    expires_at INTEGER NOT NULL,
    completed_at INTEGER,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    CHECK((status='completed' AND completed_at IS NOT NULL) OR
          (status<>'completed' AND completed_at IS NULL))
);
CREATE INDEX billing_checkouts_by_owner ON billing_checkout_sessions(owner_id,status,created_at DESC);

CREATE TABLE billing_invoices (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    subscription_id TEXT NOT NULL,
    payment_provider TEXT NOT NULL CHECK(payment_provider IN ('disabled','mock','stripe','paypal')),
    provider_payment_id TEXT,
    status TEXT NOT NULL CHECK(status IN ('open','paid','past_due','void','partially_refunded','refunded')),
    amount_minor INTEGER NOT NULL CHECK(amount_minor BETWEEN 0 AND 1000000000000),
    currency TEXT NOT NULL CHECK(currency GLOB '[A-Z][A-Z][A-Z]'),
    credits_granted INTEGER NOT NULL DEFAULT 0 CHECK(credits_granted BETWEEN 0 AND 1000000000000),
    credits_reversed INTEGER NOT NULL DEFAULT 0 CHECK(credits_reversed BETWEEN 0 AND credits_granted),
    period_start INTEGER NOT NULL,
    period_end INTEGER,
    paid_at INTEGER,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    FOREIGN KEY(owner_id,subscription_id) REFERENCES billing_subscriptions(owner_id,id),
    UNIQUE(payment_provider,provider_payment_id),
    CHECK(period_end IS NULL OR period_end>period_start)
);
CREATE INDEX billing_invoices_by_owner ON billing_invoices(owner_id,created_at DESC);

CREATE TABLE billing_refunds (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    invoice_id TEXT NOT NULL,
    requested_by TEXT NOT NULL REFERENCES customers(id),
    payment_provider TEXT NOT NULL CHECK(payment_provider IN ('mock','stripe','paypal')),
    provider_refund_id TEXT,
    status TEXT NOT NULL DEFAULT 'requested'
        CHECK(status IN ('requested','processed','failed','rejected')),
    amount_minor INTEGER NOT NULL CHECK(amount_minor BETWEEN 1 AND 1000000000000),
    credits_reversed INTEGER NOT NULL DEFAULT 0 CHECK(credits_reversed BETWEEN 0 AND 1000000000000),
    reason TEXT NOT NULL DEFAULT '' CHECK(length(reason)<=500),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    processed_at INTEGER,
    UNIQUE(owner_id,id),
    FOREIGN KEY(owner_id,invoice_id) REFERENCES billing_invoices(owner_id,id),
    UNIQUE(payment_provider,provider_refund_id)
);

CREATE TABLE billing_webhook_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    payment_provider TEXT NOT NULL CHECK(payment_provider IN ('mock','stripe','paypal')),
    provider_event_id TEXT NOT NULL CHECK(length(provider_event_id) BETWEEN 1 AND 200),
    event_type TEXT NOT NULL CHECK(length(event_type) BETWEEN 1 AND 100),
    payload_sha256 TEXT NOT NULL CHECK(length(payload_sha256)=64),
    status TEXT NOT NULL CHECK(status IN ('processed','ignored')),
    received_at INTEGER NOT NULL DEFAULT (unixepoch()),
    processed_at INTEGER,
    UNIQUE(payment_provider,provider_event_id),
    CHECK((status='processed' AND processed_at IS NOT NULL) OR
          (status='ignored' AND processed_at IS NULL))
);

-- Each row is a balanced double-entry transfer: the same positive amount is
-- debited from one account and credited to another. Wallet balance is derived
-- from entries and is never stored as mutable customer state.
CREATE TABLE billing_credit_journals (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL CHECK(length(idempotency_key) BETWEEN 1 AND 200),
    event_type TEXT NOT NULL
        CHECK(event_type IN ('plan_grant','usage','refund','operator_adjustment')),
    reference_id TEXT,
    description TEXT NOT NULL DEFAULT '' CHECK(length(description)<=300),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    UNIQUE(owner_id,idempotency_key)
);
CREATE INDEX billing_journals_by_owner ON billing_credit_journals(owner_id,created_at DESC);

CREATE TABLE billing_credit_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    journal_id TEXT NOT NULL,
    entry_number INTEGER NOT NULL DEFAULT 1 CHECK(entry_number BETWEEN 1 AND 100),
    debit_account TEXT NOT NULL CHECK(debit_account IN
        ('platform_issuance','customer_wallet','usage_expense','refund_reserve','operator_adjustment')),
    credit_account TEXT NOT NULL CHECK(credit_account IN
        ('platform_issuance','customer_wallet','usage_expense','refund_reserve','operator_adjustment')),
    amount INTEGER NOT NULL CHECK(typeof(amount)='integer' AND amount BETWEEN 1 AND 1000000000000),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    CHECK(debit_account<>credit_account),
    UNIQUE(owner_id,journal_id,entry_number),
    FOREIGN KEY(owner_id,journal_id) REFERENCES billing_credit_journals(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX billing_credit_entries_by_owner ON billing_credit_entries(owner_id,id DESC);

CREATE TABLE billing_usage_events (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL CHECK(length(idempotency_key) BETWEEN 1 AND 200),
    category TEXT NOT NULL CHECK(length(category) BETWEEN 1 AND 80),
    quantity INTEGER NOT NULL CHECK(quantity BETWEEN 0 AND 1000000000000),
    unit TEXT NOT NULL CHECK(length(unit) BETWEEN 1 AND 32),
    cost_micros INTEGER CHECK(cost_micros IS NULL OR cost_micros BETWEEN 0 AND 1000000000000),
    details_json TEXT NOT NULL DEFAULT '{}'
        CHECK(json_valid(details_json) AND json_type(details_json)='object' AND length(details_json)<=4096),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,idempotency_key)
);
CREATE INDEX billing_usage_by_owner ON billing_usage_events(owner_id,created_at DESC);

CREATE TABLE billing_notifications (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=32),
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    recipient_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(length(kind) BETWEEN 1 AND 64),
    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 120),
    detail TEXT NOT NULL DEFAULT '' CHECK(length(detail)<=500),
    read_at INTEGER,
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX billing_notifications_by_recipient
    ON billing_notifications(owner_id,recipient_id,created_at DESC);

CREATE TABLE billing_reconciliation_runs (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id),
    report_json TEXT NOT NULL
        CHECK(json_valid(report_json) AND json_type(report_json)='object' AND length(report_json)<=16000),
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX billing_reconciliation_by_admin
    ON billing_reconciliation_runs(owner_id,created_at DESC);

CREATE TRIGGER billing_subscription_identity BEFORE UPDATE ON billing_subscriptions
WHEN NEW.id<>OLD.id OR NEW.owner_id<>OLD.owner_id OR NEW.plan_id<>OLD.plan_id
  OR NEW.payment_provider<>OLD.payment_provider
  OR NEW.external_subscription_id IS NOT OLD.external_subscription_id
  OR NOT (
       NEW.status=OLD.status
       OR (OLD.status='incomplete' AND NEW.status IN ('active','past_due','canceled'))
       OR (OLD.status='trialing' AND NEW.status IN ('active','past_due','canceled'))
       OR (OLD.status='active' AND NEW.status IN ('past_due','canceled'))
       OR (OLD.status='past_due' AND NEW.status IN ('active','canceled'))
  )
BEGIN
    SELECT RAISE(ABORT,'Invalid subscription transition');
END;

CREATE TRIGGER billing_checkout_identity BEFORE UPDATE ON billing_checkout_sessions
WHEN NEW.id<>OLD.id OR NEW.owner_id<>OLD.owner_id OR NEW.plan_id<>OLD.plan_id
  OR NEW.payment_provider<>OLD.payment_provider OR NEW.expires_at<>OLD.expires_at
  OR NOT (
       NEW.status=OLD.status
       OR (OLD.status='pending' AND NEW.status IN ('completed','expired','cancelled'))
  )
BEGIN
    SELECT RAISE(ABORT,'Invalid checkout transition');
END;

CREATE TRIGGER billing_journal_immutable BEFORE UPDATE ON billing_credit_journals BEGIN
    SELECT RAISE(ABORT,'Credit journals are immutable');
END;
CREATE TRIGGER billing_entry_immutable BEFORE UPDATE ON billing_credit_entries BEGIN
    SELECT RAISE(ABORT,'Credit entries are immutable');
END;
CREATE TRIGGER billing_journal_no_delete BEFORE DELETE ON billing_credit_journals BEGIN
    SELECT RAISE(ABORT,'Credit journals are append-only');
END;
CREATE TRIGGER billing_entry_no_delete BEFORE DELETE ON billing_credit_entries BEGIN
    SELECT RAISE(ABORT,'Credit entries are append-only');
END;

CREATE TRIGGER organization_owner_membership BEFORE INSERT ON organization_members
WHEN NOT EXISTS (
    SELECT 1 FROM organizations o
    WHERE o.id=NEW.organization_id AND o.owner_id=NEW.owner_id
) OR (NEW.role='owner' AND NEW.member_id<>NEW.owner_id)
  OR (NEW.member_id=NEW.owner_id AND NEW.role<>'owner')
BEGIN
    SELECT RAISE(ABORT,'Invalid organization membership');
END;

CREATE TRIGGER organization_membership_identity BEFORE UPDATE ON organization_members
WHEN NEW.owner_id<>OLD.owner_id OR NEW.organization_id<>OLD.organization_id
  OR NEW.member_id<>OLD.member_id
  OR (OLD.role='owner' AND NEW.role<>'owner')
BEGIN
    SELECT RAISE(ABORT,'Organization membership identity is immutable');
END;

CREATE TRIGGER billing_invoice_identity BEFORE UPDATE ON billing_invoices
WHEN NEW.id<>OLD.id OR NEW.owner_id<>OLD.owner_id
  OR NEW.subscription_id<>OLD.subscription_id
  OR NEW.payment_provider<>OLD.payment_provider
  OR NEW.provider_payment_id IS NOT OLD.provider_payment_id
  OR NEW.amount_minor<>OLD.amount_minor OR NEW.currency<>OLD.currency
  OR NEW.credits_granted<>OLD.credits_granted
  OR NEW.period_start<>OLD.period_start OR NEW.period_end IS NOT OLD.period_end
  OR NOT (
       NEW.status=OLD.status
       OR (OLD.status='open' AND NEW.status IN ('paid','past_due','void'))
       OR (OLD.status='past_due' AND NEW.status IN ('paid','void'))
       OR (OLD.status='paid' AND NEW.status IN ('partially_refunded','refunded'))
       OR (OLD.status='partially_refunded' AND NEW.status='refunded')
  )
BEGIN
    SELECT RAISE(ABORT,'Invalid invoice transition');
END;

CREATE TRIGGER billing_refund_requester BEFORE INSERT ON billing_refunds
WHEN NEW.requested_by<>NEW.owner_id AND NOT EXISTS (
    SELECT 1 FROM organization_members m
    WHERE m.owner_id=NEW.owner_id AND m.member_id=NEW.requested_by
)
BEGIN
    SELECT RAISE(ABORT,'Refund requester is outside the billing organization');
END;

CREATE TRIGGER billing_refund_identity BEFORE UPDATE ON billing_refunds
WHEN NEW.id<>OLD.id OR NEW.owner_id<>OLD.owner_id
  OR NEW.invoice_id<>OLD.invoice_id OR NEW.requested_by<>OLD.requested_by
  OR NEW.payment_provider<>OLD.payment_provider OR NEW.amount_minor<>OLD.amount_minor
  OR NEW.reason<>OLD.reason OR NEW.created_at<>OLD.created_at
  OR NOT (
       NEW.status=OLD.status
       OR (OLD.status='requested' AND NEW.status IN ('processed','failed','rejected'))
  )
BEGIN
    SELECT RAISE(ABORT,'Invalid refund transition');
END;
