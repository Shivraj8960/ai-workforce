-- SQLite cannot widen a CHECK constraint in place. Rebuild the table with the
-- same columns, keys, index and trigger, adding only the 'html' format.
CREATE TABLE workflow_deliverables_next (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    file_id TEXT NOT NULL REFERENCES customer_files(id) ON DELETE CASCADE,
    agent TEXT NOT NULL,
    format TEXT NOT NULL CHECK(format IN ('md','txt','pdf','csv','json','py','js','html','zip')),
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
INSERT INTO workflow_deliverables_next(
    id,owner_id,workflow_id,task_id,file_id,agent,format,content_type,
    size,sha256,criteria_json,qa_json,accepted,created_at
) SELECT
    id,owner_id,workflow_id,task_id,file_id,agent,format,content_type,
    size,sha256,criteria_json,qa_json,accepted,created_at
FROM workflow_deliverables ORDER BY rowid;
DROP TABLE workflow_deliverables;
ALTER TABLE workflow_deliverables_next RENAME TO workflow_deliverables;
CREATE INDEX deliverables_by_workflow ON workflow_deliverables(owner_id,workflow_id,created_at DESC);
CREATE TRIGGER deliverable_file_owner BEFORE INSERT ON workflow_deliverables
WHEN NOT EXISTS (SELECT 1 FROM customer_files f WHERE f.id=NEW.file_id AND f.owner_id=NEW.owner_id)
BEGIN
    SELECT RAISE(ABORT, 'Invalid deliverable owner');
END;
