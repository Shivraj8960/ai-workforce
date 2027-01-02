-- What a customer shows to the other people in the team. They can look at it and copy it, never change it.
-- A share ends with the membership of its owner or with the thing itself.
CREATE TABLE team_shares (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=32),
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    team_owner_id TEXT NOT NULL,
    organization_id TEXT NOT NULL,
    project_id TEXT,
    agent_name TEXT COLLATE NOCASE,
    file_id TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    CHECK((project_id IS NOT NULL)+(agent_name IS NOT NULL)+(file_id IS NOT NULL)=1),
    UNIQUE(owner_id,project_id),
    UNIQUE(owner_id,agent_name),
    UNIQUE(owner_id,file_id),
    FOREIGN KEY(team_owner_id,organization_id,owner_id)
        REFERENCES organization_members(owner_id,organization_id,member_id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,project_id) REFERENCES projects(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,agent_name) REFERENCES agents(owner_id,name) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,file_id) REFERENCES customer_files(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX team_shares_by_team ON team_shares(team_owner_id,organization_id,created_at);
CREATE TRIGGER team_share_is_fixed BEFORE UPDATE ON team_shares BEGIN
    SELECT RAISE(ABORT, 'A share cannot change');
END;
