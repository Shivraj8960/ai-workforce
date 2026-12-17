-- Phase 4's final (migration 8) schema, installed atomically by the release
-- version manager. Preserve the old migration ledger on offline import only.
-- The two protocols have incompatible browser session formats.
-- Expand the specialty CHECK without rebuilding the referenced agents table.
-- Both triggers that refer to specialty are restored in this same transaction.
DROP TRIGGER specialize_builtin;
DROP TRIGGER immutable_approved_workflow_task;
ALTER TABLE agents ADD COLUMN saved_specialty TEXT;
UPDATE agents SET saved_specialty=specialty;
ALTER TABLE agents DROP COLUMN specialty;
ALTER TABLE agents ADD COLUMN specialty TEXT NOT NULL DEFAULT 'writer'
    CHECK(specialty IN ('researcher','analyst','writer','designer','executor','reviewer',
                        'planner','computer_agent'));
UPDATE agents SET specialty=saved_specialty;
ALTER TABLE agents DROP COLUMN saved_specialty;

CREATE TRIGGER specialize_builtin AFTER INSERT ON agents
WHEN NEW.name IN ('Researcher','Analyst','Writer','Designer','Executor','Reviewer')
BEGIN
    UPDATE agents SET specialty=lower(NEW.name) WHERE owner_id=NEW.owner_id AND name=NEW.name;
END;
CREATE TRIGGER immutable_approved_workflow_task BEFORE UPDATE OF
    title,description,assigned_to,priority,dependencies,project_id,tool,arguments,review ON tasks
WHEN OLD.workflow_id IS NOT NULL AND
    (SELECT status FROM workflows WHERE id=OLD.workflow_id AND owner_id=OLD.owner_id)
        NOT IN ('draft','needs_clarification','paused','failed')
AND (NEW.title IS NOT OLD.title OR NEW.description IS NOT OLD.description
     OR NEW.assigned_to IS NOT OLD.assigned_to OR NEW.priority IS NOT OLD.priority
     OR NEW.dependencies IS NOT OLD.dependencies OR NEW.project_id IS NOT OLD.project_id
     OR NEW.tool IS NOT OLD.tool OR NEW.arguments IS NOT OLD.arguments OR NEW.review IS NOT OLD.review)
AND NOT (
    OLD.status='failed' AND OLD.tool IS NULL AND NEW.tool IS NULL
    AND NEW.title IS OLD.title AND NEW.description IS OLD.description
    AND NEW.priority IS OLD.priority AND NEW.dependencies IS OLD.dependencies
    AND NEW.project_id IS OLD.project_id AND NEW.arguments IS OLD.arguments
    AND NEW.review IS OLD.review
    AND (SELECT specialty FROM agents WHERE owner_id=OLD.owner_id AND name=OLD.assigned_to)=
        (SELECT specialty FROM agents WHERE owner_id=NEW.owner_id AND name=NEW.assigned_to)
    AND (SELECT status FROM workflows WHERE owner_id=OLD.owner_id AND id=OLD.workflow_id)
        IN ('queued','running')
    AND (SELECT replans<max_replans FROM workflows WHERE owner_id=OLD.owner_id AND id=OLD.workflow_id)
)
BEGIN
    SELECT RAISE(ABORT, 'Approved workflow task is immutable');
END;

