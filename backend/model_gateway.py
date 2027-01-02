"""Tenant-aware model discovery and deterministic, privacy-first model routing."""

import hashlib
import json
import math
import os
import re
import time
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from dataclasses import dataclass, field

import providers
import spending
from ai_credentials import CredentialStorageError, decrypt


MODES = ("auto", "best_quality", "fast", "low_cost", "free_tier", "local_only", "manual")
CAPABILITIES = {
    "text_generation", "streaming", "structured_output", "tool_calling",
    "vision", "embeddings", "coding",
}
PROVIDER_LABELS = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "gemini": "Google Gemini",
    "groq": "GroqCloud",
    "nim": "NVIDIA NIM",
    "openrouter": "OpenRouter",
    "ollama": "Ollama",
    "deepseek": "DeepSeek",
    "mistral": "Mistral AI",
    "compatible": "OpenAI-compatible",
    "mercury": "Inception Mercury",
}
_CONFIG_VERSION = "nex-model-gateway-v1"
PROVIDER_RETRY_BUDGET = 1
DEFAULT_OUTPUT_TOKENS = 4096  # For models whose real limit is not recorded.
DEFAULT_THINKING_OUTPUT_TOKENS = 16384  # The same for models that think. All of them allow more.


class ModelRoutingError(Exception):
    """Stable route errors safe for authenticated API responses."""


def _cost_ceiling(input_tokens, input_rate, output_tokens, output_rate):
    numerator = (
        max(0, input_tokens) * input_rate + max(0, output_tokens) * output_rate
    )
    return (numerator + 999_999) // 1_000_000


@dataclass
class Selection:
    provider: str
    model: str
    candidates: list[str]
    model_by_provider: dict
    credentials: dict = field(repr=False)
    customer_providers: list[str] = field(default_factory=list)
    execution_mode: str = "auto"
    route_reason: dict = field(default_factory=dict)
    max_output_tokens: int = DEFAULT_OUTPUT_TOKENS
    input_price_micros_per_million: int | None = None
    output_price_micros_per_million: int | None = None
    prices_by_provider: dict = field(default_factory=dict)
    rates: dict = field(default_factory=dict)
    cache_enabled: bool = False


def _operator_metadata():
    raw = os.getenv("NEX_AI_MODEL_METADATA", "").strip()
    if not raw:
        return {}
    try:
        document = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(document, list) or len(document) > 5000:
        return {}
    output = {}
    for entry in document:
        if not isinstance(entry, dict):
            continue
        provider, model = entry.get("provider"), entry.get("model")
        if (provider not in providers.names() or not isinstance(model, str)
                or not re.fullmatch(r"[\w./:-]{1,160}", model, re.ASCII)):
            continue
        clean = {}
        limits = {
            "context_window": 10_000_000,
            "max_output_tokens": 1_000_000,
            "input_price_micros_per_million": 1_000_000_000_000,
            "output_price_micros_per_million": 1_000_000_000_000,
            "rate_limit_requests_per_minute": 1_000_000_000,
            "rate_limit_tokens_per_minute": 1_000_000_000,
        }
        for name, limit in limits.items():
            value = entry.get(name)
            if type(value) is int and 0 <= value <= limit:
                clean[name] = value
        capabilities = entry.get("capabilities", [])
        if isinstance(capabilities, list):
            clean["capabilities"] = sorted({
                value for value in capabilities
                if isinstance(value, str) and value in CAPABILITIES
            })
        for boolean in ("free_tier",):
            if type(entry.get(boolean)) is bool:
                clean[boolean] = entry[boolean]
        output[(provider, model)] = clean
    return output


