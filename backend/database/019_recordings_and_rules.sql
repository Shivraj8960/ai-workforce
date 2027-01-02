-- Steps on a computer that worked once, kept by the customer to run again.
CREATE TABLE computer_recordings (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=36 AND id GLOB 'REC-*'),
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 120),
    hosts_json TEXT NOT NULL CHECK(json_valid(hosts_json) AND json_type(hosts_json)='array'),
    sign_ins_json TEXT NOT NULL CHECK(json_valid(sign_ins_json) AND json_type(sign_ins_json)='array'),
    steps_json TEXT NOT NULL CHECK(
        json_valid(steps_json) AND json_type(steps_json)='array' AND length(steps_json)<=60000
    ),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,name)
);

-- Lists of steps that the customer does not want to be asked about again for a while.
-- "looking" covers lists that only open, read and scroll pages of these websites.
-- "exact" covers one list, step for step.
CREATE TABLE computer_rules (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=36 AND id GLOB 'RUL-*'),
    owner_id TEXT NOT NULL,
    device_record_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('looking','exact')),
    label TEXT NOT NULL CHECK(length(label) BETWEEN 1 AND 500),
    hosts_json TEXT NOT NULL CHECK(json_valid(hosts_json) AND json_type(hosts_json)='array'),
    steps_digest TEXT CHECK((kind='exact')=(steps_digest IS NOT NULL) AND length(steps_digest)=64),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    expires_at INTEGER NOT NULL CHECK(expires_at>created_at AND expires_at<=created_at+2678400),
    uses INTEGER NOT NULL DEFAULT 0,
    last_used_at INTEGER,
    FOREIGN KEY(owner_id,device_record_id) REFERENCES devices(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX computer_rules_by_device ON computer_rules(owner_id,device_record_id,expires_at);
CREATE TRIGGER exact_computer_rule BEFORE UPDATE OF
    id,device_record_id,kind,label,hosts_json,steps_digest,created_at,expires_at ON computer_rules
BEGIN
    SELECT RAISE(ABORT, 'A rule cannot change');
END;
-- The rule that approved this list, if the customer was not asked. The rule itself may be gone by now.
ALTER TABLE computer_proposals ADD COLUMN rule_id TEXT;
