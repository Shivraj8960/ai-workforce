-- Durable, owner-scoped Local Agent permissions and computer automation state.
CREATE UNIQUE INDEX devices_owner_id ON devices(owner_id,id);

CREATE TABLE device_capabilities (
    owner_id TEXT NOT NULL,
    device_record_id TEXT NOT NULL,
    protocol_version INTEGER NOT NULL CHECK(protocol_version BETWEEN 1 AND 2),
    capabilities_json TEXT NOT NULL CHECK(
        json_valid(capabilities_json) AND json_type(capabilities_json)='object'
        AND length(capabilities_json)<=8192
    ),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,device_record_id),
    FOREIGN KEY(owner_id,device_record_id) REFERENCES devices(owner_id,id) ON DELETE CASCADE
);

CREATE TABLE device_connection_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    device_record_id TEXT NOT NULL,
    event TEXT NOT NULL CHECK(event IN ('online','offline','rejected','revoked','credential_rotated')),
    detail TEXT NOT NULL DEFAULT '' CHECK(length(detail)<=200),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    FOREIGN KEY(owner_id,device_record_id) REFERENCES devices(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX device_events_by_owner ON device_connection_events(owner_id,id DESC);

CREATE TABLE automation_permissions (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    device_record_id TEXT NOT NULL,
    capability TEXT NOT NULL CHECK(length(capability) BETWEEN 1 AND 80),
    scope_json TEXT NOT NULL DEFAULT '{}' CHECK(
        json_valid(scope_json) AND json_type(scope_json)='object' AND length(scope_json)<=4096
    ),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    approval_required INTEGER NOT NULL DEFAULT 1 CHECK(approval_required IN (0,1)),
    granted_by TEXT NOT NULL REFERENCES customers(id),
    expires_at INTEGER,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,device_record_id,capability),
    FOREIGN KEY(owner_id,device_record_id) REFERENCES devices(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX automation_permissions_by_owner ON automation_permissions(owner_id,device_record_id);

CREATE TABLE computer_commands (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    device_record_id TEXT NOT NULL,
    workflow_id TEXT,
    task_id TEXT,
    protocol_version INTEGER NOT NULL DEFAULT 2 CHECK(protocol_version=2),
    action TEXT NOT NULL CHECK(length(action) BETWEEN 1 AND 80),
    parameters_json TEXT NOT NULL CHECK(json_valid(parameters_json) AND json_type(parameters_json)='object'
        AND length(parameters_json)<=32768),
    payload_sha256 TEXT NOT NULL CHECK(length(payload_sha256)=64),
    expires_at INTEGER NOT NULL,
    required_permissions_json TEXT NOT NULL CHECK(
        json_valid(required_permissions_json) AND json_type(required_permissions_json)='array'
        AND length(required_permissions_json)<=4096
    ),
    approval_reference TEXT,
    state TEXT NOT NULL CHECK(state IN (
        'awaiting_approval','approved','dispatched','acknowledged','executing',
        'completed','failed','cancelled','uncertain','expired'
    )),
    progress INTEGER NOT NULL DEFAULT 0 CHECK(progress BETWEEN 0 AND 100),
    result_json TEXT CHECK(result_json IS NULL OR (
        json_valid(result_json) AND json_type(result_json)='object' AND length(result_json)<=49152
    )),
    last_error TEXT CHECK(last_error IS NULL OR length(last_error)<=200),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    FOREIGN KEY(owner_id,device_record_id) REFERENCES devices(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,workflow_id) REFERENCES workflows(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,approval_reference,action)
        REFERENCES approval_requests(owner_id,request_id,action)
);
CREATE INDEX computer_commands_by_owner ON computer_commands(owner_id,created_at DESC);
CREATE INDEX computer_commands_by_device ON computer_commands(owner_id,device_record_id,state,created_at DESC);

CREATE TRIGGER computer_command_transition BEFORE UPDATE OF state ON computer_commands
WHEN NEW.state<>OLD.state AND NOT (
       (OLD.state='awaiting_approval' AND NEW.state IN ('approved','cancelled','expired'))
    OR (OLD.state='approved' AND NEW.state IN ('dispatched','cancelled','expired'))
    OR (OLD.state='dispatched' AND NEW.state IN ('acknowledged','executing','completed','failed','cancelled','uncertain'))
    OR (OLD.state='acknowledged' AND NEW.state IN ('executing','completed','failed','cancelled','uncertain'))
    OR (OLD.state='executing' AND NEW.state IN ('completed','failed','cancelled','uncertain'))
) BEGIN
    SELECT RAISE(ABORT,'Invalid computer command transition');
END;
CREATE TRIGGER computer_command_identity BEFORE UPDATE ON computer_commands
WHEN NEW.id<>OLD.id OR NEW.owner_id<>OLD.owner_id OR NEW.device_record_id<>OLD.device_record_id
  OR NEW.workflow_id IS NOT OLD.workflow_id OR NEW.task_id IS NOT OLD.task_id
  OR NEW.action<>OLD.action OR NEW.parameters_json<>OLD.parameters_json
  OR NEW.payload_sha256<>OLD.payload_sha256 OR NEW.expires_at<>OLD.expires_at
  OR NEW.required_permissions_json<>OLD.required_permissions_json
  OR NEW.approval_reference IS NOT OLD.approval_reference
BEGIN
    SELECT RAISE(ABORT,'Computer command payload is immutable');
END;

CREATE TABLE computer_command_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    command_id TEXT NOT NULL,
    event TEXT NOT NULL CHECK(event IN (
        'created','approved','dispatched','acknowledged','progress','completed',
        'failed','cancelled','uncertain','expired'
    )),
    progress INTEGER CHECK(progress IS NULL OR progress BETWEEN 0 AND 100),
    detail TEXT NOT NULL DEFAULT '' CHECK(length(detail)<=300),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    FOREIGN KEY(owner_id,command_id) REFERENCES computer_commands(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX computer_command_events_by_command ON computer_command_events(owner_id,command_id,id);

CREATE TABLE computer_checkpoints (
    owner_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    action_count INTEGER NOT NULL DEFAULT 0 CHECK(action_count BETWEEN 0 AND 100),
    deadline_at INTEGER,
    state TEXT NOT NULL CHECK(state IN ('active','paused','completed','failed','uncertain','cancelled')),
    checkpoint_json TEXT NOT NULL DEFAULT '{}' CHECK(
        json_valid(checkpoint_json) AND json_type(checkpoint_json)='object'
        AND length(checkpoint_json)<=16000
    ),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,task_id),
    FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE
);

CREATE TABLE browser_sessions (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    device_record_id TEXT NOT NULL,
    command_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('starting','active','closed','failed')),
    allowed_hosts_json TEXT NOT NULL CHECK(
        json_valid(allowed_hosts_json) AND json_type(allowed_hosts_json)='array'
        AND length(allowed_hosts_json)<=4096
    ),
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK(
        json_valid(metadata_json) AND json_type(metadata_json)='object' AND length(metadata_json)<=4096
    ),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    FOREIGN KEY(owner_id,device_record_id) REFERENCES devices(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,command_id) REFERENCES computer_commands(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX browser_sessions_by_owner ON browser_sessions(owner_id,device_record_id,state);

CREATE TABLE automation_audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    device_record_id TEXT,
    command_id TEXT,
    event TEXT NOT NULL CHECK(length(event) BETWEEN 1 AND 80),
    detail TEXT NOT NULL DEFAULT '' CHECK(length(detail)<=300),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    FOREIGN KEY(owner_id,device_record_id) REFERENCES devices(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,command_id) REFERENCES computer_commands(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX automation_audit_by_owner ON automation_audit_events(owner_id,id DESC);
