-- Which version of the operator's terms and privacy policy a customer accepted, and when.
CREATE TABLE legal_acceptances (
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    version TEXT NOT NULL CHECK(length(version)=32),
    accepted_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,version)
);
CREATE TRIGGER legal_acceptance_is_fixed BEFORE UPDATE ON legal_acceptances BEGIN
    SELECT RAISE(ABORT, 'An acceptance cannot change');
END;
