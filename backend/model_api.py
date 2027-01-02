"""Customer-authenticated model registry, policy, credential and evaluation API."""

import json
import ast
import base64
import hashlib
import os
import re
import struct
import time
import zlib
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field, field_validator, model_validator

import providers
import spending
from accounts import Input
from ai_credentials import CredentialStorageError, decrypt, encrypt
from database.repositories import audit
from model_gateway import (
    PROVIDER_LABELS, record_provider_health, registry_for_connection, unpriced,
)


PROVIDER = Literal[
    "openai", "anthropic", "gemini", "groq", "nim", "openrouter",
    "ollama", "deepseek", "mistral", "compatible", "mercury",
]
MODES = Literal[
    "auto", "best_quality", "fast", "low_cost", "free_tier", "local_only", "manual",
]
_MODEL_ID = re.compile(r"[\w./:-]{1,160}\Z", re.ASCII)
_CREDENTIAL_PROVIDERS = {
    "openai", "anthropic", "gemini", "groq", "nim", "openrouter",
    "deepseek", "mistral", "compatible",
}


class SpendingChange(Input):
    """Micro-dollars for a calendar month, or null for no limit."""
    limit_micros: int | None = Field(ge=0, le=spending.MAX_LIMIT)


class Preferences(Input):
    execution_mode: MODES = "auto"
    manual_provider: PROVIDER | None = None
    manual_model: str | None = Field(default=None, min_length=1, max_length=160)
    response_cache_enabled: bool = False

    @field_validator("manual_model")
    @classmethod
    def validate_model_id(cls, value):
        if value is not None and not _MODEL_ID.fullmatch(value):
            raise ValueError("Invalid model identifier")
        return value

    @model_validator(mode="after")
    def validate_mode(self):
        if self.execution_mode == "manual":
            if self.manual_provider is None or self.manual_model is None:
                raise ValueError("Manual mode requires a provider and model")
        elif self.manual_provider is not None or self.manual_model is not None:
            raise ValueError("Manual provider and model are only valid in manual mode")
        return self


class AgentModel(Input):
    provider: PROVIDER | None = None
    model: str | None = Field(default=None, min_length=1, max_length=160)

    @field_validator("model")
    @classmethod
    def validate_model_id(cls, value):
        if value is not None and not _MODEL_ID.fullmatch(value):
            raise ValueError("Invalid model identifier")
        return value

    @model_validator(mode="after")
    def paired_model(self):
        if (self.provider is None) != (self.model is None):
            raise ValueError("Provider and model must be set or cleared together")
        return self


class Credential(Input):
    provider: Literal[
        "openai", "anthropic", "gemini", "groq", "nim", "openrouter",
        "deepseek", "mistral", "compatible",
    ]
    api_key: str = Field(min_length=16, max_length=8192, repr=False)


class Discovery(Input):
    confirm_discovery: Literal[True]


class Evaluation(Input):
    provider: PROVIDER
    model: str = Field(min_length=1, max_length=160)
    case_id: Literal[
        "exact_text_v1", "structured_output_v1", "tool_calling_v1",
        "streaming_v1", "coding_v1", "vision_v1",
    ] = "exact_text_v1"
    confirm_live: Literal[True]

    @field_validator("model")
    @classmethod
    def validate_model_id(cls, value):
        if not _MODEL_ID.fullmatch(value):
            raise ValueError("Invalid model identifier")
        return value


def _png_chunk(kind, payload):
    return (
        struct.pack(">I", len(payload)) + kind + payload
        + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
    )


def _synthetic_red_image():
    width = height = 16
    scanlines = b"".join(
        b"\x00" + b"\xff\x00\x00\xff" * width for _ in range(height)
    )
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(scanlines))
        + _png_chunk(b"IEND", b"")
    )
    return [{
        "media_type": "image/png",
        "data_base64": base64.b64encode(png).decode("ascii"),
    }]


