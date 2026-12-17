import os
import re
import hashlib
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse, urlsplit, urlunsplit

from .identity import state_directory


def _has_safe_agent_path(path):
    if not isinstance(path, str) or not path.startswith("/") or "//" in path:
        return False
    segments = path.strip("/").split("/")
    if segments[-3:] != ["computer", "agent", "ws"]:
        return False
    return all(
        re.fullmatch(r"[A-Za-z0-9_-]+", segment)
        for segment in segments
    )


@dataclass(frozen=True)
class AgentConfig:
    websocket_url: str
    device_token: str
    reconnect_max_seconds: int = 60
    customer_id: str | None = None
    device_record_id: str | None = None
    execution_enabled: bool = False
    workspace_directory: Path | None = None

    @classmethod
    def from_environment(cls):
        from .credentials import load_credentials

        credentials = load_credentials()
        url = os.getenv("NEX_AGENT_WS_URL", "").strip()
        if not url and credentials.get("api_base_url"):
            api = urlsplit(credentials["api_base_url"])
            scheme = "ws" if api.scheme == "http" else "wss"
            url = urlunsplit((
                scheme, api.netloc, api.path.rstrip("/") + "/computer/agent/ws", "", "",
            ))
        token = credentials.get("device_token") or os.getenv("NEX_AGENT_DEVICE_TOKEN", "")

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

        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Credentials must not be embedded in the URL")
        if not _has_safe_agent_path(parsed.path):
            raise ValueError("NEX_AGENT_WS_URL must use /computer/agent/ws")

        if not token or len(token.encode("utf-8")) < 32:
            raise ValueError("Device token must contain at least 32 bytes")

        workspace = Path(os.getenv(
            "NEX_AGENT_WORKSPACE",
            str(state_directory() / "workspaces"),
        )).expanduser()
        if not workspace.is_absolute():
            raise ValueError("Local Agent workspace must be an absolute path")
        workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
        if (workspace.is_symlink() or not workspace.is_dir()
                or stat.S_IMODE(workspace.stat().st_mode) & 0o077):
            raise PermissionError("Local Agent workspace base must be a private directory")

        customer_id = credentials.get("customer_id")
        device_record_id = credentials.get("device_record_id")
        if customer_id is not None and (
            not isinstance(customer_id, str) or not customer_id.strip()
            or len(customer_id) > 128
        ):
            raise ValueError("Paired Local Agent customer identity is invalid")
        if device_record_id is not None and not isinstance(device_record_id, str):
            raise ValueError("Paired Local Agent device identity is invalid")
        if bool(customer_id) != bool(device_record_id):
            raise ValueError("Paired Local Agent identity is incomplete")
        if customer_id:
            try:
                parsed_device_record_id = uuid.UUID(device_record_id)
            except (ValueError, TypeError, AttributeError):
                raise ValueError("Paired Local Agent device identity is invalid") from None
            if str(parsed_device_record_id) != device_record_id:
                raise ValueError("Paired Local Agent device identity is invalid")
            owner_partition = hashlib.sha256(customer_id.encode("utf-8")).hexdigest()[:32]
            workspace = workspace / owner_partition
            workspace.mkdir(mode=0o700, exist_ok=True)
            if (workspace.is_symlink() or not workspace.is_dir()
                    or stat.S_IMODE(workspace.stat().st_mode) & 0o077):
                raise PermissionError("Local Agent owner workspace is not private")
            workspace = workspace / device_record_id
        else:
            workspace = workspace / "unpaired"
        workspace.mkdir(mode=0o700, exist_ok=True)
        if (workspace.is_symlink() or not workspace.is_dir()
                or stat.S_IMODE(workspace.stat().st_mode) & 0o077):
            raise PermissionError("Local Agent device workspace is not private")

        enabled = os.getenv("NEX_AGENT_EXECUTION_ENABLED", "0")
        if enabled not in {"0", "1"}:
            raise ValueError("NEX_AGENT_EXECUTION_ENABLED must be 0 or 1")

        return cls(
            websocket_url=url,
            device_token=token,
            customer_id=customer_id,
            device_record_id=device_record_id,
            execution_enabled=enabled == "1",
            workspace_directory=workspace,
        )
