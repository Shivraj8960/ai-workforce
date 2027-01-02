-- A second proof at sign-in: a code from an authenticator app, or a recovery code that works once.
CREATE TABLE two_step_sign_in (
    owner_id TEXT PRIMARY KEY NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    secret_ciphertext BLOB NOT NULL,
    key_version INTEGER NOT NULL CHECK(key_version BETWEEN 1 AND 255),
    enabled_at INTEGER,  -- Empty until the customer has entered a first code.
    last_step INTEGER,  -- The time step of the newest accepted code. Older codes never work again.
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE TRIGGER two_step_secret BEFORE UPDATE ON two_step_sign_in
WHEN OLD.enabled_at IS NOT NULL AND (
    NEW.secret_ciphertext<>OLD.secret_ciphertext OR NEW.enabled_at IS NOT OLD.enabled_at
    OR NEW.last_step IS NULL OR NEW.last_step<=OLD.last_step
) BEGIN
    SELECT RAISE(ABORT, 'Two-step sign-in cannot change while it is on');
END;

CREATE TABLE two_step_recovery_codes (
    digest BLOB PRIMARY KEY NOT NULL CHECK(length(digest)=32),
    owner_id TEXT NOT NULL REFERENCES two_step_sign_in(owner_id) ON DELETE CASCADE,
    used_at INTEGER
);
CREATE INDEX two_step_recovery_by_owner ON two_step_recovery_codes(owner_id,used_at);
CREATE TRIGGER spent_recovery_code BEFORE UPDATE ON two_step_recovery_codes WHEN OLD.used_at IS NOT NULL BEGIN
    SELECT RAISE(ABORT, 'Recovery code already used');
END;