def router(database, current_customer, repository):
    api = APIRouter()
    current = Depends(current_customer)

    def model_exists(conn, owner, provider, model):
        registry = registry_for_connection(conn, owner)
        return next((
            item for item in registry["models"]
            if item["provider"] == provider and item["model"] == model
            and item["configuration_status"] == "configured"
            and item["enabled_by_policy"]
            and item["availability"] != "unavailable"
        ), None)

    def require_provider_policy(conn, owner, provider):
        row = conn.execute("""
            SELECT 1 FROM ai_provider_credentials WHERE owner_id=? AND provider=?
        """, (owner, provider)).fetchone()
        own_credential = bool(row)
        customer_enabled = (
            own_credential
            and os.getenv("NEX_AI_CUSTOMER_PROVIDERS_ENABLED", "").strip().lower() == "true"
        )
        operator_enabled = provider in providers.allowed()
        if not (operator_enabled or customer_enabled):
            raise HTTPException(403, "Provider is not enabled by workspace policy")
        secret = None
        if customer_enabled:
            saved = conn.execute("""
                SELECT key_version,ciphertext FROM ai_provider_credentials
                WHERE owner_id=? AND provider=?
            """, (owner, provider)).fetchone()
            try:
                secret = decrypt(
                    owner, provider, saved["key_version"], saved["ciphertext"]
                )
            except CredentialStorageError:
                raise HTTPException(503, "Provider credential is unavailable") from None
        return secret, customer_enabled, own_credential

    @api.get("/models")
    def models(customer=current):
        with repository(lambda conn, _owner: conn, customer) as conn:
            return registry_for_connection(conn, customer["id"])

    @api.put("/models/preferences")
    def update_preferences(body: Preferences, customer=current):
        owner = customer["id"]
        with repository(lambda conn, _owner: conn, customer, write=True) as conn:
            if body.execution_mode == "manual" and not model_exists(
                conn, owner, body.manual_provider, body.manual_model
            ):
                raise HTTPException(422, "The selected model is not configured and enabled")
            conn.execute("""
                INSERT INTO ai_model_preferences(
                    owner_id,execution_mode,manual_provider,manual_model,
                    response_cache_enabled,updated_at
                ) VALUES (?,?,?,?,?,unixepoch())
                ON CONFLICT(owner_id) DO UPDATE SET
                    execution_mode=excluded.execution_mode,
                    manual_provider=excluded.manual_provider,
                    manual_model=excluded.manual_model,
                    response_cache_enabled=excluded.response_cache_enabled,
                    updated_at=unixepoch()
            """, (
                owner, body.execution_mode, body.manual_provider, body.manual_model,
                int(body.response_cache_enabled),
            ))
            return {
                "execution_mode": body.execution_mode,
                "manual_provider": body.manual_provider,
                "manual_model": body.manual_model,
                "response_cache_enabled": body.response_cache_enabled,
            }

    @api.put("/models/agents/{agent_name}")
    def update_agent_model(agent_name: str, body: AgentModel, customer=current):
        if not agent_name or len(agent_name) > 100:
            raise HTTPException(422, "Invalid agent name")
        owner = customer["id"]
        with repository(lambda conn, _owner: conn, customer, write=True) as conn:
            agent = conn.execute("""
                SELECT name FROM agents WHERE owner_id=? AND name=? COLLATE NOCASE
            """, (owner, agent_name)).fetchone()
            if not agent:
                raise HTTPException(404, "Agent not found")
            if body.provider is None:
                conn.execute("""
                    INSERT INTO ai_agent_model_preferences(
                        owner_id,agent_name,provider,model,updated_at
                    ) VALUES (?,?,NULL,NULL,unixepoch())
                    ON CONFLICT(owner_id,agent_name) DO UPDATE SET
                        provider=NULL,model=NULL,updated_at=unixepoch()
                """, (owner, agent["name"]))
                return {"agent": agent["name"], "provider": None, "model": None}
            if not model_exists(conn, owner, body.provider, body.model):
                raise HTTPException(422, "The selected model is not configured and enabled")
            conn.execute("""
                INSERT INTO ai_agent_model_preferences(owner_id,agent_name,provider,model,updated_at)
                VALUES (?,?,?,?,unixepoch())
                ON CONFLICT(owner_id,agent_name) DO UPDATE SET
                    provider=excluded.provider,model=excluded.model,updated_at=unixepoch()
            """, (owner, agent["name"], body.provider, body.model))
            return {"agent": agent["name"], "provider": body.provider, "model": body.model}

    @api.put("/models/credentials")
    def save_credential(body: Credential, customer=current):
        owner = customer["id"]
        if body.provider not in _CREDENTIAL_PROVIDERS:
            raise HTTPException(422, "Provider credentials are not supported")
        try:
            version, ciphertext = encrypt(owner, body.provider, body.api_key)
        except CredentialStorageError as exc:
            status = 422 if str(exc) == "invalid_credential" else 503
            raise HTTPException(status, str(exc)) from None
        with repository(lambda conn, _owner: conn, customer, write=True) as conn:
            conn.execute("""
                INSERT INTO ai_provider_credentials(
                    owner_id,provider,key_version,ciphertext,updated_at
                ) VALUES (?,?,?,?,unixepoch())
                ON CONFLICT(owner_id,provider) DO UPDATE SET
                    key_version=excluded.key_version,ciphertext=excluded.ciphertext,
                    updated_at=unixepoch()
            """, (owner, body.provider, version, ciphertext))
        return {"provider": body.provider, "credential_configured": True}

    @api.delete("/models/credentials/{provider}")
    def delete_credential(provider: PROVIDER, customer=current):
        if provider not in _CREDENTIAL_PROVIDERS:
            raise HTTPException(404, "Credential not found")
        with repository(lambda conn, _owner: conn, customer, write=True) as conn:
            conn.execute("""
                DELETE FROM ai_provider_credentials WHERE owner_id=? AND provider=?
            """, (customer["id"], provider))
        return {"provider": provider, "credential_configured": False}

    @api.post("/models/discover/{provider}")
    def discover(provider: PROVIDER, body: Discovery, customer=current):
        owner = customer["id"]
        with repository(lambda conn, _owner: conn, customer) as conn:
            credential, customer_enabled, _has_credential = require_provider_policy(
                conn, owner, provider
            )
        try:
            discovered = providers.discover_models(
                provider, credential=credential, timeout=8,
            )
        except providers.ProviderError as exc:
            code = str(exc)
            status = 503 if code in {"network", "temporary", "rate_limited", "quota_exhausted"} else (
                401 if code == "authentication" else 422
            )
            raise HTTPException(status, {"error": code}) from None
        with repository(lambda conn, _owner: conn, customer, write=True) as conn:
            # Discovery establishes identifiers, not capability, pricing,
            # rate limits or model availability.
            for model in discovered:
                conn.execute("""
                    INSERT INTO ai_models(owner_id,provider,model,availability,
                        capabilities_json,metadata_json,source,updated_at)
                    VALUES (?,?,?,'unverified','[]','{}','discovered',unixepoch())
                    ON CONFLICT(owner_id,provider,model) DO UPDATE SET
                        updated_at=unixepoch()
                """, (owner, provider, model))
        return {
            "provider": provider,
            "provider_name": PROVIDER_LABELS.get(provider, provider),
            "models": discovered,
            "count": len(discovered),
            "verified": False,
            "customer_credentials_enabled": customer_enabled,
        }

    @api.post("/models/evaluations")
    def evaluate(body: Evaluation, customer=current):
        owner = customer["id"]
        with repository(lambda conn, _owner: conn, customer) as conn:
            credential, customer_enabled, own_credential = require_provider_policy(
                conn, owner, body.provider
            )
            item = model_exists(conn, owner, body.provider, body.model)
            if not item:
                raise HTTPException(422, "The selected model is not configured and enabled")
        if own_credential and not customer_enabled and body.provider not in providers.allowed():
            raise HTTPException(403, "Customer provider credentials are disabled by workspace policy")

        cases = {
            "exact_text_v1": {
                "prompt": "Reply with exactly NEX_AI_EVAL_PASS.",
                "check": lambda response, calls: (
                    response["result"].strip() == "NEX_AI_EVAL_PASS"
                ),
            },
            "structured_output_v1": {
                "prompt": "Return a JSON object with exactly the key ready set to true.",
                "response_format": "json",
                "check": lambda response, calls: (
                    json.loads(response["result"]) == {"ready": True}
                ),
                "capability": "structured_output",
            },
            "tool_calling_v1": {
                "prompt": "Call the function record_status with status set to ready.",
                "tools": [{
                    "name": "record_status", "description": "Record a synthetic status.",
                    "parameters": {
                        "type": "object",
                        "properties": {"status": {"type": "string", "enum": ["ready"]}},
                        "required": ["status"], "additionalProperties": False,
                    },
                }],
                "check": lambda response, calls: (
                    len(response["tool_calls"]) == 1
                    and response["tool_calls"][0]["name"] == "record_status"
                    and response["tool_calls"][0]["arguments"] == {"status": "ready"}
                ),
                "capability": "tool_calling",
            },
            "streaming_v1": {
                "prompt": "Reply with exactly NEX_AI_STREAM_PASS.",
                "stream": True,
                "check": lambda response, calls: (
                    response["result"].strip() == "NEX_AI_STREAM_PASS"
                ),
                "capability": "streaming",
            },
            "coding_v1": {
                "prompt": (
                    "Return only Python source defining function add(a, b) which returns a + b. "
                    "No markdown or explanation."
                ),
                "check": lambda response, calls: (
                    ast.dump(ast.parse(response["result"]), include_attributes=False)
                    == ast.dump(ast.parse("def add(a, b):\n    return a + b\n"),
                                include_attributes=False)
                ),
                "capability": "coding",
            },
            "vision_v1": {
                "prompt": "Look at the supplied solid-color image. Reply with exactly one word: red.",
                "images": _synthetic_red_image(),
                "check": lambda response, calls: (
                    response["result"].strip().lower() == "red"
                ),
                "capability": "vision",
            },
        }
        case = cases[body.case_id]
        start = time.monotonic()
        observed = []
        free = providers.is_local(body.provider) and item["pricing"]["status"] == "unknown"
        rates = {body.provider: spending.Rate(
            0 if free else item["pricing"]["input_micros_per_million"],
            0 if free else item["pricing"]["output_micros_per_million"],
            server=not (own_credential and customer_enabled),
        )}
        try:
            with spending.metered(
                    database(), owner, "Model evaluation", rates, 400,
                    128 + (providers.THINKING_TOKENS if providers.thinks(body.model) else 0)) as meter:
                result = providers.generate(
                    case["prompt"],
                    provider=body.provider, candidates=[body.provider], model=body.model,
                    credential=credential, customer_providers=(
                        [body.provider] if own_credential and customer_enabled else []
                    ),
                    stream=case.get("stream", False), token_limit=meter.output_tokens, timeout=30, retry_budget=0,
                    response_format=case.get("response_format"), tools=case.get("tools"),
                    images=case.get("images"),
                    observe=lambda info: observed.append(meter.observe(info)),
                    health_scope=hashlib.sha256(owner.encode("utf-8")).hexdigest(),
                )
            outcome = "passed" if case["check"](result, result.get("tool_calls", [])) else "failed"
            detail = {"case": body.case_id}
        except spending.SpendingLimit as exc:
            raise HTTPException(409, str(exc)) from None
        except (ValueError, TypeError, SyntaxError, RecursionError):
            outcome = "failed"
            detail = {"case": body.case_id, "error": "invalid_output"}
            result = None
        except providers.ProviderError as exc:
            outcome = "error"
            detail = {"case": body.case_id, "error": str(exc)}
            result = None
        latency_ms = int((time.monotonic() - start) * 1000)
        usage = next((row for row in reversed(observed) if row.get("outcome") == "completed"), {})
        input_tokens, output_tokens = usage.get("input_tokens"), usage.get("output_tokens")
        pricing = item["pricing"]
        measured_cost = None
        if (type(input_tokens) is int and type(output_tokens) is int
                and pricing["input_micros_per_million"] is not None
                and pricing["output_micros_per_million"] is not None):
            numerator = (
                input_tokens * pricing["input_micros_per_million"]
                + output_tokens * pricing["output_micros_per_million"]
            )
            measured_cost = (numerator + 999_999) // 1_000_000
        with repository(lambda conn, _owner: conn, customer, write=True) as conn:
            conn.execute("""
                INSERT INTO ai_model_evaluations(
                    owner_id,dataset_id,case_id,provider,model,evaluation_kind,outcome,
                    latency_ms,input_tokens,output_tokens,cost_micros,measured,detail_json
                ) VALUES (?,'synthetic-v1',?,?,?,'live',?,?,?,?,?,?,?)
            """, (
                owner, body.case_id, body.provider, body.model, outcome, latency_ms,
                input_tokens, output_tokens, measured_cost,
                1, json.dumps(detail, separators=(",", ":")),
            ))
            health_outcome = (
                observed[-1].get("outcome") if observed
                else detail.get("error")
            )
            record_provider_health(
                conn, owner, body.provider, health_outcome,
            )
            if outcome == "passed":
                row = conn.execute("""
                    SELECT capabilities_json FROM ai_models
                    WHERE owner_id=? AND provider=? AND model=?
                """, (owner, body.provider, body.model)).fetchone()
                capabilities = []
                if row:
                    try:
                        value = json.loads(row["capabilities_json"])
                        if isinstance(value, list):
                            capabilities = value
                    except (TypeError, ValueError):
                        pass
                passed_capability = case.get("capability", "text_generation")
                if passed_capability not in capabilities:
                    capabilities.append(passed_capability)
                if "text_generation" not in capabilities:
                    capabilities.append("text_generation")
                conn.execute("""
                    INSERT INTO ai_models(owner_id,provider,model,availability,
                        capabilities_json,source,verified_at,updated_at)
                    VALUES (?,?,?,'available',?,'verification',unixepoch(),unixepoch())
                    ON CONFLICT(owner_id,provider,model) DO UPDATE SET
                        availability='available',capabilities_json=excluded.capabilities_json,
                        source='verification',verified_at=unixepoch(),updated_at=unixepoch()
                """, (
                    owner, body.provider, body.model,
                    json.dumps(sorted(set(capabilities)), separators=(",", ":")),
                ))
        return {
            "provider": body.provider, "model": body.model,
            "evaluation_kind": "live", "case_id": body.case_id,
            "outcome": outcome, "latency_ms": latency_ms,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_micros": measured_cost,
            "measured": True,
        }

    @api.get("/models/spending")
    def spending_status(customer=current):
        with repository(lambda conn, _owner: conn, customer) as conn:
            return {**spending.status(conn, customer["id"]), "unpriced": unpriced(conn, customer["id"])}

    @api.put("/models/spending")
    def change_spending_limit(body: SpendingChange, customer=current):
        from billing import _can_manage_billing

        with repository(lambda conn, _owner: conn, customer, write=True) as conn:
            payer = spending.limits(conn, customer["id"]).payer
            if not _can_manage_billing(conn, customer["id"], payer):
                raise HTTPException(403, "Only people who manage your team's billing can change this limit")
            spending.set_limit(conn, payer, "customer_micros", body.limit_micros)
            audit(conn, customer["id"], "ai.spending_limit_changed", payer)
            return {**spending.status(conn, customer["id"]), "unpriced": unpriced(conn, customer["id"])}

    @api.get("/models/usage")
    def usage(customer=current, limit: int = Query(default=100, ge=1, le=500)):
        with repository(lambda conn, _owner: conn, customer) as conn:
            rows = conn.execute("""
                SELECT agent,provider,model,outcome,duration_ms,input_tokens,output_tokens,
                       estimated,execution_mode,route_reason_json,cost_micros,cost_status,
                       cache_hit,retries,created_at
                FROM agent_calls WHERE owner_id=? ORDER BY id DESC LIMIT ?
            """, (customer["id"], limit)).fetchall()
            totals = conn.execute("""
                SELECT count(*) calls,
                       sum(outcome='completed') completed,
                       sum(input_tokens) input_tokens,sum(output_tokens) output_tokens,
                       sum(estimated) estimated_calls,sum(cache_hit) cache_hits,
                       sum(cost_micros) known_cost_micros,
                       sum(cost_micros IS NULL) unknown_cost_calls
                FROM agent_calls WHERE owner_id=?
            """, (customer["id"],)).fetchone()
            calls = []
            for row in rows:
                item = dict(row)
                try:
                    item["route_reason"] = json.loads(item.pop("route_reason_json"))
                except (TypeError, ValueError):
                    item["route_reason"] = {}
                calls.append(item)
            return {"totals": dict(totals), "calls": calls}

    @api.get("/models/evaluations")
    def evaluations(customer=current, limit: int = Query(default=100, ge=1, le=500)):
        with repository(lambda conn, _owner: conn, customer) as conn:
            rows = conn.execute("""
                SELECT id,dataset_id,case_id,provider,model,evaluation_kind,outcome,
                       latency_ms,input_tokens,output_tokens,cost_micros,measured,created_at
                FROM ai_model_evaluations WHERE owner_id=? ORDER BY id DESC LIMIT ?
            """, (customer["id"], limit)).fetchall()
            return {"evaluations": [dict(row) for row in rows]}

    return api
