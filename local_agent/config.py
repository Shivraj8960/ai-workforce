import os
from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class AgentConfig:
    websocket_url: str
    device_token: str
    reconnect_max_seconds: int = 60

    @classmethod
    def from_environment(cls):
        url = os.getenv("NEX_AGENT_WS_URL", "").strip()
        token = os.getenv("NEX_AGENT_DEVICE_TOKEN", "")

        if not url:
            raise ValueError("NEX_AGENT_WS_URL is required")

        parsed = urlparse(url)
        local_hosts = {"localhost", "127.0.0.1", "::1"}

        if parsed.scheme != "wss" and not (
            parsed.scheme == "ws" and parsed.hostname in local_hosts
        ):
            raise ValueError("WebSocket must use WSS, except for localhost testing")

        if not parsed.hostname:
            raise ValueError("Invalid WebSocket hostname")

        if parsed.username or parsed.password:
            raise ValueError("Credentials must not be embedded in the URL")

        if not token or len(token.encode("utf-8")) < 32:
            raise ValueError("Device token must contain at least 32 bytes")

        return cls(websocket_url=url, device_token=token)
