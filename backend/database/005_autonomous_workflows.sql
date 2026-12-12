-- Durable reviewed plans, dispatch queue, execution telemetry and artifacts.
CREATE TABLE workflows (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id),
    project_id TEXT,
    objective TEXT NOT NULL CHECK(length(trim(objective)) BETWEEN 1 AND 8000),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK(status IN ('draft','needs_clarification','approved','queued','running',
                         'paused','completed','failed','cancelled','stopped')),
    analysis_json TEXT NOT NULL CHECK(json_valid(analysis_json) AND json_type(analysis_json)='object'),
    plan_json TEXT NOT NULL CHECK(json_valid(plan_json) AND json_type(plan_json)='object'),
    version INTEGER NOT NULL DEFAULT 1 CHECK(version BETWEEN 1 AND 100),
    approved_digest TEXT,
    approved_until INTEGER,
    parallelism INTEGER NOT NULL DEFAULT 2 CHECK(parallelism BETWEEN 1 AND 6),
    token_budget INTEGER NOT NULL DEFAULT 50000 CHECK(token_budget BETWEEN 1 AND 1000000),
    tokens_used INTEGER NOT NULL DEFAULT 0 CHECK(tokens_used>=0),
    cost_budget_micros INTEGER CHECK(cost_budget_micros IS NULL OR cost_budget_micros BETWEEN 0 AND 1000000000),
    cost_used_micros INTEGER NOT NULL DEFAULT 0 CHECK(cost_used_micros>=0),
    tool_budget INTEGER NOT NULL DEFAULT 20 CHECK(tool_budget BETWEEN 0 AND 500),
    tool_calls INTEGER NOT NULL DEFAULT 0 CHECK(tool_calls>=0),
    max_replans INTEGER NOT NULL DEFAULT 2 CHECK(max_replans BETWEEN 0 AND 5),
    replans INTEGER NOT NULL DEFAULT 0 CHECK(replans BETWEEN 0 AND 5),
    deadline_at INTEGER NOT NULL CHECK(deadline_at>0),
    started_at INTEGER,
    completed_at INTEGER,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    FOREIGN KEY(owner_id,project_id) REFERENCES projects(owner_id,id)
);
CREATE INDEX workflows_by_owner ON workflows(owner_id,created_at DESC);
CREATE INDEX workflows_dispatch ON workflows(status,deadline_at);

ALTER TABLE tasks ADD COLUMN workflow_id TEXT REFERENCES workflows(id);
ALTER TABLE tasks ADD COLUMN priority_rank INTEGER NOT NULL DEFAULT 0 CHECK(priority_rank BETWEEN -100 AND 100);
ALTER TABLE tasks ADD COLUMN available_at INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tasks ADD COLUMN deadline_at INTEGER;
ALTER TABLE tasks ADD COLUMN lease_until INTEGER;
ALTER TABLE tasks ADD COLUMN heartbeat_at INTEGER;
ALTER TABLE tasks ADD COLUMN checkpoint TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(checkpoint) AND json_type(checkpoint)='object');
ALTER TABLE tasks ADD COLUMN idempotency_key TEXT;
ALTER TABLE tasks ADD COLUMN token_budget INTEGER NOT NULL DEFAULT 20000 CHECK(token_budget BETWEEN 1 AND 200000);
ALTER TABLE tasks ADD COLUMN tokens_used INTEGER NOT NULL DEFAULT 0 CHECK(tokens_used>=0);
ALTER TABLE tasks ADD COLUMN reserved_tokens INTEGER NOT NULL DEFAULT 0 CHECK(reserved_tokens>=0);
ALTER TABLE tasks ADD COLUMN tool_invocations INTEGER NOT NULL DEFAULT 0 CHECK(tool_invocations>=0);
ALTER TABLE tasks ADD COLUMN cost_budget_micros INTEGER
    CHECK(cost_budget_micros IS NULL OR cost_budget_micros BETWEEN 0 AND 1000000000);
ALTER TABLE tasks ADD COLUMN cost_used_micros INTEGER NOT NULL DEFAULT 0 CHECK(cost_used_micros>=0);
ALTER TABLE tasks ADD COLUMN reserved_cost_micros INTEGER NOT NULL DEFAULT 0 CHECK(reserved_cost_micros>=0);
ALTER TABLE tasks ADD COLUMN retry_limit INTEGER NOT NULL DEFAULT 1 CHECK(retry_limit BETWEEN 0 AND 3);
ALTER TABLE tasks ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count>=0);
ALTER TABLE tasks ADD COLUMN completion_criteria TEXT NOT NULL DEFAULT '[]'
    CHECK(json_valid(completion_criteria) AND json_type(completion_criteria)='array');
ALTER TABLE tasks ADD COLUMN deliverable_spec TEXT NOT NULL DEFAULT '[]'
    CHECK(json_valid(deliverable_spec) AND json_type(deliverable_spec)='array');
