-- Questions of customers to the operator. Each new message moves the request to the other side.
CREATE TABLE support_requests (
    id TEXT PRIMARY KEY NOT NULL CHECK(length(id)=32),
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    subject TEXT NOT NULL CHECK(length(trim(subject)) BETWEEN 1 AND 150),
    status TEXT NOT NULL DEFAULT 'waiting' CHECK(status IN ('waiting','answered','closed')),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id)
);
CREATE INDEX support_requests_by_owner ON support_requests(owner_id,updated_at);
CREATE INDEX support_requests_by_status ON support_requests(status,updated_at);

CREATE TABLE support_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    author TEXT NOT NULL CHECK(author IN ('customer','operator')),
    body TEXT NOT NULL CHECK(length(trim(body)) BETWEEN 1 AND 4000),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    FOREIGN KEY(owner_id,request_id) REFERENCES support_requests(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX support_messages_by_request ON support_messages(owner_id,request_id,id);
CREATE TRIGGER support_message_is_fixed BEFORE UPDATE ON support_messages BEGIN
    SELECT RAISE(ABORT, 'A message cannot change');
END;

-- The operator's numbers look at all customers in a period. The other indexes start with the customer.
CREATE INDEX security_events_by_time ON security_events(created_at);
CREATE INDEX api_usage_by_day ON api_usage(day,owner_id);
CREATE INDEX ai_spending_by_time ON ai_spending(created_at);
CREATE INDEX agent_calls_by_time ON agent_calls(created_at);
CREATE INDEX workflows_by_end ON workflows(completed_at) WHERE completed_at IS NOT NULL;
