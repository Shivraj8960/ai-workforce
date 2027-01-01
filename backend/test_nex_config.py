"""Fail-closed startup configuration checks using synthetic values only."""

import base64
import asyncio
import os
from pathlib import Path
import subprocess
import sys

import pytest

from nex_config import ConfigurationError, validate_startup_config


def staging_environment(tmp_path):
    return {
        "NEX_ENV": "staging",
        "NEX_JWT_SECRET": "synthetic-staging-jwt-secret-never-deployed-000000",
        "NEX_API_KEY": "synthetic-staging-api-key-never-deployed-000000000",
        "NEX_RATE_LIMIT_SECRET": "synthetic-staging-rate-key-never-deployed-000000",
        "NEX_AI_CREDENTIAL_ENCRYPTION_KEY": base64.b64encode(b"x" * 32).decode(),
        "NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION": "1",
        "NEX_PUBLIC_ORIGIN": "https://stage.test.invalid",
        "NEX_CORS_ORIGINS": "https://stage.test.invalid,https://console.test.invalid",
        "NEX_TRUSTED_HOSTS": "stage.test.invalid,console.test.invalid",
        "NEX_SMTP_HOST": "smtp.test.invalid",
        "NEX_SMTP_PORT": "587",
        "NEX_SMTP_SECURITY": "starttls",
        "NEX_SMTP_FROM": "nex@test.invalid",
        "NEX_DATABASE_PATH": str(tmp_path / "staging-copy.db"),
        "NEX_BILLING_PROVIDER": "disabled",
    }


def test_staging_requires_explicit_origins_and_secrets(tmp_path):
    settings = validate_startup_config(staging_environment(tmp_path))
    assert settings.environment == "staging"
    assert settings.database_path == tmp_path / "staging-copy.db"
    assert settings.cors_origins == (
        "https://stage.test.invalid", "https://console.test.invalid",
    )
    assert settings.trusted_hosts == ("stage.test.invalid", "console.test.invalid")
    assert settings.billing_provider == "disabled"


@pytest.mark.parametrize("name,value", [
    ("NEX_JWT_SECRET", "short"),
    ("NEX_API_KEY", "short"),
    ("NEX_RATE_LIMIT_SECRET", "short"),
    ("NEX_AI_CREDENTIAL_ENCRYPTION_KEY", "invalid-base64"),
    ("NEX_PUBLIC_ORIGIN", "http://stage.test.invalid"),
    ("NEX_CORS_ORIGINS", "*"),
    ("NEX_TRUSTED_HOSTS", "*"),
    ("NEX_SMTP_SECURITY", "plain"),
    ("NEX_SMTP_HOST", "localhost"),
    ("NEX_SMTP_USER", "synthetic-user"),
    ("NEX_ALERT_EMAIL", "a@test.invalid, b@test.invalid"),
])
def test_staging_rejects_unsafe_or_incomplete_configuration(tmp_path, name, value):
    env = staging_environment(tmp_path)
    env[name] = value
    with pytest.raises(ConfigurationError):
        validate_startup_config(env)


def test_staging_requires_public_origin_in_cors_and_trusted_hosts(tmp_path):
    env = staging_environment(tmp_path)
    env["NEX_CORS_ORIGINS"] = "https://console.test.invalid"
    with pytest.raises(ConfigurationError, match="NEX_PUBLIC_ORIGIN"):
        validate_startup_config(env)

    env = staging_environment(tmp_path)
    env["NEX_TRUSTED_HOSTS"] = "console.test.invalid"
    with pytest.raises(ConfigurationError, match="NEX_TRUSTED_HOSTS"):
        validate_startup_config(env)


def test_staging_requires_independent_authentication_secrets(tmp_path):
    env = staging_environment(tmp_path)
    env["NEX_API_KEY"] = env["NEX_JWT_SECRET"]
    with pytest.raises(ConfigurationError, match="must be independent"):
        validate_startup_config(env)


def test_upload_and_worker_limits_are_bounded(tmp_path):
    env = staging_environment(tmp_path)
    env.update({
        "NEX_MAX_UPLOAD_BYTES": str(17 * 1024 * 1024),
        "NEX_WORKFLOW_CONCURRENCY": "0",
    })
    with pytest.raises(ConfigurationError):
        validate_startup_config(env)

    env = staging_environment(tmp_path)
    env.update({
        "NEX_MAX_UPLOAD_BYTES": str(4 * 1024 * 1024),
        "NEX_WORKFLOW_CONCURRENCY": "6",
        "NEX_MAX_CONCURRENT_WORKFLOWS": "3",
    })
    settings = validate_startup_config(env)
    assert settings.max_upload_bytes == 4 * 1024 * 1024
    assert settings.worker_concurrency == 6
    assert settings.max_concurrent_workflows == 3