def _metadata_for(provider, model, row=None, operator=None):
    metadata = {}
    if row:
        try:
            stored = json.loads(row["metadata_json"])
            if isinstance(stored, dict):
                metadata.update(stored)
        except (TypeError, ValueError, KeyError):
            pass
        for column, key in (
            ("context_window", "context_window"),
            ("max_output_tokens", "max_output_tokens"),
            ("input_price_micros_per_million", "input_price_micros_per_million"),
            ("output_price_micros_per_million", "output_price_micros_per_million"),
            ("rate_limit_requests_per_minute", "rate_limit_requests_per_minute"),
            ("rate_limit_tokens_per_minute", "rate_limit_tokens_per_minute"),
        ):
            if row[column] is not None:
                metadata[key] = row[column]
    configured = (operator if operator is not None else _operator_metadata()).get(
        (provider, model), {}
    )
    metadata.update(configured)
    active_provider = os.getenv("NEX_AI_PROVIDER", "").strip().lower()
    if not active_provider:
        configured_providers = providers.allowed()
        active_provider = configured_providers[0] if configured_providers else ""
    if (provider == active_provider
            and metadata.get("input_price_micros_per_million") is None
            and metadata.get("output_price_micros_per_million") is None):
        try:
            input_rate = Decimal(os.getenv("NEX_AI_INPUT_COST_PER_1K_USD", ""))
            output_rate = Decimal(os.getenv("NEX_AI_OUTPUT_COST_PER_1K_USD", ""))
            if (input_rate.is_finite() and output_rate.is_finite()
                    and 0 <= input_rate <= 1000 and 0 <= output_rate <= 1000):
                metadata["input_price_micros_per_million"] = int(
                    (input_rate * 1_000_000_000).to_integral_value(rounding=ROUND_CEILING)
                )
                metadata["output_price_micros_per_million"] = int(
                    (output_rate * 1_000_000_000).to_integral_value(rounding=ROUND_CEILING)
                )
        except (InvalidOperation, ValueError):
            pass
    capabilities = []
    if row:
        try:
            stored_caps = json.loads(row["capabilities_json"])
            if isinstance(stored_caps, list):
                capabilities.extend(stored_caps)
        except (TypeError, ValueError, KeyError):
            pass
    capabilities.extend(metadata.get("capabilities", []))
    metadata["capabilities"] = sorted({
        value for value in capabilities if isinstance(value, str) and value in CAPABILITIES
    })
    return metadata


def _provider_credential_exists(conn, owner, provider):
    return bool(conn.execute("""
        SELECT 1 FROM ai_provider_credentials WHERE owner_id=? AND provider=?
    """, (owner, provider)).fetchone())


def record_provider_health(conn, owner, provider, outcome):
    """Persist provider health without sharing a breaker across workspaces."""
    if (not isinstance(owner, str) or not owner or provider not in providers.names()):
        return
    if outcome == "completed":
        failures, open_until = 0, 0
    elif outcome in {
        "temporary", "timeout", "network",
        "authentication", "provider_error",
    }:
        row = conn.execute("""
            SELECT consecutive_failures FROM ai_provider_circuit_breakers
            WHERE owner_id=? AND provider=?
        """, (owner, provider)).fetchone()
        failures = min(1000, (int(row["consecutive_failures"]) if row else 0) + 1)
        open_until = int(time.time()) + 30 if failures >= 3 else 0
    else:
        return
    conn.execute("""
        INSERT INTO ai_provider_circuit_breakers(
            owner_id,provider,consecutive_failures,open_until,last_outcome,updated_at
        ) VALUES (?,?,?,?,?,unixepoch())
        ON CONFLICT(owner_id,provider) DO UPDATE SET
            consecutive_failures=excluded.consecutive_failures,
            open_until=excluded.open_until,last_outcome=excluded.last_outcome,
            updated_at=unixepoch()
    """, (owner, provider, failures, open_until, outcome))


def _model_performance(conn, owner, provider, model):
    row = conn.execute("""
        SELECT count(*) calls,
            sum(outcome='completed') successful,
            avg(duration_ms) avg_latency_ms,
            sum(input_tokens) input_tokens,
            sum(output_tokens) output_tokens,
            sum(estimated) estimated_calls,
            max(created_at) last_used
        FROM agent_calls WHERE owner_id=? AND provider=? AND model=?
    """, (owner, provider, model)).fetchone()
    calls = int(row["calls"] or 0)
    successes = int(row["successful"] or 0)
    return {
        "calls": calls,
        "successful": successes,
        "success_rate": successes / calls if calls else None,
        "avg_latency_ms": int(row["avg_latency_ms"]) if row["avg_latency_ms"] is not None else None,
        "input_tokens": int(row["input_tokens"] or 0),
        "output_tokens": int(row["output_tokens"] or 0),
        "estimated_calls": int(row["estimated_calls"] or 0),
        "last_used": row["last_used"],
    }


def _evaluation_performance(conn, owner, provider, model):
    row = conn.execute("""
        SELECT count(*) total,sum(outcome='passed') passed
        FROM ai_model_evaluations
        WHERE (owner_id=? OR owner_id IS NULL) AND provider=? AND model=?
          AND evaluation_kind='live' AND measured=1
    """, (owner, provider, model)).fetchone()
    total = int(row["total"] or 0)
    return (int(row["passed"] or 0) / total) if total else None


def _preferences(conn, owner):
    row = conn.execute("""
        SELECT execution_mode,manual_provider,manual_model,response_cache_enabled
        FROM ai_model_preferences WHERE owner_id=?
    """, (owner,)).fetchone()
    if not row:
        return {
            "execution_mode": "auto", "manual_provider": None,
            "manual_model": None, "response_cache_enabled": False,
        }
    return {
        "execution_mode": row["execution_mode"],
        "manual_provider": row["manual_provider"],
        "manual_model": row["manual_model"],
        "response_cache_enabled": bool(row["response_cache_enabled"]),
    }


