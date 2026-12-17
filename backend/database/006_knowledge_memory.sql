-- Tenant-owned persistent knowledge, retrieval, citations and controlled memory.
CREATE UNIQUE INDEX files_owner_id ON customer_files(owner_id,id);

CREATE TABLE knowledge_settings (
    owner_id TEXT PRIMARY KEY NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    memory_retention_days INTEGER NOT NULL DEFAULT 365 CHECK(memory_retention_days BETWEEN 1 AND 3650),
    document_retention_days INTEGER NOT NULL DEFAULT 365 CHECK(document_retention_days BETWEEN 1 AND 3650),
    external_context_allowed INTEGER NOT NULL DEFAULT 0 CHECK(external_context_allowed IN (0,1)),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch())
);

CREATE TABLE knowledge_bases (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    project_id TEXT,
    name TEXT NOT NULL CHECK(length(trim(name)) BETWEEN 1 AND 100),
    description TEXT NOT NULL DEFAULT '' CHECK(length(description)<=1000),
    visibility TEXT NOT NULL DEFAULT 'private' CHECK(visibility IN ('private','project','shared')),
    shared_approved INTEGER NOT NULL DEFAULT 0 CHECK(shared_approved IN (0,1)),
    agent_name TEXT COLLATE NOCASE,
    external_provider_allowed INTEGER NOT NULL DEFAULT 0 CHECK(external_provider_allowed IN (0,1)),
    retention_days INTEGER NOT NULL DEFAULT 365 CHECK(retention_days BETWEEN 1 AND 3650),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    UNIQUE(owner_id,name),
    FOREIGN KEY(owner_id,project_id) REFERENCES projects(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,agent_name) REFERENCES agents(owner_id,name) ON DELETE RESTRICT
);
CREATE INDEX knowledge_bases_by_project ON knowledge_bases(owner_id,project_id,visibility);

