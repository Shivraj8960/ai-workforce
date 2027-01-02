-- Emails about finished work and about work that waits for the customer. Without a row they are on.
CREATE TABLE email_settings (
    owner_id TEXT PRIMARY KEY NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    work_updates INTEGER NOT NULL DEFAULT 1 CHECK(work_updates IN (0,1)),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
);

-- What an email should tell. Its text is written from the state of the work when it is sent.
CREATE TABLE email_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('workflow','task','automation')),
    subject_id TEXT NOT NULL CHECK(length(subject_id) BETWEEN 1 AND 100),
    state TEXT NOT NULL DEFAULT 'waiting' CHECK(state IN ('waiting','sending','sent','failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
    due_at INTEGER NOT NULL,
    sent_at INTEGER CHECK((state='sent')=(sent_at IS NOT NULL)),
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE UNIQUE INDEX email_update_waiting ON email_updates(owner_id,kind,subject_id) WHERE state='waiting';
CREATE INDEX email_updates_due ON email_updates(state,due_at);
CREATE INDEX email_updates_by_owner ON email_updates(owner_id,sent_at);
