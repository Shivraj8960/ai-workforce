-- Idempotent, non-sensitive records for provider request construction tests.
-- Network attempts are structurally impossible in this ledger.
CREATE TABLE billing_synthetic_provider_intents (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=32),
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK(provider IN ('stripe','razorpay')),
    operation TEXT NOT NULL
        CHECK(operation IN ('checkout','refund','subscription_cancel')),
    idempotency_key TEXT NOT NULL CHECK(length(idempotency_key) BETWEEN 1 AND 200),
    request_sha256 TEXT NOT NULL CHECK(
        length(request_sha256)=64 AND request_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    state TEXT NOT NULL DEFAULT 'not_submitted' CHECK(state='not_submitted'),
    network_attempts INTEGER NOT NULL DEFAULT 0 CHECK(network_attempts=0),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    UNIQUE(owner_id,provider,operation,idempotency_key)
);

CREATE INDEX billing_synthetic_intents_by_owner
    ON billing_synthetic_provider_intents(owner_id,created_at DESC);

CREATE TRIGGER billing_synthetic_intents_immutable
BEFORE UPDATE ON billing_synthetic_provider_intents
BEGIN
    SELECT RAISE(ABORT, 'Synthetic provider intents are immutable');
END;
