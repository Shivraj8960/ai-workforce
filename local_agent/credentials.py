"""Private Local Agent credentials with OS keyring preference and file fallback."""

import json
import os
import stat
from pathlib import Path
from typing import Any

from .identity import state_directory
from .private_files import is_private, make_private

SERVICE_NAME = "nex-ai-local-agent"
ACCOUNT_NAME = "device-token"


def _metadata_path(*, create=False) -> Path:
    if create:
        return state_directory() / "agent.json"
    base = os.getenv("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local" / "state"
    return root / "nex-ai-agent" / "agent.json"


def _load_metadata() -> dict[str, Any]:
    path = _metadata_path()
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or not is_private(path):
        raise PermissionError("Local Agent configuration file permissions are unsafe")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise RuntimeError("Local Agent configuration is invalid") from None
    if not isinstance(value, dict):
        raise RuntimeError("Local Agent configuration is invalid")
    return value


def _write_metadata(value: dict[str, Any]) -> None:
    path = _metadata_path(create=True)
    temporary = path.with_name("agent.json.tmp")
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        make_private(temporary)
        os.replace(temporary, path)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _keyring():
    try:
        import keyring
        backend = keyring.get_keyring()
        name = f"{backend.__class__.__module__}.{backend.__class__.__name__}".lower()
        if not any(label in name for label in (
            "secretservice", "kwallet", "macos", "windows", "winvault",
        )):
            return None
        if getattr(backend, "priority", 0) <= 0:
            return None
        return keyring
    except Exception:
        return None


def load_credentials() -> dict[str, Any]:
    data = _load_metadata()
    if not data.get("device_id"):
        return data
    keyring = _keyring()
    if keyring:
        try:
            token = keyring.get_password(SERVICE_NAME, data["device_id"])
            if token:
                data["device_token"] = token
                return data
        except Exception:
            pass
    token = data.get("device_token")
    if token:
        return data
    return data


def save_credentials(*, device_id: str, device_record_id: str, customer_id: str,
                     device_token: str, api_base_url: str) -> str:
    if (not isinstance(device_id, str) or not isinstance(device_record_id, str)
            or not isinstance(customer_id, str) or not isinstance(device_token, str)
            or len(device_token.encode("utf-8")) < 32):
        raise ValueError("Invalid device credentials")
    metadata = _load_metadata()
    old_device_id = metadata.get("device_id")
    keyring = _keyring()
    storage = "private_file"
    if keyring:
        try:
            keyring.set_password(SERVICE_NAME, device_id, device_token)
            metadata.pop("device_token", None)
            storage = "os_keyring"
        except Exception:
            metadata["device_token"] = device_token
    else:
        metadata["device_token"] = device_token
    metadata.update({
        "device_id": device_id,
        "device_record_id": device_record_id,
        "customer_id": customer_id,
        "api_base_url": api_base_url.rstrip("/"),
        "credential_storage": storage,
    })
    _write_metadata(metadata)
    if old_device_id and old_device_id != device_id and keyring:
        try:
            keyring.delete_password(SERVICE_NAME, old_device_id)
        except Exception:
            pass
    return storage


def replace_token(device_token: str) -> str:
    data = load_credentials()
    if not data.get("device_id"):
        raise RuntimeError("Pair this Local Agent before rotating its credential")
    if not isinstance(device_token, str) or len(device_token.encode("utf-8")) < 32:
        raise ValueError("Device credential is invalid")
    return save_credentials(
        device_id=data["device_id"],
        device_record_id=data["device_record_id"],
        customer_id=data["customer_id"],
        device_token=device_token,
        api_base_url=data["api_base_url"],
    )
