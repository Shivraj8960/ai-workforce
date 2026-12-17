"""Offline, tenant-isolated model gateway and secure preference regressions."""

import base64
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import main
import providers
from ai_credentials import CredentialStorageError, decrypt, encrypt, reencrypt
from database import Database
from database.repositories import Customers
from model_gateway import ModelRoutingError, generate as generate_model, select
from workforce.store import Workforce


def _install_model(conn, owner, provider, model, *, capabilities, metadata=None,
                   availability="unverified"):
    conn.execute("""
        INSERT INTO ai_models(owner_id,provider,model,availability,capabilities_json,
            metadata_json,source)
        VALUES (?,?,?,?,?,?,'discovered')
        ON CONFLICT(owner_id,provider,model) DO UPDATE SET
            availability=excluded.availability,
            capabilities_json=excluded.capabilities_json,
            metadata_json=excluded.metadata_json
    """, (
        owner, provider, model, availability,
        json.dumps(capabilities, separators=(",", ":")),
        json.dumps(metadata or {}, separators=(",", ":")),
    ))


@pytest.fixture
def model_workspace(identity_env, monkeypatch, tmp_path):
    monkeypatch.setenv("NEX_ENV", "staging")
    monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
    monkeypatch.setenv("NEX_AI_FALLBACKS", "")
    monkeypatch.setenv("NEX_AI_STREAM", "false")
    monkeypatch.setenv("NEX_AI_CUSTOMER_PROVIDERS_ENABLED", "true")
    monkeypatch.setenv(
        "NEX_AI_CREDENTIAL_ENCRYPTION_KEY",
        base64.b64encode(b"synthetic-model-key-material-32!").decode(),
    )
    assert len(b"synthetic-model-key-material-32!") == 32
    monkeypatch.setenv("NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION", "1")
    with TestClient(main.app) as client:
        with main.database().transaction() as conn:
            Customers(conn).create("model-a", "model-a@test.invalid", "unused")
            Customers(conn).create("model-b", "model-b@test.invalid", "unused")
        auth = {
            owner: {"Authorization": "Bearer " + main.create_access_token(owner)}
            for owner in ("model-a", "model-b")
        }

        def request(path, body=None, *, owner="model-a", method="POST", status=200):
            response = client.request(url=path, method=method, json=body, headers=auth[owner])
            assert response.status_code == status, (path, response.status_code, response.text)
            return response.json() if response.content else None

        request.client = client
        request.auth = auth
        request.get = lambda path, **kwargs: request(path, method="GET", **kwargs)
        yield request


def test_credential_encryption_is_versioned_and_tenant_bound(monkeypatch):
    monkeypatch.setenv(
        "NEX_AI_CREDENTIAL_ENCRYPTION_KEY",
        base64.b64encode(b"synthetic-model-key-material-32!").decode(),
    )
    monkeypatch.setenv("NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION", "1")
    secret = "synthetic-provider-key-0123456789"
    version, ciphertext = encrypt("tenant-a", "openai", secret)
    assert version == 1 and secret.encode() not in ciphertext
    assert decrypt("tenant-a", "openai", version, ciphertext) == secret
    with pytest.raises(CredentialStorageError, match="credential_unavailable"):
        decrypt("tenant-b", "openai", version, ciphertext)

    monkeypatch.setenv("NEX_AI_CREDENTIAL_ENCRYPTION_KEYS", json.dumps({
        "1": base64.b64encode(b"synthetic-model-key-material-32!").decode(),
        "2": base64.b64encode(b"synthetic-model-key-material-v2!").decode(),
    }))
    monkeypatch.setenv("NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION", "2")
    rotated_version, rotated = reencrypt("tenant-a", "openai", version, ciphertext)
    assert rotated_version == 2
    assert decrypt("tenant-a", "openai", rotated_version, rotated) == secret


