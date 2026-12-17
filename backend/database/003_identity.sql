-- Existing accounts keep access without making a false verification claim.
ALTER TABLE customers ADD COLUMN email_verified_at INTEGER;
ALTER TABLE customers ADD COLUMN verification_required INTEGER NOT NULL DEFAULT 0
    CHECK(verification_required IN (0, 1));

CREATE TRIGGER customer_role_insert BEFORE INSERT ON customers
WHEN NEW.role NOT IN ('customer','workspace_admin','platform_admin') BEGIN
    SELECT RAISE(ABORT, 'Invalid account role');
END;
CREATE TRIGGER customer_role_update BEFORE UPDATE OF role ON customers
WHEN NEW.role NOT IN ('customer','workspace_admin','platform_admin') BEGIN
    SELECT RAISE(ABORT, 'Invalid account role');
END;

CREATE TABLE sessions (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id),
    access_id TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    expires_at INTEGER NOT NULL CHECK(expires_at > created_at),
    revoked_at INTEGER,
    UNIQUE(owner_id, id)
);
CREATE INDEX sessions_by_owner ON sessions(owner_id, revoked_at, expires_at);
CREATE INDEX sessions_expiry ON sessions(expires_at);

-- Keep used digests until the absolute session deadline for replay detection.
CREATE TABLE refresh_tokens (
    digest BLOB PRIMARY KEY NOT NULL CHECK(length(digest)=32),
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    issued_at INTEGER NOT NULL,
    used_at INTEGER,
    FOREIGN KEY(owner_id, session_id) REFERENCES sessions(owner_id, id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX current_refresh ON refresh_tokens(owner_id,session_id) WHERE used_at IS NULL;
CREATE INDEX refresh_by_session ON refresh_tokens(owner_id,session_id);

CREATE TABLE account_tokens (
    digest BLOB PRIMARY KEY NOT NULL CHECK(length(digest)=32),
    owner_id TEXT NOT NULL REFERENCES customers(id),
    purpose TEXT NOT NULL CHECK(purpose IN ('verify','reset')),
    expires_at INTEGER NOT NULL,
    used_at INTEGER
);
CREATE UNIQUE INDEX open_challenge ON account_tokens(owner_id,purpose) WHERE used_at IS NULL;
CREATE INDEX challenge_expiry ON account_tokens(expires_at);

CREATE TABLE security_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT REFERENCES customers(id),
    event TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX security_by_owner ON security_events(owner_id,id DESC);

CREATE TABLE customer_files (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id),
    name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 150),
    content BLOB NOT NULL CHECK(typeof(content)='blob' AND length(content)<=1048576),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(owner_id, name)
);
CREATE INDEX files_by_owner ON customer_files(owner_id,created_at);

CREATE TABLE api_usage (
    owner_id TEXT NOT NULL REFERENCES customers(id),
    day TEXT NOT NULL DEFAULT (date('now')),
    method TEXT NOT NULL,
    route TEXT NOT NULL,
    requests INTEGER NOT NULL DEFAULT 1 CHECK(requests>0),
    PRIMARY KEY(owner_id,day,method,route)
);

CREATE TRIGGER revoke_identity AFTER UPDATE OF is_active, password_hash, email, role ON customers
WHEN OLD.is_active<>NEW.is_active OR OLD.password_hash<>NEW.password_hash
  OR OLD.email<>NEW.email OR OLD.role<>NEW.role BEGIN
    UPDATE sessions SET revoked_at=unixepoch() WHERE owner_id=NEW.id AND revoked_at IS NULL;
    UPDATE account_tokens SET used_at=unixepoch() WHERE owner_id=NEW.id AND used_at IS NULL;
END;
CREATE TRIGGER unverify_changed_address AFTER UPDATE OF email ON customers
WHEN OLD.email<>NEW.email BEGIN
    UPDATE customers SET email_verified_at=NULL, verification_required=1 WHERE id=NEW.id;
END;
CREATE TRIGGER invalidate_task_approvals AFTER UPDATE OF is_active ON customers
WHEN NEW.is_active=0 BEGIN
    UPDATE tasks SET approval_status='awaiting_approval'
        WHERE owner_id=NEW.id AND status IN ('pending','failed') AND approval_status='approved';
END;
CREATE TRIGGER terminal_session BEFORE UPDATE ON sessions
WHEN OLD.revoked_at IS NOT NULL OR NEW.id<>OLD.id OR NEW.expires_at<>OLD.expires_at BEGIN
    SELECT RAISE(ABORT, 'Invalid session transition');
END;
CREATE TRIGGER spent_refresh BEFORE UPDATE ON refresh_tokens WHEN OLD.used_at IS NOT NULL BEGIN
    SELECT RAISE(ABORT, 'Refresh already used');
END;
CREATE TRIGGER spent_challenge BEFORE UPDATE ON account_tokens WHEN OLD.used_at IS NOT NULL BEGIN
    SELECT RAISE(ABORT, 'Challenge already used');
END;