def registry_for_connection(conn, owner):
    """Build a tenant view from configured/discovered facts and measured telemetry."""
    operator = _operator_metadata()
    stored_rows = conn.execute("""
        SELECT * FROM ai_models WHERE owner_id=? ORDER BY provider,model
    """, (owner,)).fetchall()
    stored = {(row["provider"], row["model"]): row for row in stored_rows}
    server_allowed = set(providers.allowed())
    rows = []
    directory = []
    for provider in providers.names():
        customer_credential = _provider_credential_exists(conn, owner, provider)
        customer_allowed = (
            customer_credential
            and os.getenv("NEX_AI_CUSTOMER_PROVIDERS_ENABLED", "").strip().lower() == "true"
        )
        configured = providers.is_configured(provider, customer_credential=customer_allowed)
        enabled = provider in server_allowed or customer_allowed
        if configured:
            provider_models = [
                model for (name, model), item in stored.items()
                if name == provider and item["availability"] != "unavailable"
            ]
            try:
                default_model = providers.model_for(provider)
            except providers.ProviderError:
                default_model = None
            if default_model and default_model not in provider_models:
                provider_models.append(default_model)
        else:
            provider_models = [
                model for (name, model), _item in stored.items() if name == provider
            ]
        model_rows = []
        for model in sorted(set(provider_models)):
            item = stored.get((provider, model))
            metadata = _metadata_for(provider, model, item, operator)
            availability = item["availability"] if item else (
                "unverified" if configured else "unavailable"
            )
            if not configured:
                availability = "unavailable"
            model_item = {
                "provider": provider,
                "model": model,
                "availability": availability,
                "configuration_status": "configured" if configured else "unconfigured",
                "enabled_by_policy": bool(enabled),
                "capabilities": metadata.get("capabilities", []),
                "context_window": metadata.get("context_window"),
                "max_output_tokens": metadata.get("max_output_tokens"),
                "pricing": {
                    "input_micros_per_million": metadata.get("input_price_micros_per_million"),
                    "output_micros_per_million": metadata.get("output_price_micros_per_million"),
                    "status": "configured" if (
                        metadata.get("input_price_micros_per_million") is not None
                        and metadata.get("output_price_micros_per_million") is not None
                    ) else "unknown",
                },
                "free_tier": metadata.get("free_tier"),
                "rate_limits": {
                    "requests_per_minute": metadata.get("rate_limit_requests_per_minute"),
                    "tokens_per_minute": metadata.get("rate_limit_tokens_per_minute"),
                },
                "performance": _model_performance(conn, owner, provider, model),
                "benchmark_success_rate": _evaluation_performance(
                    conn, owner, provider, model
                ),
                "source": item["source"] if item else (
                    "operator" if (provider, model) in operator else "configured"
                ),
                "verified_at": item["verified_at"] if item else None,
            }
            model_rows.append(model_item)
            rows.append(model_item)
        try:
            health = conn.execute("""
                SELECT consecutive_failures,open_until,last_outcome
                FROM ai_provider_circuit_breakers WHERE owner_id=? AND provider=?
            """, (owner, provider)).fetchone()
            health_summary = {
                "state": "open" if health and health["open_until"] > int(time.time()) else "closed",
                "consecutive_failures": int(health["consecutive_failures"]) if health else 0,
                "last_outcome": health["last_outcome"] if health else None,
            }
        except Exception:
            health_summary = {"state": "closed", "consecutive_failures": 0, "last_outcome": None}
        directory.append({
            "provider": provider,
            "name": PROVIDER_LABELS.get(provider, provider),
            "configuration_status": "configured" if configured else "unconfigured",
            "enabled_by_policy": bool(enabled),
            "customer_credential_configured": customer_credential,
            "health": health_summary,
            "models": model_rows,
        })
    agent_preferences = conn.execute("""
        SELECT a.name,coalesce(p.provider,a.provider) provider,p.model,
               p.provider is not null AS explicitly_pinned
        FROM agents a LEFT JOIN ai_agent_model_preferences p
          ON p.owner_id=a.owner_id AND p.agent_name=a.name
        WHERE a.owner_id=? ORDER BY a.name COLLATE NOCASE
    """, (owner,)).fetchall()
    return {
        "providers": directory,
        "models": rows,
        "preferences": _preferences(conn, owner),
        "agent_preferences": [dict(row) for row in agent_preferences],
    }


def registry(db, owner):
    with db.read() as conn:
        return registry_for_connection(conn, owner)


