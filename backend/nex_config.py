"""Fail-closed runtime configuration validation; values are never logged."""

import argparse
import base64
import ipaddress
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from legal import LegalDocumentError, load as load_legal
from providers import ENDPOINTS
from spending import default_limit
from workforce.app_sign_in import registered_clients
from workforce.code_runner import RUNNERS
from workforce.web_search import PROVIDERS as SEARCH_PROVIDERS


ENVIRONMENTS = {"development", "testing", "staging", "production"}
_PLACEHOLDERS = {
    "", "change-me", "replace-me", "placeholder", "your-secret-here",
}
_HOST_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


class ConfigurationError(ValueError):
    pass


@dataclass(frozen=True)
class RuntimeSettings:
    environment: str
    database_path: Path
    cors_origins: tuple[str, ...]
    trusted_hosts: tuple[str, ...]
    max_upload_bytes: int
    worker_concurrency: int
    max_concurrent_workflows: int
    billing_provider: str


def _required(env, name, *, minimum=1):
    value = env.get(name, "")
    if not isinstance(value, str) or len(value.encode("utf-8")) < minimum:
        raise ConfigurationError(f"{name} must be configured with at least {minimum} bytes")
    if value.strip().lower() in _PLACEHOLDERS:
        raise ConfigurationError(f"{name} must not use a placeholder value")
    return value


def _integer(env, name, default, minimum, maximum):
    value = env.get(name, str(default))
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ConfigurationError(f"{name} must be an integer") from None
    if not minimum <= parsed <= maximum:
        raise ConfigurationError(f"{name} must be between {minimum} and {maximum}")
    return parsed


def _valid_host(value, *, allow_wildcard=False):
    if not isinstance(value, str) or not value:
        return False
    host = value
    if host.startswith("*."):
        if not allow_wildcard:
            return False
        host = host[2:]
    if not host or len(host) > 253 or host.endswith("."):
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return all(_HOST_LABEL.fullmatch(label) for label in host.split("."))


def _origin(value, *, allow_local):
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except (TypeError, ValueError):
        raise ConfigurationError("NEX_PUBLIC_ORIGIN and NEX_CORS_ORIGINS must be valid origins") from None
    local = (parsed.hostname or "").lower() in {"localhost", "127.0.0.1", "::1"}
    allowed_scheme = parsed.scheme == "https" or (
        allow_local and local and parsed.scheme == "http"
    )
    if (
        not parsed.hostname or not allowed_scheme or parsed.username or parsed.password
        or parsed.path or parsed.query or parsed.fragment or port == 0
        or value != f"{parsed.scheme}://{parsed.netloc}"
    ):
        raise ConfigurationError("NEX_PUBLIC_ORIGIN and NEX_CORS_ORIGINS must be safe origins")
    return value


def _encryption_key_valid(env):
    ring = env.get("NEX_AI_CREDENTIAL_ENCRYPTION_KEYS", "").strip()
    active_value = env.get("NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION", "")
    if ring:
        try:
            parsed = json.loads(ring)
            active = int(active_value)
        except (ValueError, TypeError):
            return False
        if not isinstance(parsed, dict) or not 1 <= len(parsed) <= 16:
            return False
        if any(
            not isinstance(key, str) or not key.isdecimal()
            or not 1 <= int(key) <= 255 for key in parsed
        ):
            return False
        if active not in {int(key) for key in parsed}:
            return False
        values = parsed.values()
    else:
        values = (env.get("NEX_AI_CREDENTIAL_ENCRYPTION_KEY", ""),)
        try:
            active = int(active_value or "1")
        except ValueError:
            return False
        if active != 1:
            return False
    try:
        decoded = [base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True)
                   for value in values]
    except (AttributeError, UnicodeEncodeError, ValueError):
        return False
    return (
        bool(decoded)
        and all(len(value) == 32 for value in decoded)
        and len(set(decoded)) == len(decoded)
    )


