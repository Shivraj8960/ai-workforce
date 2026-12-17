CREATE TABLE customers (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(id)) > 0),
    email TEXT NOT NULL UNIQUE COLLATE NOCASE CHECK(length(trim(email)) > 0),
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'customer',
    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE projects (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL CHECK(length(trim(name)) > 0),
    goal TEXT NOT NULL CHECK(length(trim(goal)) > 0),
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    owner_id TEXT NOT NULL REFERENCES customers(id),
    UNIQUE(owner_id, id)
);
CREATE INDEX projects_by_owner ON projects(owner_id, created_at DESC);

CREATE TABLE agents (
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    name TEXT NOT NULL COLLATE NOCASE CHECK(length(trim(name)) > 0 AND name = trim(name)),
    role TEXT NOT NULL CHECK(length(trim(role)) > 0),
    goal TEXT NOT NULL CHECK(length(trim(goal)) > 0),
    PRIMARY KEY(owner_id, name)
);

CREATE TRIGGER provision_workforce AFTER INSERT ON customers BEGIN
    INSERT INTO agents(owner_id, name, role, goal) VALUES
        (NEW.id, 'Researcher', 'Research AI', 'Find and organize useful information'),
        (NEW.id, 'Analyst', 'Analysis AI', 'Analyze information and identify insights'),
        (NEW.id, 'Writer', 'Writing AI', 'Create clear and personalized content'),
        (NEW.id, 'Designer', 'Design AI', 'Create layouts, UX concepts, and design specifications'),
        (NEW.id, 'Executor', 'Execution AI', 'Execute approved actions'),
        (NEW.id, 'Reviewer', 'Review AI', 'Review results and identify improvements');
END;

CREATE TABLE task_sequence (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    last_number INTEGER NOT NULL CHECK(typeof(last_number) = 'integer' AND last_number >= 0)
);
INSERT INTO task_sequence VALUES (1, 0);

CREATE TABLE tasks (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id) > 0),
    title TEXT NOT NULL CHECK(length(trim(title)) > 0),
    description TEXT NOT NULL DEFAULT '',
    assigned_to TEXT COLLATE NOCASE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','running','completed','failed')),
    priority TEXT NOT NULL DEFAULT 'medium',
    dependencies TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(dependencies) AND json_type(dependencies) = 'array'),
    result TEXT,
    project_id TEXT,
    owner_id TEXT NOT NULL REFERENCES customers(id),
    approval_status TEXT NOT NULL DEFAULT 'not_required'
        CHECK(approval_status IN ('not_required','awaiting_approval','approved','rejected')),
    provider TEXT,
    run_id TEXT UNIQUE,
    approval_consumed_at TEXT,
    UNIQUE(owner_id, id),
    FOREIGN KEY(owner_id, project_id) REFERENCES projects(owner_id, id),
    FOREIGN KEY(owner_id, assigned_to) REFERENCES agents(owner_id, name),
    CHECK(run_id IS NULL OR status = 'running')
);
CREATE INDEX tasks_by_project ON tasks(owner_id, project_id);
CREATE INDEX tasks_by_status ON tasks(owner_id, status);
CREATE INDEX running_tasks ON tasks(status) WHERE status = 'running';

