-- Workflows that start on a schedule or when another system calls. Each one holds the exact
-- plan the customer chose. It cannot change, so a standing approval covers only that plan.
CREATE TABLE automations (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=36 AND id GLOB 'AUT-*'),
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK(length(trim(name)) BETWEEN 1 AND 100),
    kind TEXT NOT NULL CHECK(kind IN ('schedule','webhook')),
    mode TEXT NOT NULL CHECK(mode IN ('ask','run')),
    project_id TEXT,
    objective TEXT NOT NULL CHECK(length(trim(objective)) BETWEEN 1 AND 8000),
    analysis_json TEXT NOT NULL CHECK(json_valid(analysis_json)),
    plan_json TEXT NOT NULL CHECK(json_valid(plan_json)),
    settings_json TEXT NOT NULL CHECK(json_valid(settings_json)),
    digest TEXT NOT NULL CHECK(length(digest)=64),
    schedule_json TEXT CHECK(schedule_json IS NULL OR json_valid(schedule_json)),
    key_sha256 TEXT CHECK(length(key_sha256)=64),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    paused_reason TEXT CHECK(length(paused_reason)<=300),
    next_at INTEGER,
    resumed_at INTEGER NOT NULL DEFAULT (unixepoch()),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    UNIQUE(owner_id,name),
    CHECK((kind='schedule')=(schedule_json IS NOT NULL) AND (kind='webhook')=(key_sha256 IS NOT NULL))
);
CREATE INDEX automations_due ON automations(next_at) WHERE enabled=1 AND next_at IS NOT NULL;
CREATE TRIGGER exact_automation BEFORE UPDATE OF
    id,owner_id,kind,mode,project_id,objective,analysis_json,plan_json,settings_json,digest,schedule_json ON automations
BEGIN
    SELECT RAISE(ABORT, 'An automation cannot change. Create a new one');
END;

-- A run is recorded before its workflow exists, so an interruption neither loses nor repeats it.
CREATE TABLE automation_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    automation_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'starting' CHECK(status IN ('starting','started','skipped','failed')),
    reason TEXT CHECK(length(reason)<=300),
    event_key TEXT CHECK(length(event_key) BETWEEN 1 AND 200),
    file_id TEXT,
    workflow_id TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(automation_id,event_key),
    FOREIGN KEY(owner_id,automation_id) REFERENCES automations(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX automation_runs_recent ON automation_runs(automation_id,id);
CREATE TRIGGER automation_run_state BEFORE UPDATE OF status ON automation_runs
WHEN OLD.status<>'starting'
BEGIN
    SELECT RAISE(ABORT, 'A run starts at most once');
END;
