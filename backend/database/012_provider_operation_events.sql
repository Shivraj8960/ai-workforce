-- Append-only, tenant-scoped state transitions for synthetic provider
-- operations. This table stores correlation identifiers and digests only.
CREATE TABLE billing_provider_operation_events (
    id TEXT PRIMARY KEY NOT NULL CHECK(
        length(id)=32 AND id NOT GLOB '*[^0-9a-f]*'
    ),
    owner_id TEXT NOT NULL REFERENCES customers(id),
    provider TEXT NOT NULL CHECK(provider IN ('stripe','razorpay')),
    operation TEXT NOT NULL
        CHECK(operation IN ('checkout','refund','subscription_cancel')),
    checkout_id TEXT,
    subscription_id TEXT,
    refund_id TEXT,
    sequence INTEGER NOT NULL CHECK(sequence BETWEEN 1 AND 1000000),
    idempotency_key_sha256 TEXT NOT NULL CHECK(
        length(idempotency_key_sha256)=64
        AND idempotency_key_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    request_sha256 TEXT NOT NULL CHECK(
        length(request_sha256)=64 AND request_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    status TEXT NOT NULL
        CHECK(status IN ('prepared','pending','succeeded','failed','cancelled','unknown')),
    source TEXT NOT NULL
        CHECK(source IN ('application','synthetic_transport','verified_webhook','reconciliation')),
    event_type TEXT NOT NULL CHECK(length(event_type) BETWEEN 1 AND 100),
    provider_resource_id TEXT CHECK(
        provider_resource_id IS NULL OR (
            length(provider_resource_id) BETWEEN 1 AND 128
            AND provider_resource_id NOT GLOB '*[^A-Za-z0-9_]*'
        )
    ),
    provider_event_id TEXT CHECK(
        provider_event_id IS NULL OR (
            length(provider_event_id) BETWEEN 1 AND 200
            AND provider_event_id NOT GLOB '*[^A-Za-z0-9_.:-]*'
        )
    ),
    payload_sha256 TEXT CHECK(
        payload_sha256 IS NULL OR (
            length(payload_sha256)=64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*'
        )
    ),
    network_attempts INTEGER NOT NULL DEFAULT 0 CHECK(network_attempts=0),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    UNIQUE(owner_id,provider,operation,idempotency_key_sha256,sequence),
    UNIQUE(provider,provider_event_id),
    FOREIGN KEY(owner_id,checkout_id)
        REFERENCES billing_checkout_sessions(owner_id,id),
    FOREIGN KEY(owner_id,subscription_id)
        REFERENCES billing_subscriptions(owner_id,id),
    FOREIGN KEY(owner_id,refund_id)
        REFERENCES billing_refunds(owner_id,id),
    CHECK(
        (operation='checkout' AND checkout_id IS NOT NULL
            AND subscription_id IS NULL AND refund_id IS NULL)
        OR (operation='subscription_cancel' AND subscription_id IS NOT NULL
            AND checkout_id IS NULL AND refund_id IS NULL)
        OR (operation='refund' AND refund_id IS NOT NULL
            AND checkout_id IS NULL AND subscription_id IS NULL)
    ),
    CHECK((provider_event_id IS NULL AND payload_sha256 IS NULL) OR
          (provider_event_id IS NOT NULL AND payload_sha256 IS NOT NULL))
);

CREATE INDEX billing_provider_events_by_owner
    ON billing_provider_operation_events(owner_id,created_at DESC);
CREATE INDEX billing_provider_events_by_checkout
    ON billing_provider_operation_events(owner_id,checkout_id,sequence DESC);
CREATE INDEX billing_provider_events_by_subscription
    ON billing_provider_operation_events(owner_id,subscription_id,sequence DESC);
CREATE INDEX billing_provider_events_by_refund
    ON billing_provider_operation_events(owner_id,refund_id,sequence DESC);

CREATE TRIGGER billing_provider_operation_transition
BEFORE INSERT ON billing_provider_operation_events
BEGIN
    SELECT CASE
        WHEN NEW.sequence=1 AND NEW.status<>'prepared'
        THEN RAISE(ABORT,'Provider operation must start prepared')
        WHEN NEW.sequence>1 AND NOT EXISTS (
            SELECT 1
            FROM billing_provider_operation_events previous
            WHERE previous.owner_id=NEW.owner_id
              AND previous.provider=NEW.provider
              AND previous.operation=NEW.operation
              AND previous.idempotency_key_sha256=NEW.idempotency_key_sha256
              AND previous.sequence=NEW.sequence-1
              AND previous.request_sha256=NEW.request_sha256
              AND previous.checkout_id IS NEW.checkout_id
              AND previous.subscription_id IS NEW.subscription_id
              AND previous.refund_id IS NEW.refund_id
              AND previous.network_attempts=0
              AND (
                  (previous.status='prepared' AND NEW.status IN
                      ('pending','succeeded','failed','cancelled','unknown'))
                  OR (previous.status='pending' AND NEW.status IN
                      ('pending','succeeded','failed','cancelled','unknown'))
                  OR (previous.status='unknown' AND NEW.status IN
                      ('pending','succeeded','failed','cancelled'))
              )
        )
        THEN RAISE(ABORT,'Invalid provider operation transition')
    END;
END;

CREATE TRIGGER billing_provider_operation_immutable_update
BEFORE UPDATE ON billing_provider_operation_events
BEGIN
    SELECT RAISE(ABORT,'Provider operation events are append-only');
END;

CREATE TRIGGER billing_provider_operation_immutable_delete
BEFORE DELETE ON billing_provider_operation_events
BEGIN
    SELECT RAISE(ABORT,'Provider operation events are append-only');
END;