CREATE TABLE agent_schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE agent_devices (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
    name TEXT NOT NULL,
    credential_hash TEXT NOT NULL,
    permissions TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'paired'
        CHECK(status IN ('paired', 'connected', 'disconnected', 'revoked')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_seen_at TEXT,
    UNIQUE(id, owner_id)
);

CREATE TABLE agent_safety (
    owner_id TEXT PRIMARY KEY REFERENCES customers(id) ON DELETE RESTRICT,
    emergency_stopped INTEGER NOT NULL DEFAULT 0
        CHECK(emergency_stopped IN (0, 1)),
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE agent_rate_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
    scope TEXT NOT NULL DEFAULT 'commands',
    created_at TEXT NOT NULL
);

CREATE TABLE agent_desktop_capabilities (
    device_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
    capabilities TEXT NOT NULL DEFAULT '{}',
    session_type TEXT NOT NULL DEFAULT 'unknown',
    updated_at TEXT NOT NULL,
    UNIQUE(device_id, owner_id),
    FOREIGN KEY(device_id, owner_id)
        REFERENCES agent_devices(id, owner_id) ON DELETE CASCADE
);

CREATE TABLE computer_observations (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
    device_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('screen', 'browser_dom')),
    command_id TEXT UNIQUE,
    browser_session_id TEXT,
    page_identity TEXT,
    navigation_generation INTEGER,
    screen_width INTEGER NOT NULL CHECK(screen_width > 0),
    screen_height INTEGER NOT NULL CHECK(screen_height > 0),
    provider TEXT NOT NULL,
    image_sha256 TEXT,
    elements TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    active_window_identity TEXT,
    UNIQUE(id, owner_id, device_id),
    FOREIGN KEY(device_id, owner_id)
        REFERENCES agent_devices(id, owner_id) ON DELETE CASCADE,
    FOREIGN KEY(browser_session_id, owner_id, device_id)
        REFERENCES agent_browser_sessions(id, owner_id, device_id)
        ON DELETE RESTRICT
);

CREATE TABLE agent_browser_sessions (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
    device_id TEXT NOT NULL,
    initial_url TEXT,
    page_identity TEXT,
    navigation_generation INTEGER,
    status TEXT NOT NULL CHECK(status IN (
        'planned', 'active', 'closed', 'failed', 'expired'
    )),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    UNIQUE(id, owner_id, device_id),
    FOREIGN KEY(device_id, owner_id)
        REFERENCES agent_devices(id, owner_id) ON DELETE CASCADE
);

CREATE TABLE computer_action_proposals (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
    device_id TEXT NOT NULL,
    observation_id TEXT,
    browser_session_id TEXT,
    action TEXT NOT NULL,
    instruction TEXT NOT NULL,
    target_element_id TEXT,
    permission TEXT NOT NULL,
    confidence REAL NOT NULL CHECK(confidence >= 0 AND confidence <= 1),
    payload TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    expected_result TEXT NOT NULL,
    verification_status TEXT NOT NULL DEFAULT 'pending'
        CHECK(verification_status IN ('pending', 'verified', 'failed')),
    status TEXT NOT NULL CHECK(status IN (
        'proposed', 'pending_approval', 'approved', 'executing',
        'completed', 'failed', 'expired', 'cancelled'
    )),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(id, owner_id),
    FOREIGN KEY(device_id, owner_id)
        REFERENCES agent_devices(id, owner_id) ON DELETE CASCADE,
    FOREIGN KEY(observation_id, owner_id, device_id)
        REFERENCES computer_observations(id, owner_id, device_id)
        ON DELETE RESTRICT,
    FOREIGN KEY(browser_session_id, owner_id, device_id)
        REFERENCES agent_browser_sessions(id, owner_id, device_id)
        ON DELETE RESTRICT
);

CREATE TABLE agent_commands (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
    device_id TEXT NOT NULL,
    client_request_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN (
        'open_app', 'capture_screen', 'get_active_window', 'input_text',
        'read_file', 'write_file', 'click', 'browser_navigate', 'browser_read_page',
        'browser_inspect_controls', 'browser_fill', 'browser_submit',
        'browser_download', 'browser_close'
    )),
    payload TEXT NOT NULL,
    proposal_id TEXT UNIQUE,
    status TEXT NOT NULL CHECK(status IN (
        'pending_approval', 'approved', 'denied', 'queued', 'executing',
        'completed', 'failed', 'expired', 'cancelled'
    )),
    result TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deadline_at TEXT NOT NULL,
    UNIQUE(owner_id, client_request_id),
    UNIQUE(id, owner_id),
    FOREIGN KEY(device_id, owner_id)
        REFERENCES agent_devices(id, owner_id) ON DELETE RESTRICT,
    FOREIGN KEY(proposal_id, owner_id)
        REFERENCES computer_action_proposals(id, owner_id) ON DELETE RESTRICT
);