def test_registry_preferences_and_credentials_are_owner_scoped(model_workspace):
    workspace = model_workspace
    unauthenticated = workspace.client.get("/models")
    assert unauthenticated.status_code == 401
    workspace("/models/credentials", {
        "provider": "deepseek", "api_key": "synthetic-provider-key-0123456789",
    }, method="PUT")
    first = workspace.get("/models")
    second = workspace.get("/models", owner="model-b")
    assert first["preferences"]["execution_mode"] == "auto"
    assert first["providers"][0]["provider"] == "openai" or first["providers"][0]["provider"] == "mercury"
    assert next(p for p in first["providers"] if p["provider"] == "deepseek")[
        "customer_credential_configured"
    ]
    assert not next(p for p in second["providers"] if p["provider"] == "deepseek")[
        "customer_credential_configured"
    ]
    assert "synthetic-provider-key" not in str(first)
    saved = workspace("/models/preferences", {
        "execution_mode": "local_only", "response_cache_enabled": True,
    }, method="PUT")
    assert saved["execution_mode"] == "local_only"
    assert workspace.get("/models", owner="model-b")["preferences"]["execution_mode"] == "auto"


def test_agent_pins_are_tenant_scoped_and_do_not_fall_back(model_workspace):
    workspace = model_workspace
    with Database(main.DATABASE).transaction() as conn:
        _install_model(
            conn, "model-a", "ollama", "pinned-local",
            capabilities=["text_generation"], availability="available",
        )
    saved = workspace("/models/agents/Writer", {
        "provider": "ollama", "model": "pinned-local",
    }, method="PUT")
    assert saved == {"agent": "Writer", "provider": "ollama", "model": "pinned-local"}
    first = workspace.get("/models")
    pinned = next(item for item in first["agent_preferences"] if item["name"] == "Writer")
    assert pinned["explicitly_pinned"] and pinned["model"] == "pinned-local"
    with Database(main.DATABASE).read() as conn:
        agent = dict(conn.execute("""
            SELECT name,provider FROM agents WHERE owner_id=? AND name='Writer'
        """, ("model-a",)).fetchone())
    selection = select(
        Database(main.DATABASE), "model-a", agent,
        external_context_allowed=True,
    )
    assert selection.provider == "ollama" and selection.model == "pinned-local"
    assert selection.candidates == ["ollama"]
    workspace("/models/agents/Writer", {
        "provider": None, "model": None,
    }, method="PUT")
    cleared = next(
        item for item in workspace.get("/models")["agent_preferences"]
        if item["name"] == "Writer"
    )
    assert not cleared["explicitly_pinned"]
    other = next(
        item for item in workspace.get("/models", owner="model-b")["agent_preferences"]
        if item["name"] == "Writer"
    )
    assert not other["explicitly_pinned"]


def test_response_cache_requires_explicit_safe_classification_and_is_tenant_scoped(
    model_workspace, monkeypatch,
):
    workspace = model_workspace
    workspace("/models/preferences", {
        "execution_mode": "auto", "response_cache_enabled": True,
    }, method="PUT")
    with Database(main.DATABASE).transaction() as conn:
        _install_model(
            conn, "model-a", "ollama", "cache-local",
            capabilities=["text_generation"], availability="available",
        )
    calls = []

    def synthetic_generate(prompt, **kwargs):
        calls.append(prompt)
        kwargs["observe"]({
            "provider": "ollama", "model": "cache-local", "outcome": "completed",
            "duration_ms": 1, "input_tokens": 4, "output_tokens": 3,
            "estimated": False,
        })
        return {
            "provider": "ollama", "model": "cache-local",
            "result": "synthetic cache-safe answer", "input_tokens": 4,
            "output_tokens": 3, "estimated": False, "tool_calls": [],
        }

    monkeypatch.setattr(providers, "generate", synthetic_generate)
    with Database(main.DATABASE).read() as conn:
        agent = dict(conn.execute("""
            SELECT name,provider FROM agents WHERE owner_id=? AND name='Writer'
        """, ("model-a",)).fetchone())
    first = generate_model(
        Database(main.DATABASE), "model-a", agent, "synthetic safe prompt",
        external_context_allowed=True, cache_safe=True, sensitive=False,
    )
    second = generate_model(
        Database(main.DATABASE), "model-a", agent, "synthetic safe prompt",
        external_context_allowed=True, cache_safe=True, sensitive=False,
    )
    assert len(calls) == 1
    assert first["result"] == second["result"] == "synthetic cache-safe answer"
    assert second["cache_hit"] is True
    with Database(main.DATABASE).read() as conn:
        assert conn.execute("""
            SELECT count(*) FROM ai_response_cache WHERE owner_id='model-a'
        """).fetchone()[0] == 1
        assert conn.execute("""
            SELECT count(*) FROM ai_response_cache WHERE owner_id='model-b'
        """).fetchone()[0] == 0
    # An unsafe/default request must not hit or populate the workspace cache.
    uncached = generate_model(
        Database(main.DATABASE), "model-a", agent, "private synthetic prompt",
        external_context_allowed=True,
    )
    assert uncached["cache_hit"] is False and len(calls) == 2


