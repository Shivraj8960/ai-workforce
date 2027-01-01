-- Exact browser steps that the Computer Agent asks for while it works on a workflow task.
-- A row never changes what it asks for, and runs at most once after the customer approved it.
CREATE TABLE computer_proposals (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=36 AND id GLOB 'CMP-*'),
    owner_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    device_record_id TEXT NOT NULL,
    round INTEGER NOT NULL CHECK(round BETWEEN 1 AND 100),
    goal TEXT NOT NULL CHECK(length(goal) BETWEEN 1 AND 500),
    steps_json TEXT NOT NULL CHECK(
        json_valid(steps_json) AND json_type(steps_json)='array' AND length(steps_json)<=60000
    ),
    digest TEXT NOT NULL CHECK(length(digest)=64),
    status TEXT NOT NULL DEFAULT 'waiting' CHECK(status IN (
        'waiting','approved','running','completed','stopped','uncertain','rejected','withdrawn'
    )),
    -- What happened with each step, and the last page that the browser showed.
    results_json TEXT NOT NULL DEFAULT '[]' CHECK(
        json_valid(results_json) AND json_type(results_json)='array' AND length(results_json)<=200000
    ),
    page_json TEXT CHECK(page_json IS NULL OR (json_valid(page_json) AND length(page_json)<=60000)),
    reason TEXT CHECK(length(reason)<=500),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    decided_at INTEGER,
    finished_at INTEGER,
    UNIQUE(task_id,round),
    FOREIGN KEY(owner_id,workflow_id) REFERENCES workflows(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,device_record_id) REFERENCES devices(owner_id,id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX computer_proposal_open ON computer_proposals(task_id)
    WHERE status IN ('waiting','approved','running');
CREATE INDEX computer_proposals_by_workflow ON computer_proposals(owner_id,workflow_id,created_at);
CREATE TRIGGER exact_computer_proposal BEFORE UPDATE OF
    id,workflow_id,task_id,device_record_id,round,goal,steps_json,digest ON computer_proposals
BEGIN
    SELECT RAISE(ABORT, 'Proposed computer steps cannot change');
END;
CREATE TRIGGER computer_proposal_state BEFORE UPDATE OF status ON computer_proposals
WHEN NOT (
    (OLD.status='waiting' AND NEW.status IN ('approved','rejected','withdrawn'))
    OR (OLD.status='approved' AND NEW.status IN ('running','waiting','withdrawn'))
    -- Back to waiting only when certainly nothing was done.
    OR (OLD.status='running' AND (NEW.status IN ('completed','stopped','uncertain')
        OR (NEW.status='waiting' AND OLD.results_json='[]')))
)
BEGIN
    SELECT RAISE(ABORT, 'Invalid computer proposal state');
END;