def test_mock_billing_is_development_only_and_live_is_unavailable(tmp_path):
    env = staging_environment(tmp_path)
    env["NEX_BILLING_PROVIDER"] = "mock"
    with pytest.raises(ConfigurationError, match="development"):
        validate_startup_config(env)

    env = staging_environment(tmp_path)
    env["NEX_BILLING_LIVE_ENABLED"] = "true"
    with pytest.raises(ConfigurationError, match="not implemented"):
        validate_startup_config(env)

    env = staging_environment(tmp_path)
    env["NEX_BILLING_PROVIDER"] = "stripe"
    with pytest.raises(ConfigurationError, match="synthetic adapters only"):
        validate_startup_config(env)


def test_production_requires_an_explicit_hosted_ai_provider_and_credentials(tmp_path):
    env = staging_environment(tmp_path)
    env.update({
        "NEX_ENV": "production",
        "NEX_AI_PROVIDER": "openai",
        "OPENAI_API_KEY": "synthetic-openai-key-never-contacted-000000",
    })
    settings = validate_startup_config(env)
    assert settings.environment == "production"
    assert settings.billing_provider == "disabled"

    for update, message in [
        ({}, "hosted AI provider"),
        ({"NEX_AI_PROVIDER": "openai", "OPENAI_API_KEY": ""}, "OPENAI_API_KEY"),
        ({"NEX_AI_PROVIDER": "ollama"}, "hosted AI provider"),
        ({"NEX_AI_PROVIDER": "compatible", "NEX_AI_OPENAI_COMPAT_BASE_URL": "http://model.test.invalid",
          "NEX_AI_OPENAI_COMPAT_API_KEY": "synthetic-compatible-key", "NEX_AI_OPENAI_COMPAT_MODEL": "model-v1"},
         "HTTPS"),
    ]:
        candidate = {**env, **update}
        if "NEX_AI_PROVIDER" not in update:
            candidate.pop("NEX_AI_PROVIDER", None)
        with pytest.raises(ConfigurationError, match=message):
            validate_startup_config(candidate)

    fallback = {**env, "NEX_AI_FALLBACKS": "gemini"}
    with pytest.raises(ConfigurationError, match="GEMINI_API_KEY"):
        validate_startup_config(fallback)


def test_development_allows_loopback_without_production_only_integrations(tmp_path):
    env = {
        "NEX_ENV": "development",
        "NEX_JWT_SECRET": "synthetic-development-jwt-secret-never-deployed-000000",
        "NEX_DATABASE_PATH": str(tmp_path / "development.db"),
        "NEX_BILLING_PROVIDER": "disabled",
    }
    settings = validate_startup_config(env)
    assert settings.environment == "development"
    assert settings.trusted_hosts == ()


def test_invalid_staging_config_fails_before_database_access(monkeypatch):
    import main

    monkeypatch.setenv("NEX_ENV", "staging")
    monkeypatch.setenv("NEX_JWT_SECRET", "synthetic-staging-secret-never-deployed-000000")
    monkeypatch.delenv("NEX_API_KEY", raising=False)
    monkeypatch.setattr(
        main, "database",
        lambda: pytest.fail("database must not be opened before startup validation"),
    )

    async def startup():
        async with main.lifespan(main.app):
            pytest.fail("invalid staging config unexpectedly started the app")

    with pytest.raises(ConfigurationError, match="NEX_API_KEY"):
        asyncio.run(startup())


def test_isolated_staging_asgi_smoke_uses_a_fresh_synthetic_database(tmp_path):
    backend = Path(__file__).resolve().parent
    env = staging_environment(tmp_path)
    env.update({
        "PATH": os.defpath,
        "HOME": str(tmp_path / "home"),
        "PYTHON_DOTENV_DISABLED": "1",
        "NEX_WORKFLOW_CONCURRENCY": "3",
        "NEX_MAX_CONCURRENT_WORKFLOWS": "1",
    })
    script = """
import os
from fastapi.testclient import TestClient
import main

with TestClient(main.app, base_url="https://stage.test.invalid") as client:
    assert main._workflow_worker.concurrency == 3
    assert main._workflow_worker.max_concurrent_workflows == 1
    health = client.get("/health")
    assert health.status_code == 200 and health.json() == {"status": "healthy"}
    assert health.headers["strict-transport-security"] == "max-age=31536000"
    assert client.get("/").status_code == 401
    assert client.get("/employees").status_code == 401
    service = client.get("/", headers={"X-API-Key": os.environ["NEX_API_KEY"]})
    assert service.status_code == 200
print("synthetic staging ASGI smoke passed")
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=backend,
        env=env,
        check=True,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert completed.stdout.strip() == "synthetic staging ASGI smoke passed"


def test_an_invalid_monthly_ai_limit_stops_the_start(tmp_path):
    env = staging_environment(tmp_path)
    for value in ("ten", "-1", "NaN", "1000001"):
        env["NEX_AI_MONTHLY_LIMIT_USD"] = value
        with pytest.raises(ConfigurationError, match="NEX_AI_MONTHLY_LIMIT_USD"):
            validate_startup_config(env)
    env["NEX_AI_MONTHLY_LIMIT_USD"] = "20.50"
    validate_startup_config(env)