def test_budget_settlement_uses_gateway_cost_not_legacy_global_rates(
    model_workspace, monkeypatch,
):
    monkeypatch.setenv("NEX_AI_INPUT_COST_PER_1K_USD", "99")
    monkeypatch.setenv("NEX_AI_OUTPUT_COST_PER_1K_USD", "99")
    claim = SimpleNamespace(
        task=SimpleNamespace(id="synthetic-cost-task"),
        run_id="synthetic-cost-run",
    )
    reservation = {
        "tokens": 100, "cost_micros": 500, "workflow_id": None,
    }
    with Database(main.DATABASE).transaction() as conn:
        conn.execute("""
            INSERT INTO tasks(
                id,title,owner_id,assigned_to,status,run_id,token_budget,
                cost_budget_micros,reserved_tokens,reserved_cost_micros
            ) VALUES (
                'synthetic-cost-task','Synthetic cost check','model-a','Writer',
                'running','synthetic-cost-run',1000,1000,100,500
            )
        """)
        Workforce(conn, "model-a").settle_budget(claim, reservation, [{
            "outcome": "completed", "input_tokens": 44, "output_tokens": 5,
            "estimated": False, "cost_micros": 123,
            "cost_status": "configured_estimate",
        }])
        row = conn.execute("""
            SELECT tokens_used,cost_used_micros,reserved_tokens,reserved_cost_micros
            FROM tasks WHERE owner_id='model-a' AND id='synthetic-cost-task'
        """).fetchone()
        assert tuple(row) == (49, 123, 0, 0)


def test_live_evaluation_health_persists_per_owner_and_success_closes_breaker(
    model_workspace, monkeypatch,
):
    workspace = model_workspace
    for owner in ("model-a", "model-b"):
        with Database(main.DATABASE).transaction() as conn:
            _install_model(
                conn, owner, "ollama", "breaker-local",
                capabilities=["text_generation"], availability="unverified",
            )
    calls = []

    def fail_provider(*args, **kwargs):
        calls.append("failed")
        raise providers.ProviderError("temporary")

    monkeypatch.setattr(providers, "generate", fail_provider)
    payload = {
        "provider": "ollama", "model": "breaker-local",
        "case_id": "exact_text_v1", "confirm_live": True,
    }
    for _ in range(3):
        result = workspace("/models/evaluations", payload)
        assert result["outcome"] == "error"
    assert calls == ["failed"] * 3
    first = workspace.get("/models", owner="model-a")
    second = workspace.get("/models", owner="model-b")
    assert next(p for p in first["providers"] if p["provider"] == "ollama")[
        "health"
    ]["state"] == "open"
    assert next(p for p in second["providers"] if p["provider"] == "ollama")[
        "health"
    ]["state"] == "closed"
    with pytest.raises(ModelRoutingError, match="no_eligible_model"):
        with Database(main.DATABASE).read() as conn:
            agent = dict(conn.execute("""
                SELECT name,provider FROM agents WHERE owner_id=? AND name='Writer'
            """, ("model-a",)).fetchone())
        select(
            Database(main.DATABASE), "model-a", agent,
            external_context_allowed=True,
        )

    def pass_provider(prompt, **kwargs):
        kwargs["observe"]({
            "provider": "ollama", "model": "breaker-local", "outcome": "completed",
            "duration_ms": 2, "input_tokens": 7, "output_tokens": 2,
            "estimated": False,
        })
        return {
            "provider": "ollama", "model": "breaker-local",
            "result": "NEX_AI_EVAL_PASS", "tool_calls": [],
            "input_tokens": 7, "output_tokens": 2, "estimated": False,
        }

    monkeypatch.setattr(providers, "generate", pass_provider)
    assert workspace("/models/evaluations", payload)["outcome"] == "passed"
    reopened = workspace.get("/models")
    assert next(p for p in reopened["providers"] if p["provider"] == "ollama")[
        "health"
    ]["state"] == "closed"


