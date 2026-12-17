"""One-time device pairing; customer JWTs and service API keys are not accepted."""

import json
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .credentials import save_credentials
from .identity import get_device_id


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _base_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("Invalid backend URL")
    parsed = urlsplit(value.rstrip("/"))
    local = (parsed.hostname or "").lower() in {"localhost", "127.0.0.1", "::1"}
    path = parsed.path
    safe_path = (
        path == ""
        or (
            path.startswith("/")
            and "//" not in path
            and all(re.fullmatch(r"[A-Za-z0-9_-]+", part)
                    for part in path.strip("/").split("/"))
        )
    )
    if (parsed.scheme not in {"https", "http"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or not safe_path
            or (parsed.scheme != "https" and not local)
            or parsed.port not in {None, 80, 443, 8000, 8080}):
        raise ValueError("Use HTTPS or loopback HTTP for local testing")
    return value.rstrip("/")


def pair(base_url: str, pairing_code: str, *, device_name=None, timeout=10):
    base_url = _base_url(base_url)
    if not isinstance(pairing_code, str) or not 32 <= len(pairing_code) <= 128:
        raise ValueError("Pairing code is invalid")
    device_id = get_device_id()
    import platform
    device_name = device_name or f"{platform.node() or 'Local Agent'}"
    body = json.dumps({
        "pairing_code": pairing_code,
        "device_id": device_id,
        "device_name": device_name[:100],
    }, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        base_url + "/computer/agent/pair",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=max(2, min(30, int(timeout)))) as response:
            if response.status != 201:
                raise RuntimeError("Pairing was rejected")
            packet = json.loads(response.read(8192))
    except urllib.error.HTTPError:
        raise RuntimeError("Pairing code is invalid, expired, or already used") from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        raise RuntimeError("Could not reach the NEX AI pairing endpoint") from None
    if (packet.get("device_id") != device_id
            or not isinstance(packet.get("device_record_id"), str)
            or not isinstance(packet.get("device_token"), str)
            or not isinstance(packet.get("customer_id"), str)):
        raise RuntimeError("Pairing response was invalid")
    storage = save_credentials(
        device_id=device_id,
        device_record_id=packet["device_record_id"],
        customer_id=packet["customer_id"],
        device_token=packet["device_token"],
        api_base_url=base_url,
    )
    return {
        "device_id": device_id,
        "device_record_id": packet["device_record_id"],
        "storage": storage,
    }