CREATE UNIQUE INDEX task_idempotency ON tasks(owner_id,workflow_id,idempotency_key)
    WHERE workflow_id IS NOT NULL AND idempotency_key IS NOT NULL;
CREATE INDEX workflow_task_order ON tasks(owner_id,workflow_id,status,priority_rank DESC,available_at);

CREATE TRIGGER task_workflow_owner_insert BEFORE INSERT ON tasks
WHEN NEW.workflow_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM workflows w WHERE w.id=NEW.workflow_id AND w.owner_id=NEW.owner_id
) BEGIN
    SELECT RAISE(ABORT, 'Invalid workflow owner');
END;
CREATE TRIGGER task_workflow_owner_update BEFORE UPDATE OF workflow_id,owner_id ON tasks
WHEN NEW.workflow_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM workflows w WHERE w.id=NEW.workflow_id AND w.owner_id=NEW.owner_id
) BEGIN
    SELECT RAISE(ABORT, 'Invalid workflow owner');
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

CREATE TABLE workflow_queue (
    owner_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','running','completed','failed','cancelled')),
    available_at INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
    lease_token TEXT,
    lease_until INTEGER,
    heartbeat_at INTEGER,
    last_error TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,task_id),
    FOREIGN KEY(owner_id,workflow_id) REFERENCES workflows(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX queue_ready ON workflow_queue(state,available_at,owner_id,workflow_id);
CREATE INDEX queue_lease ON workflow_queue(lease_until) WHERE state='running';

CREATE TABLE workflow_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    task_id TEXT,
    kind TEXT NOT NULL CHECK(length(kind) BETWEEN 1 AND 64),
    payload TEXT NOT NULL CHECK(json_valid(payload) AND json_type(payload)='object' AND length(payload)<=4096),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    FOREIGN KEY(owner_id,workflow_id) REFERENCES workflows(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX events_by_workflow ON workflow_events(owner_id,workflow_id,id);
CREATE TRIGGER prune_workflow_events AFTER INSERT ON workflow_events BEGIN
    DELETE FROM workflow_events
    WHERE owner_id=NEW.owner_id AND workflow_id=NEW.workflow_id
      AND id < coalesce((
        SELECT id FROM workflow_events WHERE owner_id=NEW.owner_id AND workflow_id=NEW.workflow_id
        ORDER BY id DESC LIMIT 1 OFFSET 4999
      ),0);
END;

CREATE TABLE workflow_deliverables (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    file_id TEXT NOT NULL REFERENCES customer_files(id) ON DELETE CASCADE,
    agent TEXT NOT NULL,
    format TEXT NOT NULL CHECK(format IN ('md','txt','pdf','csv','json','py','js','zip')),
    content_type TEXT NOT NULL CHECK(length(content_type)<=128),
    size INTEGER NOT NULL CHECK(size BETWEEN 1 AND 1048576),
    sha256 TEXT NOT NULL CHECK(length(sha256)=64),
    criteria_json TEXT NOT NULL CHECK(json_valid(criteria_json) AND json_type(criteria_json)='array'),
    qa_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(qa_json) AND json_type(qa_json)='array'),
    accepted INTEGER NOT NULL DEFAULT 0 CHECK(accepted IN (0,1)),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    FOREIGN KEY(owner_id,workflow_id) REFERENCES workflows(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE,
    UNIQUE(owner_id,workflow_id,task_id,file_id)
);
CREATE INDEX deliverables_by_workflow ON workflow_deliverables(owner_id,workflow_id,created_at DESC);
CREATE TRIGGER deliverable_file_owner BEFORE INSERT ON workflow_deliverables
WHEN NOT EXISTS (SELECT 1 FROM customer_files f WHERE f.id=NEW.file_id AND f.owner_id=NEW.owner_id)
BEGIN
    SELECT RAISE(ABORT, 'Invalid deliverable owner');
END;

CREATE TABLE account_controls (
    owner_id TEXT PRIMARY KEY NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    emergency_stop INTEGER NOT NULL DEFAULT 0 CHECK(emergency_stop IN (0,1)),
    stopped_at INTEGER,
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
);
INSERT INTO account_controls(owner_id) SELECT id FROM customers;
CREATE TRIGGER provision_account_controls AFTER INSERT ON customers BEGIN
    INSERT INTO account_controls(owner_id) VALUES (NEW.id);
END;
ALTER TABLE projects ADD COLUMN emergency_stop INTEGER NOT NULL DEFAULT 0 CHECK(emergency_stop IN (0,1));
CREATE TRIGGER invalidate_workflow_approval BEFORE UPDATE OF plan_json,version ON workflows
WHEN OLD.status IN ('approved','queued','running') AND
     (NEW.plan_json IS NOT OLD.plan_json OR NEW.version IS NOT OLD.version)
BEGIN
    SELECT RAISE(ABORT, 'Workflow plan approval required');
END;