def test_provider_discovery_is_explicit_and_unverified(model_workspace, monkeypatch):
    workspace = model_workspace
    calls = []

    def discover(provider, **kwargs):
        calls.append(provider)
        return ["synthetic-model-v1"]

    monkeypatch.setattr(providers, "discover_models", discover)
    result = workspace("/models/discover/ollama", {"confirm_discovery": True})
    assert result["models"] == ["synthetic-model-v1"] and result["verified"] is False
    assert calls == ["ollama"]
    model = next(
        item for item in workspace.get("/models")["models"]
        if item["provider"] == "ollama" and item["model"] == "synthetic-model-v1"
    )
    assert model["availability"] == "unverified"
    assert model["pricing"]["status"] == "unknown"
    assert model["capabilities"] == []


def test_routing_enforces_local_privacy_and_capabilities(model_workspace):
    workspace = model_workspace
    with Database(main.DATABASE).transaction() as conn:
        _install_model(
            conn, "model-a", "ollama", "private-local",
            capabilities=["text_generation"],
            metadata={"free_tier": True}, availability="available",
        )
        _install_model(
            conn, "model-a", "ollama", "vision-unknown",
            capabilities=["text_generation"],
            availability="available",
        )
    with Database(main.DATABASE).read() as conn:
        agent = dict(conn.execute("""
            SELECT name,provider FROM agents WHERE owner_id=? AND name='Writer'
        """, ("model-a",)).fetchone())
    local = select(
        Database(main.DATABASE), "model-a", agent,
        external_context_allowed=False,
    )
    assert local.execution_mode == "local_only"
    assert local.provider == "ollama" and local.model in {"private-local", "llama3.2:3b"}
    with pytest.raises(ModelRoutingError, match="no_eligible_model"):
        select(
            Database(main.DATABASE), "model-a", agent,
            external_context_allowed=False, required_capabilities=("vision",),
        )
    assert workspace.get("/models", owner="model-b")["preferences"]["execution_mode"] == "auto"


