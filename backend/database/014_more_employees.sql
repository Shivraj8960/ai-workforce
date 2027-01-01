-- Add Developer, QA Engineer, Project Manager, Marketer and Sales employees.
-- The allowed specialties now live in the application, which validates every
-- write. The database keeps a format check, so a later specialty needs no
-- schema change. Both triggers that refer to specialty are restored here.
DROP TRIGGER specialize_builtin;
DROP TRIGGER immutable_approved_workflow_task;
DROP TRIGGER provision_workforce;
ALTER TABLE agents ADD COLUMN saved_specialty TEXT;
UPDATE agents SET saved_specialty=specialty;
ALTER TABLE agents DROP COLUMN specialty;
ALTER TABLE agents ADD COLUMN specialty TEXT NOT NULL DEFAULT 'writer'
    CHECK(length(specialty) BETWEEN 2 AND 32 AND specialty NOT GLOB '*[^a-z_]*');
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

CREATE TRIGGER provision_workforce AFTER INSERT ON customers BEGIN
    INSERT INTO agents(owner_id,name,role,goal,specialty) VALUES
        (NEW.id,'Researcher','Research AI','Find and organize useful information','researcher'),
        (NEW.id,'Analyst','Analysis AI','Analyze information and identify insights','analyst'),
        (NEW.id,'Writer','Writing AI','Create clear and personalized content','writer'),
        (NEW.id,'Designer','Design AI','Create layouts, UX concepts, and design specifications','designer'),
        (NEW.id,'Executor','Execution AI','Execute approved actions','executor'),
        (NEW.id,'Reviewer','Review AI','Review results and identify improvements','reviewer'),
        (NEW.id,'Developer','Development AI','Build complete, working websites and software','developer'),
        (NEW.id,'QA Engineer','Quality AI','Define acceptance checks and find defects','qa'),
        (NEW.id,'Project Manager','Project AI','Turn goals into scope, milestones and schedules','project_manager'),
        (NEW.id,'Marketer','Marketing AI','Plan campaigns and write marketing content','marketer'),
        (NEW.id,'Sales','Sales AI','Prepare pitches, proposals and outreach','sales');
END;

-- Existing workspaces get the new employees too. An employee the customer
-- already created under the same name is left exactly as it is.
INSERT OR IGNORE INTO agents(owner_id,name,role,goal,specialty)
SELECT c.id,e.column1,e.column2,e.column3,e.column4 FROM customers c CROSS JOIN (VALUES
    ('Developer','Development AI','Build complete, working websites and software','developer'),
    ('QA Engineer','Quality AI','Define acceptance checks and find defects','qa'),
    ('Project Manager','Project AI','Turn goals into scope, milestones and schedules','project_manager'),
    ('Marketer','Marketing AI','Plan campaigns and write marketing content','marketer'),
    ('Sales','Sales AI','Prepare pitches, proposals and outreach','sales')
) e;
