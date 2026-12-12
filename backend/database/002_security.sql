CREATE TABLE pairing_codes (
    code_hash TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL
);
CREATE INDEX pairing_by_owner ON pairing_codes(owner_id, expires_at);

CREATE TABLE devices (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id),
    device_id TEXT NOT NULL,
    device_name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'revoked')),
    created_at REAL NOT NULL,
    last_seen REAL,
    revoked_at REAL,
    UNIQUE(owner_id, device_id)
);
CREATE INDEX devices_by_owner ON devices(owner_id, created_at DESC);

CREATE TABLE rate_limit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    identifier_hash TEXT NOT NULL,
    attempted_at REAL NOT NULL
);
CREATE INDEX rate_limit_lookup ON rate_limit_events(scope, identifier_hash, attempted_at);
CREATE INDEX rate_limit_expiry ON rate_limit_events(attempted_at);

CREATE TABLE approval_requests (
    request_id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id),
    action TEXT NOT NULL,
    category TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','approved','denied','consumed','expired')),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    UNIQUE(owner_id, request_id, action)
);
CREATE INDEX approval_by_owner ON approval_requests(owner_id, created_at);

CREATE TABLE approval_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    action TEXT NOT NULL,
    event TEXT NOT NULL CHECK(event IN ('pending','approved','denied','consumed','expired')),
    created_at REAL NOT NULL,
    FOREIGN KEY(owner_id, request_id, action)
        REFERENCES approval_requests(owner_id, request_id, action),
    UNIQUE(owner_id, request_id, event)
);
CREATE INDEX approval_audit_by_owner ON approval_audit(owner_id, id);

CREATE TRIGGER approval_transition BEFORE UPDATE ON approval_requests
WHEN NEW.request_id <> OLD.request_id OR NEW.owner_id <> OLD.owner_id
  OR NEW.action <> OLD.action OR NEW.category <> OLD.category
  OR NEW.fingerprint <> OLD.fingerprint OR NEW.expires_at <> OLD.expires_at
  OR NOT ((OLD.status = 'pending' AND NEW.status IN ('approved','denied','expired'))
       OR (OLD.status = 'approved' AND NEW.status IN ('consumed','expired')))
BEGIN
    SELECT RAISE(ABORT, 'Invalid approval transition');
END;

CREATE TABLE audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL REFERENCES customers(id),
    event TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX audit_by_owner ON audit_events(owner_id, id DESC);

CREATE TRIGGER disable_access AFTER UPDATE OF is_active ON customers
WHEN NEW.is_active = 0 BEGIN
    UPDATE devices SET status = 'revoked', revoked_at = unixepoch()
        WHERE owner_id = NEW.id AND status = 'active';
    UPDATE pairing_codes SET used_at = unixepoch() WHERE owner_id = NEW.id AND used_at IS NULL;
    INSERT INTO approval_audit(request_id, owner_id, action, event, created_at)
        SELECT request_id, owner_id, action, 'expired', unixepoch() FROM approval_requests
        WHERE owner_id = NEW.id AND status IN ('pending','approved');
    UPDATE approval_requests SET status = 'expired'
        WHERE owner_id = NEW.id AND status IN ('pending','approved');
END;