-- Keep the ordered JSON contract. The relational projection is maintained
-- by SQLite even for legacy inserts. Deferred edges allow forward references
-- within one planner transaction, never across committed plans.
CREATE TABLE task_dependencies (
    owner_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    depends_on TEXT NOT NULL CHECK(depends_on <> task_id),
    position INTEGER NOT NULL CHECK(position >= 0),
    PRIMARY KEY(owner_id, task_id, depends_on),
    UNIQUE(owner_id, task_id, position),
    FOREIGN KEY(owner_id, task_id) REFERENCES tasks(owner_id, id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id, depends_on) REFERENCES tasks(owner_id, id) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX dependency_targets ON task_dependencies(owner_id, depends_on);

CREATE TRIGGER check_dependency BEFORE INSERT ON task_dependencies BEGIN
    SELECT RAISE(ABORT, 'Invalid dependency') WHERE NOT EXISTS (
        SELECT 1 FROM tasks t, json_each(t.dependencies) d
        WHERE t.id = NEW.task_id AND t.owner_id = NEW.owner_id
          AND d.key = NEW.position AND d.type = 'text' AND d.value = NEW.depends_on
    );
    SELECT RAISE(ABORT, 'Cyclic dependency') WHERE EXISTS (
        WITH RECURSIVE ancestors(id) AS (
            SELECT NEW.depends_on
            UNION
            SELECT d.depends_on FROM task_dependencies d JOIN ancestors a ON d.task_id = a.id
            WHERE d.owner_id = NEW.owner_id
        )
        SELECT 1 FROM ancestors WHERE id = NEW.task_id
    );
END;

CREATE TRIGGER insert_dependencies AFTER INSERT ON tasks BEGIN
    INSERT INTO task_dependencies(owner_id, task_id, depends_on, position)
        SELECT NEW.owner_id, NEW.id, value, key FROM json_each(NEW.dependencies);
    UPDATE task_sequence SET last_number = max(last_number, CAST(substr(NEW.id, 6) AS INTEGER))
        WHERE NEW.id GLOB 'TASK-[0-9]*' AND substr(NEW.id, 6) NOT GLOB '*[^0-9]*';
END;

CREATE TRIGGER replace_dependencies AFTER UPDATE OF dependencies ON tasks BEGIN
    DELETE FROM task_dependencies WHERE owner_id = NEW.owner_id AND task_id = NEW.id
        AND NOT EXISTS (SELECT 1 FROM json_each(NEW.dependencies)
                        WHERE key = position AND value = depends_on AND type = 'text');
    INSERT INTO task_dependencies(owner_id, task_id, depends_on, position)
        SELECT NEW.owner_id, NEW.id, value, key FROM json_each(NEW.dependencies)
        WHERE NOT EXISTS (SELECT 1 FROM task_dependencies
                          WHERE owner_id = NEW.owner_id AND task_id = NEW.id AND position = key);
END;

CREATE TRIGGER immutable_dependency BEFORE UPDATE ON task_dependencies BEGIN
    SELECT RAISE(ABORT, 'Change dependencies through the task');
END;
CREATE TRIGGER protect_dependency BEFORE DELETE ON task_dependencies
WHEN EXISTS (
    SELECT 1 FROM tasks t, json_each(t.dependencies) d
    WHERE t.id = OLD.task_id AND t.owner_id = OLD.owner_id
      AND d.key = OLD.position AND d.value = OLD.depends_on
) BEGIN
    SELECT RAISE(ABORT, 'Change dependencies through the task');
END;

CREATE TABLE execution_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    agent TEXT COLLATE NOCASE,
    attempt INTEGER NOT NULL CHECK(attempt >= 1),
    provider TEXT,
    status TEXT NOT NULL,
    result TEXT,
    failure_analysis TEXT,
    recovery TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    run_id TEXT UNIQUE,
    FOREIGN KEY(owner_id, task_id) REFERENCES tasks(owner_id, id),
    FOREIGN KEY(owner_id, agent) REFERENCES agents(owner_id, name)
);
CREATE INDEX history_by_task ON execution_history(owner_id, task_id, id DESC);
CREATE INDEX history_by_agent ON execution_history(owner_id, agent, id DESC);

CREATE TABLE agent_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    agent TEXT NOT NULL COLLATE NOCASE,
    task_id TEXT NOT NULL,
    memory TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(owner_id, task_id) REFERENCES tasks(owner_id, id),
    FOREIGN KEY(owner_id, agent) REFERENCES agents(owner_id, name)
);
CREATE INDEX memory_by_agent ON agent_memory(owner_id, agent, id DESC);
CREATE INDEX memory_by_task ON agent_memory(owner_id, task_id);