def _validate_ai_provider(env, mode):
    if mode != "production":
        return
    primary = env.get("NEX_AI_PROVIDER", "").strip().lower()
    if primary not in ENDPOINTS or primary == "ollama":
        raise ConfigurationError("Production requires an explicitly configured hosted AI provider")
    fallbacks = [item.strip().lower() for item in env.get("NEX_AI_FALLBACKS", "").split(",")
                 if item.strip()]
    if (len(fallbacks) > 3 or len(set(fallbacks)) != len(fallbacks)
            or primary in fallbacks or any(item not in ENDPOINTS or item == "ollama" for item in fallbacks)):
        raise ConfigurationError("NEX_AI_FALLBACKS must contain at most three distinct hosted providers")
    for name in (primary, *fallbacks):
        endpoint = ENDPOINTS[name]
        if name == "compatible":
            base = env.get("NEX_AI_OPENAI_COMPAT_BASE_URL", "").strip().rstrip("/")
            try:
                parsed = urlsplit(base)
                port = parsed.port
            except ValueError:
                raise ConfigurationError("Compatible AI endpoint must be HTTPS") from None
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                    or parsed.query or parsed.fragment or port not in (None, 443)
                    or not parsed.path.startswith("/") or ".." in parsed.path.split("/")):
                raise ConfigurationError("Compatible AI endpoint must be HTTPS")
            key_name = endpoint.key
        else:
            key_name = endpoint.key
        if key_name:
            key = _required(env, key_name, minimum=16)
            if any(not character.isprintable() or character.isspace() for character in key):
                raise ConfigurationError(f"{key_name} contains invalid characters")
        model_name = (
            "NEX_AI_OPENAI_COMPAT_MODEL" if name == "compatible"
            else f"{name.upper()}_MODEL"
        )
        model = env.get(model_name, endpoint.model).strip()
        if not re.fullmatch(r"[\w./:-]{1,160}", model, re.ASCII):
            raise ConfigurationError(f"{model_name} must be configured")
    if env.get("NEX_AI_THINKING_EFFORT", "").strip().lower() not in {"", "low", "medium", "high"}:
        raise ConfigurationError("NEX_AI_THINKING_EFFORT must be low, medium or high")


def _validate_search(env):
    """Search is optional, but half a configuration would fail silently later."""
    provider = env.get("NEX_SEARCH_PROVIDER", "").strip().lower()
    key = env.get("NEX_SEARCH_API_KEY", "").strip()
    if not provider and not key:
        return
    if provider not in SEARCH_PROVIDERS:
        raise ConfigurationError("NEX_SEARCH_PROVIDER must be tavily or brave when search is configured")
    key = _required(env, "NEX_SEARCH_API_KEY", minimum=16).strip()
    if any(not character.isprintable() or character.isspace() for character in key):
        raise ConfigurationError("NEX_SEARCH_API_KEY contains invalid characters")


def _validate_code_runner(env):
    runner = env.get("NEX_CODE_RUNNER", "").strip().lower()
    if runner not in {"", "disabled", *RUNNERS}:
        raise ConfigurationError("NEX_CODE_RUNNER must be disabled or local")
    path = env.get("NEX_CODE_RUNNER_SOCKET", "").strip()
    if path and (not Path(path).is_absolute() or len(path) > 100):
        raise ConfigurationError("NEX_CODE_RUNNER_SOCKET must be a short absolute path")


def _validate_app_connections(env):
    if env.get("NEX_APP_CONNECTIONS", "").strip().lower() not in {"", "disabled", "enabled"}:
        raise ConfigurationError("NEX_APP_CONNECTIONS must be disabled or enabled")
    try:
        registered_clients(env.get("NEX_APP_OAUTH_CLIENTS", ""))
    except ValueError:
        raise ConfigurationError("NEX_APP_OAUTH_CLIENTS must map sign-in servers to client_id and client_secret") from None


