-- What a customer thinks of a finished piece of work. It counts for the employee who did it.
CREATE TABLE task_ratings (
    owner_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    agent TEXT NOT NULL COLLATE NOCASE,
    good INTEGER NOT NULL CHECK(good IN (0,1)),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,task_id),
    FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,agent) REFERENCES agents(owner_id,name)
);
CREATE INDEX task_ratings_by_agent ON task_ratings(owner_id,agent,created_at);