def _remaining_cost(conn, owner, task_id):
    if not task_id:
        return None
    row = conn.execute("""
        SELECT t.cost_budget_micros,t.cost_used_micros,t.reserved_cost_micros,t.workflow_id,
               w.cost_budget_micros workflow_budget,w.cost_used_micros workflow_used,
               coalesce((SELECT sum(other.reserved_cost_micros) FROM tasks other
                   WHERE other.owner_id=t.owner_id AND other.workflow_id=t.workflow_id),0)
                   workflow_reserved
        FROM tasks t LEFT JOIN workflows w ON w.owner_id=t.owner_id AND w.id=t.workflow_id
        WHERE t.owner_id=? AND t.id=?
    """, (owner, task_id)).fetchone()
    if not row:
        return None
    values = []
    if row["cost_budget_micros"] is not None:
        values.append(
            row["cost_budget_micros"] - row["cost_used_micros"] - row["reserved_cost_micros"]
        )
    if row["workflow_id"] and row["workflow_budget"] is not None:
        values.append(
            row["workflow_budget"] - row["workflow_used"] - row["workflow_reserved"]
        )
    return max(0, min(values)) if values else None


def _stored_agent_preference(conn, owner, agent_name):
    return conn.execute("""
        SELECT provider,model FROM ai_agent_model_preferences
        WHERE owner_id=? AND agent_name=?
    """, (owner, agent_name)).fetchone()


def _candidate_models(conn, owner, agent, customer_allowed, server_allowed, operator, paused=False):
    stored_rows = conn.execute("""
        SELECT * FROM ai_models WHERE owner_id=? ORDER BY provider,model
    """, (owner,)).fetchall()
    stored = {(row["provider"], row["model"]): row for row in stored_rows}
    credentials = {}
    models = []
    permitted = []
    for provider in providers.names():
        customer_credential = _provider_credential_exists(conn, owner, provider)
        customer_use = customer_allowed and customer_credential
        if provider not in server_allowed and not customer_use:
            continue
        if not providers.is_configured(provider, customer_credential=customer_use):
            continue
        circuit = conn.execute("""
            SELECT 1 FROM ai_provider_circuit_breakers
            WHERE owner_id=? AND provider=? AND open_until>unixepoch()
        """, (owner, provider)).fetchone()
        if circuit and not paused:
            continue
        if provider not in permitted:
            permitted.append(provider)
        provider_models = [
            model for (name, model), row in stored.items()
            if name == provider and row["availability"] != "unavailable"
        ]
        try:
            default_model = providers.model_for(provider)
        except providers.ProviderError:
            default_model = None
        if default_model and default_model not in provider_models:
            provider_models.append(default_model)
        if customer_use:
            credential_row = conn.execute("""
                SELECT key_version,ciphertext FROM ai_provider_credentials
                WHERE owner_id=? AND provider=?
            """, (owner, provider)).fetchone()
            if credential_row:
                try:
                    credentials[provider] = decrypt(
                        owner, provider, credential_row["key_version"], credential_row["ciphertext"]
                    )
                except CredentialStorageError:
                    continue
        for model in provider_models:
            item = stored.get((provider, model))
            metadata = _metadata_for(provider, model, item, operator)
            models.append({
                "provider": provider, "model": model, "metadata": metadata,
                "availability": item["availability"] if item else "unverified",
                "local": providers.is_local(provider),
                "customer_credential": bool(customer_use),
                "performance": _model_performance(conn, owner, provider, model),
                "benchmark_success_rate": _evaluation_performance(
                    conn, owner, provider, model
                ),
            })
    return models, permitted, credentials


def _rate(item):
    """What a model costs. A model on this server costs nothing unless a price is configured."""
    metadata = item["metadata"]
    source = metadata.get("input_price_micros_per_million")
    target = metadata.get("output_price_micros_per_million")
    if source is None and target is None and item["local"]:
        source = target = 0
    return spending.Rate(source, target, server=not item["customer_credential"])


def server_rates(names=None):
    """Prices of the default models that answer calls with the operator's keys."""
    operator = _operator_metadata()
    rates = {}
    for name in names if names is not None else providers.allowed():
        try:
            model = providers.model_for(name)
        except providers.ProviderError:
            continue
        rates[name] = _rate({
            "metadata": _metadata_for(name, model, None, operator),
            "local": providers.is_local(name), "customer_credential": False,
        })
    return rates


def configured_rate(provider, model, *, output=True):
    """The price from NEX_AI_MODEL_METADATA, for screen analysis and embeddings."""
    prices = _operator_metadata().get((provider, model), {})
    return spending.Rate(
        prices.get("input_price_micros_per_million"),
        prices.get("output_price_micros_per_million") if output else 0,
    )