def test_live_evaluation_requires_confirmation_and_persists_only_measurements(
    model_workspace, monkeypatch,
):
    workspace = model_workspace
    with Database(main.DATABASE).transaction() as conn:
        _install_model(
            conn, "model-a", "ollama", "eval-local",
            capabilities=["text_generation"],
        )

    calls = []

    def synthetic_generate(prompt, **kwargs):
        calls.append((prompt, kwargs["provider"], kwargs["model"]))
        kwargs["observe"]({
            "provider": "ollama", "model": "eval-local", "outcome": "completed",
            "duration_ms": 4, "input_tokens": 8, "output_tokens": 3,
            "estimated": False,
        })
        return {
            "provider": "ollama", "model": "eval-local", "result": "NEX_AI_EVAL_PASS",
            "input_tokens": 8, "output_tokens": 3, "estimated": False, "tool_calls": [],
        }

    monkeypatch.setattr(providers, "generate", synthetic_generate)
    workspace("/models/evaluations", {
        "provider": "ollama", "model": "eval-local",
    }, status=422)
    assert calls == []
    result = workspace("/models/evaluations", {
        "provider": "ollama", "model": "eval-local",
        "case_id": "exact_text_v1", "confirm_live": True,
    })
    assert result["outcome"] == "passed" and result["measured"]
    assert len(calls) == 1
    evaluation = workspace.get("/models/evaluations")["evaluations"][0]
    assert evaluation["outcome"] == "passed" and evaluation["input_tokens"] == 8
    assert "NEX_AI_EVAL_PASS" not in str(evaluation)
    verified = next(
        model for model in workspace.get("/models")["models"]
        if model["provider"] == "ollama" and model["model"] == "eval-local"
    )
    assert verified["availability"] == "available"
    assert "text_generation" in verified["capabilities"]


def test_coding_evaluation_records_only_the_synthetic_capability(
    model_workspace, monkeypatch,
):
    workspace = model_workspace
    with Database(main.DATABASE).transaction() as conn:
        _install_model(
            conn, "model-a", "ollama", "coding-local",
            capabilities=["text_generation"],
        )

    def synthetic_generate(prompt, **kwargs):
        assert "Return only Python source" in prompt
        kwargs["observe"]({
            "provider": "ollama", "model": "coding-local", "outcome": "completed",
            "duration_ms": 2, "input_tokens": 22, "output_tokens": 9, "estimated": False,
        })
        return {
            "provider": "ollama", "model": "coding-local",
            "result": "def add(a, b):\n    return a + b\n",
            "input_tokens": 22, "output_tokens": 9, "estimated": False, "tool_calls": [],
        }

    monkeypatch.setattr(providers, "generate", synthetic_generate)
    result = workspace("/models/evaluations", {
        "provider": "ollama", "model": "coding-local",
        "case_id": "coding_v1", "confirm_live": True,
    })
    assert result["outcome"] == "passed"
    model = next(
        item for item in workspace.get("/models")["models"]
        if item["provider"] == "ollama" and item["model"] == "coding-local"
    )
    assert "coding" in model["capabilities"]
    evaluation = workspace.get("/models/evaluations")["evaluations"][0]
    assert evaluation["case_id"] == "coding_v1"
    assert "def add" not in str(evaluation)


def test_vision_evaluation_sends_only_a_synthetic_image_and_verifies_capability(
    model_workspace, monkeypatch,
):
    workspace = model_workspace
    with Database(main.DATABASE).transaction() as conn:
        _install_model(
            conn, "model-a", "ollama", "vision-local",
            capabilities=["text_generation"],
        )
    seen = []

    def synthetic_generate(prompt, **kwargs):
        images = kwargs["images"]
        assert len(images) == 1 and images[0]["media_type"] == "image/png"
        seen.append(images[0]["data_base64"])
        kwargs["observe"]({
            "provider": "ollama", "model": "vision-local", "outcome": "completed",
            "duration_ms": 3, "input_tokens": 8, "output_tokens": 1,
            "estimated": False,
        })
        return {
            "provider": "ollama", "model": "vision-local", "result": "red",
            "input_tokens": 8, "output_tokens": 1, "estimated": False, "tool_calls": [],
        }

    monkeypatch.setattr(providers, "generate", synthetic_generate)
    result = workspace("/models/evaluations", {
        "provider": "ollama", "model": "vision-local",
        "case_id": "vision_v1", "confirm_live": True,
    })
    assert result["outcome"] == "passed" and len(seen) == 1
    model = next(
        item for item in workspace.get("/models")["models"]
        if item["provider"] == "ollama" and item["model"] == "vision-local"
    )
    assert "vision" in model["capabilities"]
    assert seen[0] not in str(workspace.get("/models/evaluations"))