CREATE TABLE agent_approvals (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
    command_id TEXT NOT NULL UNIQUE,
    token_hash TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending', 'approved', 'denied', 'expired', 'cancelled')),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    consumed_at TEXT,
    FOREIGN KEY(command_id, owner_id)
        REFERENCES agent_commands(id, owner_id) ON DELETE RESTRICT
);

CREATE TABLE agent_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
    device_id TEXT REFERENCES agent_devices(id) ON DELETE SET NULL,
    command_id TEXT REFERENCES agent_commands(id) ON DELETE SET NULL,
    event TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE agent_execution_sessions (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
    device_id TEXT NOT NULL,
    command_id TEXT NOT NULL UNIQUE,
    adapter TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN (
        'started', 'completed', 'failed', 'cancelled'
    )),
    started_at TEXT NOT NULL,
    ended_at TEXT,
    FOREIGN KEY(command_id, owner_id)
        REFERENCES agent_commands(id, owner_id) ON DELETE RESTRICT
);

CREATE INDEX idx_agent_rate_scope
ON agent_rate_events(owner_id, scope, created_at);
CREATE INDEX idx_agent_rate_created
ON agent_rate_events(created_at);
CREATE INDEX idx_computer_observations_owner ON computer_observations(owner_id, captured_at);
CREATE INDEX idx_agent_browser_sessions_owner ON agent_browser_sessions(owner_id, status, expires_at);
CREATE INDEX idx_computer_proposals_owner ON computer_action_proposals(owner_id, status, expires_at);
CREATE INDEX idx_agent_commands_proposal ON agent_commands(proposal_id);
CREATE INDEX idx_agent_commands_owner ON agent_commands(owner_id, created_at);
CREATE INDEX idx_agent_approvals_owner ON agent_approvals(owner_id, status, expires_at);
CREATE INDEX idx_agent_audit_owner ON agent_audit_log(owner_id, created_at);
CREATE INDEX idx_agent_execution_owner
ON agent_execution_sessions(owner_id, started_at);

-- Account deactivation and offline restore must invalidate both protocols.
CREATE TRIGGER disable_phase4_access AFTER UPDATE OF is_active ON customers
WHEN NEW.is_active=0 BEGIN
    UPDATE agent_devices SET status='revoked' WHERE owner_id=NEW.id AND status<>'revoked';
END;

CREATE TRIGGER revoke_phase4_grants AFTER UPDATE OF status ON agent_devices
WHEN NEW.status='revoked' AND OLD.status<>'revoked' BEGIN
    UPDATE agent_approvals SET status='cancelled', consumed_at=CURRENT_TIMESTAMP
        WHERE owner_id=NEW.owner_id AND status='pending' AND command_id IN (
            SELECT id FROM agent_commands WHERE owner_id=NEW.owner_id AND device_id=NEW.id
        );
    UPDATE agent_commands SET status='cancelled', updated_at=CURRENT_TIMESTAMP
        WHERE owner_id=NEW.owner_id AND device_id=NEW.id
          AND status IN ('pending_approval','approved','queued','executing');
    UPDATE agent_execution_sessions SET state='cancelled', ended_at=CURRENT_TIMESTAMP
        WHERE owner_id=NEW.owner_id AND device_id=NEW.id AND state='started';
    UPDATE computer_action_proposals SET status='cancelled', updated_at=CURRENT_TIMESTAMP
        WHERE owner_id=NEW.owner_id AND device_id=NEW.id
          AND status IN ('proposed','pending_approval','approved','executing');
    UPDATE agent_browser_sessions SET status='expired', initial_url=NULL
        WHERE owner_id=NEW.owner_id AND device_id=NEW.id AND status IN ('planned','active');
END;