def validate_startup_config(env=None, *, database_path=None):
    """Validate settings before startup touches a database or starts a worker."""
    env = os.environ if env is None else env
    mode = env.get("NEX_ENV", "production").strip().lower()
    if mode not in ENVIRONMENTS:
        raise ConfigurationError("NEX_ENV must be development, testing, staging, or production")

    jwt_secret = _required(env, "NEX_JWT_SECRET", minimum=32)
    if jwt_secret.strip().lower() in _PLACEHOLDERS:
        raise ConfigurationError("NEX_JWT_SECRET must be a unique secret")
    if mode in {"staging", "production"}:
        api_key = _required(env, "NEX_API_KEY", minimum=32)
        rate_limit_secret = _required(env, "NEX_RATE_LIMIT_SECRET", minimum=32)
        if len({jwt_secret, api_key, rate_limit_secret}) != 3:
            raise ConfigurationError(
                "NEX_JWT_SECRET, NEX_API_KEY and NEX_RATE_LIMIT_SECRET must be independent"
            )
        _validate_ai_provider(env, mode)
        _required(env, "NEX_PUBLIC_ORIGIN", minimum=9)
        if not _encryption_key_valid(env):
            raise ConfigurationError("AI credential encryption key configuration is invalid")

        origins = tuple(
            _origin(item.strip(), allow_local=False)
            for item in env.get("NEX_CORS_ORIGINS", "").split(",")
            if item.strip()
        )
        if not origins:
            raise ConfigurationError("NEX_CORS_ORIGINS must include at least one HTTPS origin")
        public_origin = _origin(env["NEX_PUBLIC_ORIGIN"], allow_local=False)
        if public_origin not in origins:
            raise ConfigurationError("NEX_PUBLIC_ORIGIN must also be listed in NEX_CORS_ORIGINS")

        raw_hosts = [item.strip().lower() for item in env.get("NEX_TRUSTED_HOSTS", "").split(",")
                     if item.strip()]
        if not raw_hosts or any(not _valid_host(host, allow_wildcard=True) for host in raw_hosts):
            raise ConfigurationError("NEX_TRUSTED_HOSTS must list explicit hostnames")
        trusted_hosts = tuple(dict.fromkeys(raw_hosts))
        public_host = urlsplit(public_origin).hostname.lower()
        if not any(
            host == public_host or (
                host.startswith("*.") and public_host.endswith(host[1:])
                and public_host != host[2:]
            )
            for host in trusted_hosts
        ):
            raise ConfigurationError("NEX_PUBLIC_ORIGIN host must be in NEX_TRUSTED_HOSTS")

        smtp_host = _required(env, "NEX_SMTP_HOST")
        if (
            not _valid_host(smtp_host)
            or smtp_host.lower() in {"localhost", "127.0.0.1", "::1"}
        ):
            raise ConfigurationError("Production SMTP must not use loopback")
        mail_from = _required(env, "NEX_SMTP_FROM", minimum=5)
        if (
            mail_from.count("@") != 1 or any(
                character.isspace() or not character.isprintable()
                for character in mail_from
            )
        ):
            raise ConfigurationError("NEX_SMTP_FROM must be a valid sender address")
        alert_email = env.get("NEX_ALERT_EMAIL", "").strip()
        if alert_email and (alert_email.count("@") != 1 or not alert_email.isprintable() or " " in alert_email):
            raise ConfigurationError("NEX_ALERT_EMAIL must be one email address")
        smtp_security = env.get("NEX_SMTP_SECURITY", "starttls").lower()
        if smtp_security not in {"starttls", "tls"}:
            raise ConfigurationError("Production SMTP security must be starttls or tls")
        _integer(env, "NEX_SMTP_PORT", 465 if smtp_security == "tls" else 587, 1, 65535)
        if bool(env.get("NEX_SMTP_USER")) != bool(env.get("NEX_SMTP_PASSWORD")):
            raise ConfigurationError("SMTP username and password must be configured together")
    else:
        origins = tuple(item.strip() for item in env.get("NEX_CORS_ORIGINS", "").split(",")
                        if item.strip())
        trusted_hosts = tuple(item.strip().lower() for item in env.get("NEX_TRUSTED_HOSTS", "").split(",")
                              if item.strip())

    configured_path = database_path or env.get("NEX_DATABASE_PATH") or (
        Path(__file__).resolve().with_name("workforce.db")
    )
    path = Path(configured_path).expanduser()
    if not path.is_absolute():
        raise ConfigurationError("NEX_DATABASE_PATH must be an absolute path")

    worker_concurrency = _integer(env, "NEX_WORKFLOW_CONCURRENCY", 4, 1, 12)
    max_concurrent_workflows = _integer(env, "NEX_MAX_CONCURRENT_WORKFLOWS", 2, 1, 8)
    max_upload_bytes = _integer(env, "NEX_MAX_UPLOAD_BYTES", 15 * 1024 * 1024, 64 * 1024, 16 * 1024 * 1024)
    _validate_search(env)
    try:
        default_limit(env)
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from None
    _validate_code_runner(env)
    _validate_app_connections(env)
    try:
        load_legal(env)
    except LegalDocumentError as exc:
        raise ConfigurationError(str(exc)) from None
    provider = env.get("NEX_BILLING_PROVIDER", "disabled").strip().lower()
    if provider not in {"disabled", "mock", "stripe", "razorpay"}:
        raise ConfigurationError("NEX_BILLING_PROVIDER is unsupported")
    if provider == "mock" and mode != "development":
        raise ConfigurationError("Mock payments are allowed only in development")
    live_setting = env.get("NEX_BILLING_LIVE_ENABLED", "").strip().lower()
    if live_setting not in {"", "true", "false"}:
        raise ConfigurationError("NEX_BILLING_LIVE_ENABLED must be true or false")
    live = live_setting == "true"
    if live:
        raise ConfigurationError(
            "Live billing is not implemented; payments must remain disabled"
        )
    if provider in {"stripe", "razorpay"}:
        raise ConfigurationError(
            "Stripe and Razorpay are synthetic adapters only; live billing is unavailable"
        )

    return RuntimeSettings(
        environment=mode,
        database_path=path.absolute(),
        cors_origins=origins,
        trusted_hosts=trusted_hosts,
        max_upload_bytes=max_upload_bytes,
        worker_concurrency=worker_concurrency,
        max_concurrent_workflows=max_concurrent_workflows,
        billing_provider=provider,
    )


def main():
    parser = argparse.ArgumentParser(description="Validate NEX AI runtime configuration")
    parser.add_argument("--check", action="store_true", help="validate configuration without printing values")
    args = parser.parse_args()
    if not args.check:
        parser.error("use --check")
    try:
        settings = validate_startup_config()
    except ConfigurationError as exc:
        parser.exit(2, f"Configuration invalid: {exc}\n")
    print(f"Configuration valid for {settings.environment}; secrets were not displayed.")


if __name__ == "__main__":
    main()