CREATE TABLE knowledge_permissions (
    owner_id TEXT NOT NULL,
    base_id TEXT NOT NULL,
    principal_type TEXT NOT NULL CHECK(principal_type IN ('customer','workforce','agent')),
    principal TEXT NOT NULL,
    can_read INTEGER NOT NULL DEFAULT 0 CHECK(can_read IN (0,1)),
    can_external INTEGER NOT NULL DEFAULT 0 CHECK(can_external IN (0,1)),
    granted_at INTEGER NOT NULL DEFAULT (unixepoch()),
    granted_by TEXT NOT NULL REFERENCES customers(id),
    PRIMARY KEY(owner_id,base_id,principal_type,principal),
    FOREIGN KEY(owner_id,base_id) REFERENCES knowledge_bases(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX knowledge_permissions_principal ON knowledge_permissions(owner_id,principal_type,principal);

CREATE TABLE knowledge_documents (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    base_id TEXT NOT NULL,
    name TEXT NOT NULL CHECK(length(trim(name)) BETWEEN 1 AND 150),
    source_type TEXT NOT NULL CHECK(source_type IN ('upload','website','deliverable','project_file')),
    source_uri TEXT,
    current_version INTEGER NOT NULL DEFAULT 1 CHECK(current_version>=1),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued','processing','indexed','failed','cancelled')),
    progress INTEGER NOT NULL DEFAULT 0 CHECK(progress BETWEEN 0 AND 100),
    embedding_state TEXT NOT NULL DEFAULT 'pending'
        CHECK(embedding_state IN ('pending','ready','disabled','partial','failed')),
    error_code TEXT,
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    UNIQUE(owner_id,base_id,name),
    FOREIGN KEY(owner_id,base_id) REFERENCES knowledge_bases(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX knowledge_documents_by_base ON knowledge_documents(owner_id,base_id,status,updated_at DESC);
CREATE INDEX knowledge_documents_expiry ON knowledge_documents(expires_at);

CREATE TABLE knowledge_document_versions (
    owner_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version>=1),
    file_id TEXT,
    content_sha256 TEXT CHECK(content_sha256 IS NULL OR length(content_sha256)=64),
    media_type TEXT NOT NULL CHECK(length(media_type)<=100),
    source_uri TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(metadata_json) AND json_type(metadata_json)='object'),
    extracted_chars INTEGER NOT NULL DEFAULT 0 CHECK(extracted_chars>=0),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,document_id,version),
    FOREIGN KEY(owner_id,document_id) REFERENCES knowledge_documents(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,file_id) REFERENCES customer_files(owner_id,id) ON DELETE RESTRICT
);
CREATE INDEX knowledge_versions_file ON knowledge_document_versions(owner_id,file_id);

CREATE TABLE knowledge_jobs (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version>=1),
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK(state IN ('pending','running','completed','failed','cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND 3),
    available_at INTEGER NOT NULL DEFAULT (unixepoch()),
    lease_token TEXT,
    lease_until INTEGER,
    last_error TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,document_id,version),
    FOREIGN KEY(owner_id,document_id,version)
        REFERENCES knowledge_document_versions(owner_id,document_id,version) ON DELETE CASCADE,
    CHECK((state='running' AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
       OR (state<>'running' AND lease_token IS NULL AND lease_until IS NULL))
);
CREATE INDEX knowledge_jobs_ready ON knowledge_jobs(state,available_at,created_at);

CREATE TABLE knowledge_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    chunk_index INTEGER NOT NULL CHECK(chunk_index>=0),
    text TEXT NOT NULL CHECK(length(text) BETWEEN 1 AND 12000),
    token_estimate INTEGER NOT NULL CHECK(token_estimate>=0),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    UNIQUE(owner_id,id,document_id,version),
    UNIQUE(owner_id,document_id,version,chunk_index),
    FOREIGN KEY(owner_id,document_id,version)
        REFERENCES knowledge_document_versions(owner_id,document_id,version) ON DELETE CASCADE
);
CREATE INDEX knowledge_chunks_by_document ON knowledge_chunks(owner_id,document_id,version,chunk_index);

CREATE VIRTUAL TABLE knowledge_chunks_fts USING fts5(
    text, content='knowledge_chunks', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER knowledge_chunks_fts_insert AFTER INSERT ON knowledge_chunks BEGIN
    INSERT INTO knowledge_chunks_fts(rowid,text) VALUES(NEW.id,NEW.text);
END;
CREATE TRIGGER knowledge_chunks_fts_delete AFTER DELETE ON knowledge_chunks BEGIN
    INSERT INTO knowledge_chunks_fts(knowledge_chunks_fts,rowid,text)
        VALUES('delete',OLD.id,OLD.text);
END;
CREATE TRIGGER knowledge_chunks_fts_update AFTER UPDATE OF text ON knowledge_chunks BEGIN
    INSERT INTO knowledge_chunks_fts(knowledge_chunks_fts,rowid,text)
        VALUES('delete',OLD.id,OLD.text);
    INSERT INTO knowledge_chunks_fts(rowid,text) VALUES(NEW.id,NEW.text);
END;

CREATE TABLE knowledge_embeddings (
    owner_id TEXT NOT NULL,
    chunk_id INTEGER NOT NULL,
    provider TEXT NOT NULL CHECK(length(provider)<=32),
    model TEXT NOT NULL CHECK(length(model)<=160),
    dimensions INTEGER NOT NULL CHECK(dimensions BETWEEN 1 AND 8192),
    vector BLOB NOT NULL CHECK(typeof(vector)='blob' AND length(vector)=dimensions*4),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,chunk_id,provider,model),
    FOREIGN KEY(owner_id,chunk_id) REFERENCES knowledge_chunks(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX knowledge_embeddings_model ON knowledge_embeddings(owner_id,provider,model,dimensions);

CREATE TABLE memory_records (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    project_id TEXT,
    agent TEXT COLLATE NOCASE,
    memory_type TEXT NOT NULL CHECK(memory_type IN (
        'short_term','preference','task_result','execution_experience','reviewer_feedback',
        'customer_correction','conversation','workflow_template','note'
    )),
    visibility TEXT NOT NULL DEFAULT 'private' CHECK(visibility IN ('private','project','shared')),
    shared_approved INTEGER NOT NULL DEFAULT 0 CHECK(shared_approved IN (0,1)),
    external_allowed INTEGER NOT NULL DEFAULT 0 CHECK(external_allowed IN (0,1)),
    provenance TEXT NOT NULL CHECK(length(trim(provenance)) BETWEEN 1 AND 100),
    content TEXT NOT NULL CHECK(length(trim(content)) BETWEEN 1 AND 16000),
    content_hash TEXT NOT NULL CHECK(length(content_hash)=64),
    scope_key TEXT NOT NULL,
    permissions_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(permissions_json) AND json_type(permissions_json)='object'),
    embedding_state TEXT NOT NULL DEFAULT 'pending'
        CHECK(embedding_state IN ('pending','ready','disabled','failed')),
    retention_policy TEXT NOT NULL DEFAULT '365d'
        CHECK(retention_policy IN ('30d','90d','365d','permanent','custom')),
    expires_at INTEGER,
    source_task_id TEXT,
    source_workflow_id TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,id),
    UNIQUE(owner_id,content_hash,scope_key),
    FOREIGN KEY(owner_id,project_id) REFERENCES projects(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,agent) REFERENCES agents(owner_id,name) ON DELETE RESTRICT,
    FOREIGN KEY(owner_id,source_task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,source_workflow_id) REFERENCES workflows(owner_id,id) ON DELETE CASCADE,
    CHECK((retention_policy='permanent' AND expires_at IS NULL)
       OR (retention_policy<>'permanent' AND expires_at IS NOT NULL))
);
CREATE INDEX memory_records_by_scope ON memory_records(owner_id,project_id,agent,memory_type,updated_at DESC);
CREATE INDEX memory_records_expiry ON memory_records(expires_at);

CREATE TABLE memory_index_jobs (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK(state IN ('pending','running','completed','failed','cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND 3),
    available_at INTEGER NOT NULL DEFAULT (unixepoch()),
    lease_token TEXT,
    lease_until INTEGER,
    last_error TEXT,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,memory_id),
    FOREIGN KEY(owner_id,memory_id) REFERENCES memory_records(owner_id,id) ON DELETE CASCADE,
    CHECK((state='running' AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
       OR (state<>'running' AND lease_token IS NULL AND lease_until IS NULL))
);
CREATE INDEX memory_jobs_ready ON memory_index_jobs(state,available_at,created_at);

CREATE TABLE memory_embeddings (
    owner_id TEXT NOT NULL,
    memory_id TEXT NOT NULL,
    provider TEXT NOT NULL CHECK(length(provider)<=32),
    model TEXT NOT NULL CHECK(length(model)<=160),
    dimensions INTEGER NOT NULL CHECK(dimensions BETWEEN 1 AND 8192),
    vector BLOB NOT NULL CHECK(typeof(vector)='blob' AND length(vector)=dimensions*4),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,memory_id,provider,model),
    FOREIGN KEY(owner_id,memory_id) REFERENCES memory_records(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX memory_embeddings_model ON memory_embeddings(owner_id,provider,model,dimensions);

CREATE VIRTUAL TABLE memory_records_fts USING fts5(
    content, content='memory_records', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER memory_records_fts_insert AFTER INSERT ON memory_records BEGIN
    INSERT INTO memory_records_fts(rowid,content) VALUES(NEW.rowid,NEW.content);
END;
CREATE TRIGGER memory_records_fts_delete AFTER DELETE ON memory_records BEGIN
    INSERT INTO memory_records_fts(memory_records_fts,rowid,content)
        VALUES('delete',OLD.rowid,OLD.content);
END;
CREATE TRIGGER memory_records_fts_update AFTER UPDATE OF content ON memory_records BEGIN
    INSERT INTO memory_records_fts(memory_records_fts,rowid,content)
        VALUES('delete',OLD.rowid,OLD.content);
    INSERT INTO memory_records_fts(rowid,content) VALUES(NEW.rowid,NEW.content);
END;

CREATE TABLE retrieval_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    project_id TEXT,
    task_id TEXT,
    agent TEXT,
    query_hash TEXT NOT NULL CHECK(length(query_hash)=64),
    returned_chunks INTEGER NOT NULL DEFAULT 0 CHECK(returned_chunks BETWEEN 0 AND 50),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    FOREIGN KEY(owner_id,project_id) REFERENCES projects(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE
);
CREATE INDEX retrieval_events_owner ON retrieval_events(owner_id,created_at DESC);

CREATE TABLE source_citations (
    id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    citation_key TEXT NOT NULL CHECK(length(citation_key) BETWEEN 2 AND 16),
    evidence_status TEXT NOT NULL DEFAULT 'attribution_checked'
        CHECK(evidence_status IN ('attribution_checked','source_resolved')),
    document_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    chunk_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE(owner_id,task_id,citation_key),
    FOREIGN KEY(owner_id,task_id) REFERENCES tasks(owner_id,id) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,document_id,version)
        REFERENCES knowledge_document_versions(owner_id,document_id,version) ON DELETE CASCADE,
    FOREIGN KEY(owner_id,chunk_id,document_id,version)
        REFERENCES knowledge_chunks(owner_id,id,document_id,version) ON DELETE CASCADE
);
CREATE INDEX citations_by_task ON source_citations(owner_id,task_id,created_at);
