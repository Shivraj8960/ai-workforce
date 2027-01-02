-- What AI calls cost each paying account in a month, and the limits on it.
CREATE TABLE ai_spending_limits (
    owner_id TEXT PRIMARY KEY NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    customer_micros INTEGER CHECK(customer_micros IS NULL OR customer_micros BETWEEN 0 AND 1000000000000),
    platform_micros INTEGER CHECK(platform_micros IS NULL OR platform_micros BETWEEN 0 AND 1000000000000),
    noticed_month TEXT CHECK(noticed_month IS NULL OR length(noticed_month)=7),
    noticed_level INTEGER NOT NULL DEFAULT 0 CHECK(noticed_level IN (0,1,2)),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
);

-- One row for each call. It holds the highest expected cost until the real cost is known.
-- A cost that stays NULL is a call at a price that nobody configured.
CREATE TABLE ai_spending (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    member_id TEXT NOT NULL REFERENCES customers(id),
    month TEXT NOT NULL CHECK(length(month)=7),
    kind TEXT NOT NULL CHECK(length(kind) BETWEEN 1 AND 40),
    cost_micros INTEGER CHECK(cost_micros IS NULL OR cost_micros>=0),
    platform_micros INTEGER CHECK(platform_micros IS NULL OR platform_micros>=0),
    settled INTEGER NOT NULL DEFAULT 0 CHECK(settled IN (0,1)),
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX ai_spending_by_month
    ON ai_spending(owner_id,month,settled,member_id,cost_micros,platform_micros);
