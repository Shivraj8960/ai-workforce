-- Connections to business apps. Addresses and credentials are only stored encrypted,
-- because some services put a secret in the address itself.
CREATE TABLE app_connections (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=36 AND id GLOB 'CON-*'),
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK(length(name) BETWEEN 2 AND 30 AND name NOT GLOB '*[^a-z0-9-]*'),
    host TEXT NOT NULL CHECK(length(host) BETWEEN 1 AND 253),
    auth TEXT NOT NULL CHECK(auth IN ('none','token','oauth')),
    status TEXT NOT NULL DEFAULT 'sign_in_needed' CHECK(status IN ('connected','sign_in_needed')),
    protocol TEXT CHECK(protocol IN ('modern','legacy')),
    scope TEXT NOT NULL DEFAULT '' CHECK(length(scope)<=4000),
    key_version INTEGER NOT NULL CHECK(key_version BETWEEN 1 AND 255),
    ciphertext BLOB NOT NULL CHECK(typeof(ciphertext)='blob' AND length(ciphertext) BETWEEN 29 AND 65536),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    UNIQUE(owner_id,name)
);

-- What the customer lets employees do. A changed definition is switched off again.
CREATE TABLE app_tools (
    owner_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 128),
    definition_json TEXT NOT NULL CHECK(json_valid(definition_json) AND length(definition_json)<=40000),
    digest TEXT NOT NULL CHECK(length(digest)=64),
    mode TEXT NOT NULL DEFAULT 'off' CHECK(mode IN ('off','read','approve')),
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(connection_id,name),
    FOREIGN KEY(owner_id,connection_id) REFERENCES app_connections(owner_id,id) ON DELETE CASCADE
);

-- One unfinished browser sign-in. Only the hash of its state is stored.
CREATE TABLE app_sign_ins (
    state_sha256 TEXT PRIMARY KEY NOT NULL CHECK(length(state_sha256)=64),
    owner_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    key_version INTEGER NOT NULL CHECK(key_version BETWEEN 1 AND 255),
    ciphertext BLOB NOT NULL CHECK(typeof(ciphertext)='blob' AND length(ciphertext) BETWEEN 29 AND 65536),
    expires_at INTEGER NOT NULL,
    FOREIGN KEY(owner_id,connection_id) REFERENCES app_connections(owner_id,id) ON DELETE CASCADE
);

-- Changes that employees asked for. Each runs only after the customer approves exactly this row.
CREATE TABLE app_actions (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=36 AND id GLOB 'ACT-*'),
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    connection_id TEXT NOT NULL,
    app TEXT NOT NULL CHECK(length(app) BETWEEN 2 AND 30),
    host TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    agent TEXT NOT NULL,
    tool TEXT NOT NULL CHECK(length(tool) BETWEEN 1 AND 128),
    tool_digest TEXT NOT NULL CHECK(length(tool_digest)=64),
    arguments_json TEXT NOT NULL CHECK(json_valid(arguments_json) AND length(arguments_json)<=20000),
    digest TEXT NOT NULL CHECK(length(digest)=64),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','running','completed','failed','unknown','rejected','expired')),
    result TEXT CHECK(length(result)<=6000),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    expires_at INTEGER NOT NULL,
    decided_at INTEGER,
    finished_at INTEGER,
    FOREIGN KEY(owner_id,workflow_id) REFERENCES workflows(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX app_actions_waiting ON app_actions(owner_id,status,created_at);
CREATE TRIGGER exact_app_action BEFORE UPDATE OF
    connection_id,app,host,workflow_id,task_id,agent,tool,tool_digest,arguments_json,digest ON app_actions
BEGIN
    SELECT RAISE(ABORT, 'A requested action cannot change');
END;
CREATE TRIGGER app_action_state BEFORE UPDATE OF status ON app_actions
WHEN NOT (
    (OLD.status='pending' AND NEW.status IN ('running','rejected','expired'))
    -- Back to pending only when the request certainly never reached the app.
    OR (OLD.status='running' AND NEW.status IN ('completed','failed','unknown','pending'))
)
BEGIN
    SELECT RAISE(ABORT, 'Invalid action state');
END;
