"""Keep backend pytest collection and default application paths isolated."""

import os
import secrets
import socket
import base64
from email import policy
from email.parser import BytesParser
from queue import Queue

import pytest


os.environ["PYTHON_DOTENV_DISABLED"] = "1"
_EXTERNAL_INTEGRATION_SETTINGS = (
    "INCEPTION_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY", "GROQ_API_KEY", "NVIDIA_API_KEY",
    "OPENROUTER_API_KEY", "DEEPSEEK_API_KEY", "MISTRAL_API_KEY",
    "NEX_AI_OPENAI_COMPAT_API_KEY", "NEX_AI_OPENAI_COMPAT_BASE_URL",
    "NEX_AI_OPENAI_COMPAT_MODEL", "NEX_AI_PROVIDER", "NEX_AI_FALLBACKS",
    "NEX_AI_PLAN_WITH_PROVIDER", "NEX_AI_CUSTOMER_PROVIDERS_ENABLED",
    "OLLAMA_MODEL", "NEX_EMBEDDING_PROVIDER", "NEX_EMBEDDING_BASE_URL",
    "NEX_EMBEDDING_API_KEY", "NEX_SMTP_HOST", "NEX_SMTP_PORT",
    "NEX_SMTP_SECURITY", "NEX_SMTP_USER", "NEX_SMTP_PASSWORD",
    "NEX_SMTP_FROM", "NEX_ALERT_EMAIL", "NEX_LEGAL_DIR", "STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET",
    "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET",
    "NEX_BILLING_WEBHOOK_SECRET", "NEX_SEARCH_PROVIDER", "NEX_SEARCH_API_KEY",
)
for _setting in _EXTERNAL_INTEGRATION_SETTINGS:
    os.environ.pop(_setting, None)
os.environ.update({
    "NEX_ENV": "testing",
    "NEX_JWT_SECRET": "synthetic-test-jwt-secret-never-used-outside-tests-000000",
    "NEX_API_KEY": "synthetic-test-service-key-never-used-outside-tests-000000",
    "NEX_RATE_LIMIT_SECRET": "synthetic-test-rate-secret-never-used-outside-tests-000000",
    "NEX_AI_CREDENTIAL_ENCRYPTION_KEY": base64.b64encode(
        b"synthetic-model-key-material-32!"
    ).decode("ascii"),
    "NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION": "1",
    "NEX_CORS_ORIGINS": "https://testserver,https://app.test.invalid",
    "NEX_TRUSTED_HOSTS": "testserver,127.0.0.1,localhost,app.test.invalid",
    "NEX_PUBLIC_ORIGIN": "https://app.test.invalid",
    "NEX_BILLING_PROVIDER": "disabled",
})


@pytest.fixture(autouse=True)
def isolated_app_storage(monkeypatch, tmp_path):
    import main

    monkeypatch.setattr(main, "DATABASE", str(tmp_path / "workforce.db"))
    monkeypatch.setattr(main, "_device_registry", None)
    monkeypatch.setattr(main, "_computer_agent_service", None)


@pytest.fixture
def identity_env(monkeypatch):
    monkeypatch.setenv("NEX_ENV", "production")
    monkeypatch.setenv("NEX_ALLOW_PUBLIC_REGISTRATION", "true")
    monkeypatch.setenv("NEX_REQUIRE_EMAIL_VERIFICATION", "true")
    for key in ("NEX_JWT_SECRET", "NEX_API_KEY", "NEX_RATE_LIMIT_SECRET"):
        monkeypatch.setenv(key, secrets.token_hex(32))
    monkeypatch.setenv("NEX_SMTP_HOST", "smtp.synthetic.invalid")
    monkeypatch.setenv("NEX_SMTP_PORT", "587")
    monkeypatch.setenv("NEX_SMTP_SECURITY", "starttls")
    monkeypatch.delenv("NEX_SMTP_USER", raising=False)
    monkeypatch.delenv("NEX_SMTP_PASSWORD", raising=False)
    monkeypatch.setenv("NEX_SMTP_FROM", "nex-test@test.invalid")
    monkeypatch.setenv("NEX_PUBLIC_ORIGIN", "https://testserver")
    monkeypatch.setenv("NEX_AI_PROVIDER", "compatible")
    monkeypatch.setenv(
        "NEX_AI_OPENAI_COMPAT_BASE_URL", "https://model.synthetic.invalid/v1",
    )
    monkeypatch.setenv(
        "NEX_AI_OPENAI_COMPAT_API_KEY", "synthetic-compatible-key-never-contacted",
    )
    monkeypatch.setenv("NEX_AI_OPENAI_COMPAT_MODEL", "synthetic-model")


@pytest.fixture
def inbox(identity_env, monkeypatch):
    """Real SMTP transport, bound only to loopback with synthetic recipients."""
    from aiosmtpd.controller import Controller

    messages = Queue()
    deliveries = Queue()

    class Inbox:
        reject_delivery = False

        async def handle_DATA(self, server, session, envelope):
            if self.reject_delivery:
                return "451 synthetic SMTP sink failure"
            mail = BytesParser(policy=policy.default).parsebytes(envelope.content)
            deliveries.put((mail, tuple(envelope.rcpt_tos)))
            plain = mail.get_body(preferencelist=("plain",))
            content = plain.get_content() if plain else ""
            for line in content.splitlines():
                if "/#verify=" in line or "/#reset=" in line:
                    messages.put(line)
                    break
            return "250 OK"

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    handler = Inbox()
    controller = Controller(handler, hostname="127.0.0.1", port=port)
    messages.deliveries = deliveries
    messages.smtp_handler = handler
    monkeypatch.setenv("NEX_ENV", "development")
    monkeypatch.setenv("NEX_SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("NEX_SMTP_SECURITY", "local")
    monkeypatch.setenv("NEX_SMTP_PORT", str(port))
    monkeypatch.setenv("NEX_SMTP_FROM", "test@test.invalid")
    monkeypatch.setenv("NEX_PUBLIC_ORIGIN", "https://testserver")
    controller.start()
    try:
        yield messages
    finally:
        controller.stop()
