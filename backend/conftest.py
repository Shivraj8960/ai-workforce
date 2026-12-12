"""Keep backend pytest collection and default application paths isolated."""

import os
import secrets
import socket
from email import policy
from email.parser import BytesParser
from queue import Queue

import pytest


os.environ["PYTHON_DOTENV_DISABLED"] = "1"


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
    for key in ("NEX_SMTP_HOST", "NEX_SMTP_USER", "NEX_SMTP_PASSWORD", "NEX_PUBLIC_ORIGIN"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def inbox(identity_env, monkeypatch):
    """Real SMTP transport, bound only to loopback with synthetic recipients."""
    from aiosmtpd.controller import Controller

    messages = Queue()

    class Inbox:
        async def handle_DATA(self, server, session, envelope):
            mail = BytesParser(policy=policy.default).parsebytes(envelope.content)
            messages.put(mail.get_content().splitlines()[2])
            return "250 OK"

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    controller = Controller(Inbox(), hostname="127.0.0.1", port=port)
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