def unpriced(conn, owner):
    """What cannot run while a monthly limit applies, because nobody configured its price."""
    names = [
        f"{PROVIDER_LABELS.get(item['provider'], item['provider'])}: {item['model']}"
        for item in registry_for_connection(conn, owner)["models"]
        if item["configuration_status"] == "configured" and item["enabled_by_policy"]
        and item["availability"] != "unavailable" and item["pricing"]["status"] == "unknown"
        and not providers.is_local(item["provider"])
    ]
    vision = os.getenv("NEX_VISION_PROVIDER", "mock").strip().lower()
    if vision in ("openai", "anthropic"):
        from vision_engine import vision_model

        if not configured_rate(vision, vision_model(vision)).known:
            names.append("Screen analysis of the Computer Agent")
    import embedding_provider

    try:
        embeddings = embedding_provider.configured_provider()
    except embedding_provider.EmbeddingError:
        embeddings = None
    if (embeddings and embeddings.name != "ollama"
            and not configured_rate(embeddings.name, embeddings.model, output=False).known):
        names.append("Search by meaning in Knowledge")
    return names


def thinking_room(db, owner, selection=None):
    """Output tokens to allow on top of the answer, when a model that may be used thinks first."""
    if selection is not None:
        models = selection.model_by_provider.values()
    else:
        with db.read() as conn:
            models = [
                item["model"] for item in registry_for_connection(conn, owner)["models"]
                if item["configuration_status"] == "configured" and item["enabled_by_policy"]
                and item["availability"] != "unavailable"
            ]
    return providers.THINKING_TOKENS if any(map(providers.thinks, models)) else 0


def _server_thinking_room():
    for name in providers.allowed():
        try:
            if providers.thinks(providers.model_for(name)):
                return providers.THINKING_TOKENS
        except providers.ProviderError:
            continue
    return 0


