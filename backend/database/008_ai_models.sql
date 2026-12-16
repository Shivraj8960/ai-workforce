-- Tenant-owned model preferences and encrypted credentials. Provider-reported
-- facts are nullable: discovery must not invent capabilities, prices or quotas.
CREATE TABLE ai_model_preferences (
    owner_id TEXT PRIMARY KEY NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    execution_mode TEXT NOT NULL DEFAULT 'auto'
        CHECK(execution_mode IN ('auto','best_quality','fast','low_cost','free_tier','local_only','manual')),
    manual_provider TEXT,
    manual_model TEXT,
    response_cache_enabled INTEGER NOT NULL DEFAULT 0
        CHECK(response_cache_enabled IN (0,1)),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    CHECK((execution_mode='manual' AND manual_provider IS NOT NULL AND manual_model IS NOT NULL)
       OR (execution_mode<>'manual' AND manual_provider IS NULL AND manual_model IS NULL)),
    CHECK(manual_provider IS NULL OR manual_provider IN
        ('openai','anthropic','gemini','groq','nim','openrouter','ollama','deepseek','mistral','compatible','mercury'))
);

CREATE TABLE ai_agent_model_preferences (
    owner_id TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,agent_name),
    FOREIGN KEY(owner_id,agent_name) REFERENCES agents(owner_id,name) ON DELETE CASCADE,
    CHECK((provider IS NULL AND model IS NULL) OR (provider IS NOT NULL AND model IS NOT NULL)),
    CHECK(provider IS NULL OR provider IN
        ('openai','anthropic','gemini','groq','nim','openrouter','ollama','deepseek','mistral','compatible','mercury'))
);

CREATE TABLE ai_provider_credentials (
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK(provider IN
        ('openai','anthropic','gemini','groq','nim','openrouter','deepseek','mistral','compatible')),
    key_version INTEGER NOT NULL CHECK(key_version BETWEEN 1 AND 255),
    ciphertext BLOB NOT NULL CHECK(typeof(ciphertext)='blob' AND length(ciphertext) BETWEEN 29 AND 8192),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,provider)
);

CREATE TABLE ai_models (
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK(provider IN
        ('openai','anthropic','gemini','groq','nim','openrouter','ollama','deepseek','mistral','compatible','mercury')),
    model TEXT NOT NULL CHECK(length(model) BETWEEN 1 AND 160),
    availability TEXT NOT NULL
        CHECK(availability IN ('configured','available','unavailable','unverified')),
    capabilities_json TEXT NOT NULL DEFAULT '[]'
        CHECK(json_valid(capabilities_json) AND json_type(capabilities_json)='array'),
    metadata_json TEXT NOT NULL DEFAULT '{}'
        CHECK(json_valid(metadata_json) AND json_type(metadata_json)='object' AND length(metadata_json)<=8192),
    context_window INTEGER CHECK(context_window IS NULL OR context_window BETWEEN 1 AND 10000000),
    max_output_tokens INTEGER CHECK(max_output_tokens IS NULL OR max_output_tokens BETWEEN 1 AND 1000000),
    input_price_micros_per_million INTEGER
        CHECK(input_price_micros_per_million IS NULL OR input_price_micros_per_million BETWEEN 0 AND 1000000000000),
    output_price_micros_per_million INTEGER
        CHECK(output_price_micros_per_million IS NULL OR output_price_micros_per_million BETWEEN 0 AND 1000000000000),
    rate_limit_requests_per_minute INTEGER
        CHECK(rate_limit_requests_per_minute IS NULL OR rate_limit_requests_per_minute>=0),
    rate_limit_tokens_per_minute INTEGER
        CHECK(rate_limit_tokens_per_minute IS NULL OR rate_limit_tokens_per_minute>=0),
    source TEXT NOT NULL DEFAULT 'configured'
        CHECK(source IN ('configured','discovered','verification','operator')),
    verified_at INTEGER,
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,provider,model)
);
CREATE INDEX ai_models_by_availability ON ai_models(owner_id,availability,provider,model);

CREATE TABLE ai_provider_circuit_breakers (
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    provider TEXT NOT NULL CHECK(provider IN
        ('openai','anthropic','gemini','groq','nim','openrouter','ollama','deepseek','mistral','compatible','mercury')),
    consecutive_failures INTEGER NOT NULL DEFAULT 0 CHECK(consecutive_failures BETWEEN 0 AND 1000),
    open_until INTEGER NOT NULL DEFAULT 0,
    last_outcome TEXT,
    updated_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,provider)
);

ALTER TABLE agent_calls ADD COLUMN execution_mode TEXT NOT NULL DEFAULT 'auto'
    CHECK(execution_mode IN ('auto','best_quality','fast','low_cost','free_tier','local_only','manual'));
ALTER TABLE agent_calls ADD COLUMN route_reason_json TEXT NOT NULL DEFAULT '{}'
    CHECK(json_valid(route_reason_json) AND json_type(route_reason_json)='object' AND length(route_reason_json)<=8192);
ALTER TABLE agent_calls ADD COLUMN cost_micros INTEGER CHECK(cost_micros IS NULL OR cost_micros>=0);
ALTER TABLE agent_calls ADD COLUMN cost_status TEXT NOT NULL DEFAULT 'unknown'
    CHECK(cost_status IN ('unknown','configured_estimate','provider_reported'));
ALTER TABLE agent_calls ADD COLUMN cache_hit INTEGER NOT NULL DEFAULT 0 CHECK(cache_hit IN (0,1));
ALTER TABLE agent_calls ADD COLUMN retries INTEGER NOT NULL DEFAULT 0 CHECK(retries BETWEEN 0 AND 2);

CREATE TABLE ai_response_cache (
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    cache_key BLOB NOT NULL CHECK(typeof(cache_key)='blob' AND length(cache_key)=32),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    configuration_version TEXT NOT NULL CHECK(length(configuration_version) BETWEEN 1 AND 128),
    response TEXT NOT NULL CHECK(length(response)<=64000 AND instr(response,char(0))=0),
    input_tokens INTEGER CHECK(input_tokens IS NULL OR input_tokens>=0),
    output_tokens INTEGER CHECK(output_tokens IS NULL OR output_tokens>=0),
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    PRIMARY KEY(owner_id,cache_key)
);
CREATE INDEX ai_response_cache_expiry ON ai_response_cache(owner_id,expires_at);

CREATE TABLE ai_model_evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    dataset_id TEXT NOT NULL CHECK(length(dataset_id) BETWEEN 1 AND 128),
    case_id TEXT NOT NULL CHECK(length(case_id) BETWEEN 1 AND 128),
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    evaluation_kind TEXT NOT NULL CHECK(evaluation_kind IN ('synthetic','live')),
    outcome TEXT NOT NULL CHECK(outcome IN ('passed','failed','error','cancelled')),
    latency_ms INTEGER CHECK(latency_ms IS NULL OR latency_ms>=0),
    input_tokens INTEGER CHECK(input_tokens IS NULL OR input_tokens>=0),
    output_tokens INTEGER CHECK(output_tokens IS NULL OR output_tokens>=0),
    cost_micros INTEGER CHECK(cost_micros IS NULL OR cost_micros>=0),
    measured INTEGER NOT NULL DEFAULT 1 CHECK(measured IN (0,1)),
    detail_json TEXT NOT NULL DEFAULT '{}'
        CHECK(json_valid(detail_json) AND json_type(detail_json)='object' AND length(detail_json)<=4096),
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX ai_evaluations_by_model ON ai_model_evaluations(owner_id,provider,model,created_at DESC);
