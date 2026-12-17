-- Lifecycle is projected from durable assignments, controls and approvals.
ALTER TABLE agents ADD COLUMN specialty TEXT NOT NULL DEFAULT 'writer'
    CHECK(specialty IN ('researcher','analyst','writer','designer','executor','reviewer'));
ALTER TABLE agents ADD COLUMN instructions TEXT NOT NULL DEFAULT '';
ALTER TABLE agents ADD COLUMN provider TEXT;
ALTER TABLE agents ADD COLUMN timeout_seconds INTEGER NOT NULL DEFAULT 90 CHECK(timeout_seconds BETWEEN 1 AND 300);
ALTER TABLE agents ADD COLUMN retries INTEGER NOT NULL DEFAULT 1 CHECK(retries BETWEEN 0 AND 2);
ALTER TABLE agents ADD COLUMN paused INTEGER NOT NULL DEFAULT 0 CHECK(paused IN (0,1));
ALTER TABLE agents ADD COLUMN last_state TEXT NOT NULL DEFAULT 'idle'
    CHECK(last_state IN ('idle','completed','failed','cancelled'));
UPDATE agents SET specialty=lower(name)
 WHERE name IN ('Researcher','Analyst','Writer','Designer','Executor','Reviewer');
CREATE TRIGGER specialize_builtin AFTER INSERT ON agents
WHEN NEW.name IN ('Researcher','Analyst','Writer','Designer','Executor','Reviewer')
BEGIN
    UPDATE agents SET specialty=lower(NEW.name) WHERE owner_id=NEW.owner_id AND name=NEW.name;
END;

ALTER TABLE tasks ADD COLUMN control TEXT NOT NULL DEFAULT 'active'
    CHECK(control IN ('active','paused','cancelled'));
ALTER TABLE tasks ADD COLUMN review INTEGER NOT NULL DEFAULT 0 CHECK(review IN (0,1));
ALTER TABLE tasks ADD COLUMN automatic INTEGER NOT NULL DEFAULT 0 CHECK(automatic IN (0,1));
ALTER TABLE tasks ADD COLUMN grant_until INTEGER;
ALTER TABLE tasks ADD COLUMN tool TEXT;
ALTER TABLE tasks ADD COLUMN arguments TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(arguments) AND json_type(arguments)='object');
ALTER TABLE tasks ADD COLUMN started_at REAL;
ALTER TABLE tasks ADD COLUMN progress INTEGER NOT NULL DEFAULT 0 CHECK(progress BETWEEN 0 AND 100);
ALTER TABLE tasks ADD COLUMN phase TEXT NOT NULL DEFAULT '';
CREATE INDEX agent_queue ON tasks(owner_id, assigned_to, status, control);

CREATE TRIGGER guard_task_control BEFORE UPDATE ON tasks
WHEN (OLD.control='cancelled' AND NEW.control<>'cancelled')
  OR (NEW.control='cancelled' AND NEW.status<>'failed')
  OR (NEW.control='paused' AND NEW.status<>'pending')
  OR (OLD.status='completed' AND NEW.control<>OLD.control)
  OR NEW.tool IS NOT OLD.tool OR NEW.arguments<>OLD.arguments OR NEW.review<>OLD.review
  OR ((OLD.tool IS NOT NULL OR OLD.approval_status='approved' OR OLD.status='running')
      AND (NEW.assigned_to IS NOT OLD.assigned_to OR NEW.project_id IS NOT OLD.project_id
           OR NEW.title<>OLD.title OR NEW.description<>OLD.description OR NEW.dependencies<>OLD.dependencies))
BEGIN
    SELECT RAISE(ABORT, 'Invalid task transition or changed grant');
END;
CREATE TRIGGER record_agent_result AFTER UPDATE OF status,control ON tasks
WHEN NEW.status IN ('completed','failed') AND NEW.assigned_to IS NOT NULL
BEGIN
    UPDATE agents SET last_state=CASE WHEN NEW.control='cancelled' THEN 'cancelled' ELSE NEW.status END
        WHERE owner_id=NEW.owner_id AND name=NEW.assigned_to;
END;

CREATE VIEW workflow_tasks AS
SELECT t.*, t.rowid AS queue_position, CASE
    WHEN t.control<>'active' THEN t.control
    WHEN t.status<>'pending' THEN t.status
    WHEN EXISTS (
        SELECT 1 FROM agents a WHERE a.owner_id=t.owner_id AND a.paused=1 AND
            (a.name=t.assigned_to OR (a.name='Reviewer' AND t.review=1))
    ) THEN 'waiting'
    WHEN t.approval_status='awaiting_approval' OR
        (t.tool IS NOT NULL AND t.approval_status='approved' AND coalesce(t.grant_until,0)<=unixepoch())
        OR EXISTS (
        SELECT 1 FROM task_dependencies d LEFT JOIN tasks p
          ON p.owner_id=d.owner_id AND p.id=d.depends_on
        WHERE d.owner_id=t.owner_id AND d.task_id=t.id AND p.status IS NOT 'completed'
    ) THEN 'waiting'
    ELSE 'assigned' END AS state,
    CASE WHEN t.status='pending' AND t.tool IS NOT NULL AND t.approval_status='approved'
        AND coalesce(t.grant_until,0)<=unixepoch() THEN 'awaiting_approval'
        ELSE t.approval_status END AS effective_approval
FROM tasks t;

CREATE VIEW agent_status AS
SELECT a.*, CASE
    WHEN a.paused THEN 'paused'
    WHEN count(*) FILTER (WHERE t.state='running')>0 THEN 'running'
    WHEN count(*) FILTER (WHERE t.state='assigned')>0 THEN 'assigned'
    WHEN count(*) FILTER (WHERE t.state='waiting')>0 THEN 'waiting'
    WHEN count(*) FILTER (WHERE t.state='paused')>0 THEN 'paused'
    ELSE a.last_state END AS state,
    count(*) FILTER (WHERE t.state IN ('assigned','waiting','running')) AS workload,
    max(t.id) FILTER (WHERE t.state='running') AS running_task
FROM agents a LEFT JOIN workflow_tasks t ON t.owner_id=a.owner_id AND
    (a.name=t.assigned_to OR (a.name='Reviewer' AND t.review=1 AND t.status='running'))
GROUP BY a.owner_id,a.name;

CREATE TABLE agent_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    run_id TEXT,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('assignment','context','handoff','feedback','revision','result','retry','control')),
    body TEXT NOT NULL CHECK(length(body)<=8192),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX messages_by_task ON agent_messages(owner_id,task_id,id);
CREATE INDEX messages_by_owner ON agent_messages(owner_id,id);

CREATE TABLE agent_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL REFERENCES customers(id),
    task_id TEXT,
    run_id TEXT,
    agent TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    outcome TEXT NOT NULL,
    duration_ms INTEGER NOT NULL CHECK(duration_ms>=0),
    input_tokens INTEGER NOT NULL DEFAULT 0 CHECK(input_tokens>=0),
    output_tokens INTEGER NOT NULL DEFAULT 0 CHECK(output_tokens>=0),
    estimated INTEGER NOT NULL DEFAULT 0 CHECK(estimated IN (0,1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id)
);
CREATE INDEX calls_by_agent ON agent_calls(owner_id,agent COLLATE NOCASE,id);
CREATE INDEX calls_by_run ON agent_calls(owner_id,run_id);