def ask(db, owner, kind, prompt, **options):
    """One request with the operator's default models, outside of any task."""
    observe = options.pop("observe", None)
    with spending.metered(
            db, owner, kind, server_rates(), max(1, (len(prompt) + 3) // 4),
            options.pop("token_limit", 2048) + _server_thinking_room()) as meter:
        def record(info):
            meter.observe(info)
            if observe:
                observe(info)

        return providers.generate(
            prompt, observe=record, token_limit=meter.output_tokens, **options)


def select(db, owner, agent, *, external_context_allowed, task_id=None,
           required_capabilities=(), input_tokens=0, cache_safe=False, _paused=False):
    if (not isinstance(owner, str) or not owner or not isinstance(agent, dict)
            or not isinstance(agent.get("name"), str)):
        raise ModelRoutingError("configuration")
    if (not isinstance(required_capabilities, (list, tuple, set, frozenset))
            or type(input_tokens) is not int or input_tokens < 0):
        raise ModelRoutingError("configuration")
    required = set(required_capabilities)
    if not required.issubset(CAPABILITIES):
        raise ModelRoutingError("unsupported_capability")
    with db.read() as conn:
        preferences = _preferences(conn, owner)
        stored_agent = _stored_agent_preference(conn, owner, agent["name"])
        agent_provider = stored_agent["provider"] if stored_agent else agent.get("provider")
        agent_model = stored_agent["model"] if stored_agent else None
        customer_allowed = (
            os.getenv("NEX_AI_CUSTOMER_PROVIDERS_ENABLED", "").strip().lower() == "true"
        )
        operator = _operator_metadata()
        models, permitted, credentials = _candidate_models(
            conn, owner, agent, customer_allowed, set(providers.allowed()), operator, _paused
        )
        remaining_cost = _remaining_cost(conn, owner, task_id)
        profile = conn.execute("""
            SELECT specialty FROM agents WHERE owner_id=? AND name=? COLLATE NOCASE
        """, (owner, agent["name"])).fetchone()
        mode = preferences["execution_mode"]
        if profile is None:
            raise ModelRoutingError("agent_unavailable")
        if not external_context_allowed:
            mode = "local_only"
        pinned_provider = agent_provider
        pinned_model = agent_model
        if preferences["execution_mode"] == "manual" and not (
            stored_agent and stored_agent["provider"]
        ):
            pinned_provider = preferences["manual_provider"]
            pinned_model = preferences["manual_model"]
        # An agent-level selection is an explicit preference and is never
        # silently replaced by a different provider or model.
        agent_is_pinned = bool(stored_agent and stored_agent["provider"])
        if agent_is_pinned:
            pinned_provider = stored_agent["provider"]
            pinned_model = stored_agent["model"]
        cost_limit = remaining_cost
        spending_limits = spending.limits(conn, owner)
        spending_used = spending.spent(conn, spending_limits.payer)

    eligible = []
    refusals = set()
    for item in models:
        metadata = item["metadata"]
        if mode == "local_only" and not item["local"]:
            continue
        if mode == "free_tier" and metadata.get("free_tier") is not True:
            continue
        if (required - {"text_generation"}) - set(metadata.get("capabilities", [])):
            continue
        if mode == "low_cost" and (
            metadata.get("input_price_micros_per_million") is None
            or metadata.get("output_price_micros_per_million") is None
        ):
            continue
        if pinned_provider and item["provider"] != pinned_provider:
            continue
        if pinned_model and item["model"] != pinned_model:
            continue
        if cost_limit is not None:
            input_rate = metadata.get("input_price_micros_per_million")
            output_rate = metadata.get("output_price_micros_per_million")
            if input_rate is None or output_rate is None:
                continue
            output_reserve = min(
                2048, metadata.get("max_output_tokens")
                if type(metadata.get("max_output_tokens")) is int else 2048,
            )
            expected_cost = _cost_ceiling(
                input_tokens, input_rate, output_reserve, output_rate,
            )
            if expected_cost > cost_limit:
                continue
        reason = spending.refusal(
            spending_limits, spending_used, _rate(item), input_tokens,
            metadata.get("max_output_tokens"),
        )
        if reason:
            refusals.add(reason)
            continue
        eligible.append(item)
    if not eligible:
        for reason in ("spending_held", "spending_limit", "unpriced_model"):
            if reason in refusals:
                raise ModelRoutingError(reason)
        if not _paused:
            # After several failures a provider gets no requests for a moment. That passes by
            # itself, so it must not look like a missing model.
            select(db, owner, agent, external_context_allowed=external_context_allowed,
                   task_id=task_id, required_capabilities=required_capabilities,
                   input_tokens=input_tokens, cache_safe=cache_safe, _paused=True)
            raise ModelRoutingError("provider_paused")
        raise ModelRoutingError("no_eligible_model")

    def cost(item):
        metadata = item["metadata"]
        source = metadata.get("input_price_micros_per_million")
        target = metadata.get("output_price_micros_per_million")
        return source + target if source is not None and target is not None else math.inf

    def success(item):
        return item["benchmark_success_rate"] if item["benchmark_success_rate"] is not None \
            else (item["performance"]["success_rate"]
                  if item["performance"]["success_rate"] is not None else -1)

    if pinned_provider:
        eligible.sort(key=lambda item: (item["provider"], item["model"]))
    elif mode == "best_quality":
        eligible.sort(key=lambda item: (
            -success(item),
            -(item["performance"]["success_rate"] or -1),
            item["performance"]["avg_latency_ms"] or math.inf,
        ))
    elif mode == "fast":
        eligible.sort(key=lambda item: (
            item["performance"]["avg_latency_ms"] or math.inf,
            -success(item), cost(item),
        ))
    elif mode == "low_cost":
        eligible.sort(key=lambda item: (
            cost(item), -success(item), item["performance"]["avg_latency_ms"] or math.inf,
        ))
    elif mode == "free_tier":
        eligible.sort(key=lambda item: (
            item["local"] is False,
            -success(item), item["performance"]["avg_latency_ms"] or math.inf,
        ))
    else:
        # Auto prefers local and explicitly configured free models, then uses
        # actual cost and measured success/latency. Unknown prices remain unknown.
        eligible.sort(key=lambda item: (
            item["local"] is False,
            item["metadata"].get("free_tier") is not True,
            cost(item), -success(item),
            item["performance"]["avg_latency_ms"] or math.inf,
        ))

    if mode == "manual" and (
        not preferences["manual_provider"] or not preferences["manual_model"]
    ):
        raise ModelRoutingError("manual_model_required")
    chosen = eligible[0]
    fallback_candidates = [chosen]
    if (mode in {"auto", "fast", "low_cost", "best_quality", "free_tier"}
            and not pinned_provider):
        fallback_candidates.extend(
            item for item in eligible[1:] if item["provider"] not in
            {candidate["provider"] for candidate in fallback_candidates}
        )
    model_map = {}
    credential_map = {}
    prices_by_provider = {}
    rates = {}
    customer_providers = []
    for item in fallback_candidates:
        model_map.setdefault(item["provider"], item["model"])
        prices_by_provider.setdefault(item["provider"], {
            "input": item["metadata"].get("input_price_micros_per_million"),
            "output": item["metadata"].get("output_price_micros_per_million"),
        })
        rates.setdefault(item["provider"], _rate(item))
        if item["provider"] in credentials:
            credential_map[item["provider"]] = credentials[item["provider"]]
        if item["customer_credential"]:
            customer_providers.append(item["provider"])
    if mode == "free_tier":
        # The provider adapter sees only models explicitly marked free.
        fallback_candidates = [
            item for item in fallback_candidates if item["metadata"].get("free_tier") is True
        ]
    return Selection(
        provider=chosen["provider"],
        model=chosen["model"],
        candidates=[item["provider"] for item in fallback_candidates],
        model_by_provider=model_map,
        credentials=credential_map,
        customer_providers=sorted(set(customer_providers)),
        execution_mode=mode,
        route_reason={
            "mode": mode,
            "privacy_restricted": not external_context_allowed,
            "required_capabilities": sorted(required),
            "selection": "pinned" if pinned_provider else "measured_policy_rank",
            "candidate_count": len(eligible),
            "cost_budget_applied": cost_limit is not None,
        },
        max_output_tokens=min(
            32768, chosen["metadata"].get("max_output_tokens")
            if type(chosen["metadata"].get("max_output_tokens")) is int
            else DEFAULT_THINKING_OUTPUT_TOKENS if providers.thinks(chosen["model"])
            else DEFAULT_OUTPUT_TOKENS,
        ),
        input_price_micros_per_million=chosen["metadata"].get(
            "input_price_micros_per_million"
        ),
        output_price_micros_per_million=chosen["metadata"].get(
            "output_price_micros_per_million"
        ),
        prices_by_provider=prices_by_provider,
        rates=rates,
        cache_enabled=preferences["response_cache_enabled"] and cache_safe,
    )


def estimated_cost(selection, input_tokens, output_tokens):
    input_rate = selection.input_price_micros_per_million
    output_rate = selection.output_price_micros_per_million
    if input_rate is None or output_rate is None:
        return None
    return _cost_ceiling(input_tokens, input_rate, output_tokens, output_rate)


def make_cache_key(owner, provider, model, config_version, request):
    canonical = json.dumps(
        [owner, provider, model, config_version, request],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).digest()


def cache_get(conn, owner, key):
    row = conn.execute("""
        SELECT provider,model,response,input_tokens,output_tokens,expires_at
        FROM ai_response_cache WHERE owner_id=? AND cache_key=? AND expires_at>unixepoch()
    """, (owner, key)).fetchone()
    return dict(row) if row else None


def cache_put(conn, owner, key, provider, model, response, input_tokens, output_tokens,
              config_version, ttl_seconds=300):
    if (type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400
            or not isinstance(response, str) or not 0 < len(response) <= providers.MAX_TEXT
            or "\0" in response or not isinstance(config_version, str)
            or not 1 <= len(config_version) <= 128):
        raise ModelRoutingError("cache_ineligible")
    conn.execute("""
        DELETE FROM ai_response_cache WHERE owner_id=? AND expires_at<=unixepoch()
    """, (owner,))
    conn.execute("""
        INSERT INTO ai_response_cache(owner_id,cache_key,provider,model,
            configuration_version,response,input_tokens,output_tokens,expires_at)
        VALUES (?,?,?,?,?,?,?,?,unixepoch()+?)
        ON CONFLICT(owner_id,cache_key) DO UPDATE SET
            provider=excluded.provider,model=excluded.model,
            configuration_version=excluded.configuration_version,response=excluded.response,
            input_tokens=excluded.input_tokens,output_tokens=excluded.output_tokens,
            expires_at=excluded.expires_at
    """, (owner, key, provider, model, config_version, response, input_tokens,
          output_tokens, ttl_seconds))
    conn.execute("""
        DELETE FROM ai_response_cache WHERE owner_id=? AND cache_key NOT IN (
            SELECT cache_key FROM ai_response_cache WHERE owner_id=?
            ORDER BY created_at DESC LIMIT 500
        )
    """, (owner, owner))


def _cache_allowed(selection, *, cache_safe, sensitive, images, tools, response_format):
    return bool(
        selection.cache_enabled and cache_safe and not sensitive and not images
        and not tools and response_format is None
    )


def generate(db, owner, agent, prompt, *, external_context_allowed, task_id=None,
             token_limit=2048, timeout=90, stream=None, on_delta=None, observe=None, stopped=lambda: False,
             authorize=None, messages=None, response_format=None, tools=None, images=None,
             required_capabilities=(), cache_safe=False, sensitive=True, selection=None, held=False):
    """held: the caller already holds the cost of this call and settles it."""
    input_text = prompt if isinstance(prompt, str) else json.dumps(messages or {}, ensure_ascii=False)
    capabilities = set(required_capabilities)
    if response_format == "json":
        capabilities.add("structured_output")
    if tools:
        capabilities.add("tool_calling")
    if images:
        capabilities.add("vision")
    if stream is True or (
        stream is None and os.getenv("NEX_AI_STREAM", "").strip().lower() == "true"
    ):
        capabilities.add("streaming")
    input_estimate = max(1, (len(input_text) + 3) // 4)
    if selection is None:
        try:
            selection = select(
                db, owner, agent, external_context_allowed=external_context_allowed,
                task_id=task_id, required_capabilities=capabilities,
                input_tokens=input_estimate, cache_safe=cache_safe,
            )
        except ModelRoutingError as exc:
            if str(exc) == "spending_limit":
                with db.transaction() as conn:
                    spending.refused(conn, owner)
            raise
    elif (not isinstance(selection, Selection)
          or (not external_context_allowed and selection.execution_mode != "local_only")):
        raise ModelRoutingError("configuration")
    if not held:
        token_limit += thinking_room(db, owner, selection)
    token_limit = min(token_limit, selection.max_output_tokens)
    request_for_cache = {
        "prompt": prompt,
        "messages": messages,
        "response_format": response_format,
        "token_limit": token_limit,
        "model_config_version": os.getenv("NEX_AI_MODEL_CONFIG_VERSION", _CONFIG_VERSION),
    }
    can_cache = _cache_allowed(
        selection, cache_safe=cache_safe, sensitive=sensitive,
        images=images, tools=tools, response_format=response_format,
    )
    cache_key = make_cache_key(
        owner, selection.provider, selection.model,
        request_for_cache["model_config_version"], request_for_cache,
    ) if can_cache else None
    if cache_key:
        with db.read() as conn:
            entry = cache_get(conn, owner, cache_key)
        if entry:
            result = {
                "provider": entry["provider"], "model": entry["model"],
                "result": entry["response"], "input_tokens": entry["input_tokens"] or 0,
                "output_tokens": entry["output_tokens"] or 0, "estimated": False,
                "tool_calls": [], "cache_hit": True,
                "execution_mode": selection.execution_mode,
                "route_reason": selection.route_reason,
            }
            if observe:
                observe({
                    "provider": entry["provider"], "model": entry["model"],
                    "outcome": "completed", "duration_ms": 0,
                    "input_tokens": result["input_tokens"], "output_tokens": result["output_tokens"],
                    "estimated": False, "cache_hit": True,
                    "execution_mode": selection.execution_mode,
                    "route_reason": selection.route_reason,
                    "cost_micros": 0, "cost_status": "configured_estimate",
                })
            if on_delta:
                on_delta(result["result"])
            return result

    reports = []

    def record(info):
        enriched = spending.priced(dict(info), selection.rates, input_estimate, token_limit)
        enriched["execution_mode"] = selection.execution_mode
        enriched["route_reason"] = selection.route_reason
        if info.get("outcome") == "completed":
            rates = selection.prices_by_provider.get(info.get("provider"), {})
            if rates.get("input") is None or rates.get("output") is None:
                cost = None
            else:
                cost = _cost_ceiling(
                    info.get("input_tokens", 0), rates["input"],
                    info.get("output_tokens", 0), rates["output"],
                )
            enriched["cost_micros"] = cost
            enriched["cost_status"] = "configured_estimate" if cost is not None else "unknown"
        reports.append(enriched)
        if observe:
            observe(enriched)

    def request(output_tokens):
        return providers.generate(
            prompt,
            provider=selection.provider,
            candidates=selection.candidates,
            model_by_provider=selection.model_by_provider,
            credentials=selection.credentials,
            customer_providers=selection.customer_providers,
            token_limit=output_tokens, timeout=timeout, stream=stream, on_delta=on_delta,
            observe=record, stopped=stopped, authorize=authorize,
            messages=messages, response_format=response_format,
            tools=tools, images=images, retry_budget=PROVIDER_RETRY_BUDGET,
            health_scope=hashlib.sha256(owner.encode("utf-8")).hexdigest(),
        )

    try:
        if held:
            result = request(token_limit)
        else:
            with spending.metered(
                    db, owner, str(agent.get("name") or "AI call"), selection.rates,
                    input_estimate, token_limit) as meter:
                reports = meter.reports
                result = request(meter.output_tokens)
    except spending.SpendingLimit as exc:
        raise ModelRoutingError(exc.code) from None
    except providers.ProviderError as exc:
        raise ModelRoutingError(str(exc)) from None
    if cache_key and not result.get("tool_calls"):
        try:
            ttl = int(os.getenv("NEX_AI_RESPONSE_CACHE_TTL_SECONDS", "300"))
            with db.transaction() as conn:
                cache_put(
                    conn, owner, cache_key, result["provider"], result["model"],
                    result["result"], result["input_tokens"], result["output_tokens"],
                    request_for_cache["model_config_version"], min(86400, max(1, ttl)),
                )
        except (ValueError, OSError):
            pass
    return {**result, "cache_hit": False, "execution_mode": selection.execution_mode,
            "route_reason": selection.route_reason}
