"""Typed, durable computer command envelopes and owner-scoped grants."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import time
import uuid
from urllib.parse import urlsplit

from fastapi import HTTPException

from computer_agent.permissions import ActionCategory
from database.repositories import audit


MAX_COMMAND_SECONDS = 120
MAX_RESULT_BYTES = 48 * 1024
APPLICATIONS = {
    "firefox", "firefox-esr", "chromium", "chromium-browser",
    "google-chrome", "libreoffice", "gnome-calculator", "nautilus",
    "mousepad", "thunar",
}
CAPABILITIES = {
    "capture_screen": ("screen.capture", ActionCategory.READ, False),
    "get_active_window": ("screen.observe", ActionCategory.READ, False),
    "list_windows": ("screen.observe", ActionCategory.READ, False),
    "mouse_move": ("desktop.pointer", ActionCategory.LOCAL, True),
    "mouse_click": ("desktop.pointer", ActionCategory.LOCAL, True),
    "mouse_drag": ("desktop.pointer", ActionCategory.LOCAL, True),
    "scroll": ("desktop.pointer", ActionCategory.LOCAL, True),
    "keyboard_type": ("desktop.keyboard", ActionCategory.LOCAL, True),
    "keyboard_shortcut": ("desktop.keyboard", ActionCategory.LOCAL, True),
    "focus_window": ("desktop.window", ActionCategory.LOCAL, True),
    "minimize_window": ("desktop.window", ActionCategory.LOCAL, True),
    "maximize_window": ("desktop.window", ActionCategory.LOCAL, True),
    "resize_window": ("desktop.window", ActionCategory.LOCAL, True),
    "open_app": ("desktop.launch", ActionCategory.LOCAL, True),
    "browser_open": ("browser.navigate", ActionCategory.EXTERNAL, True),
    "browser_read": ("browser.read", ActionCategory.READ, False),
    "browser_screenshot": ("browser.read", ActionCategory.READ, False),
    "browser_click": ("browser.interact", ActionCategory.LOCAL, True),
    "browser_fill": ("browser.interact", ActionCategory.LOCAL, True),
    "browser_select": ("browser.interact", ActionCategory.LOCAL, True),
    "browser_submit": ("browser.submit", ActionCategory.EXTERNAL, True),
    "browser_send_message": ("browser.message", ActionCategory.EXTERNAL, True),
    "browser_purchase": ("browser.purchase", ActionCategory.EXTERNAL, True),
    "browser_scroll": ("browser.interact", ActionCategory.LOCAL, True),
    "browser_new_tab": ("browser.navigate", ActionCategory.EXTERNAL, True),
    "browser_close_tab": ("browser.interact", ActionCategory.LOCAL, True),
    "browser_upload": ("file.upload", ActionCategory.LOCAL, True),
    "browser_download": ("file.download", ActionCategory.LOCAL, True),
    "file_list": ("file.read", ActionCategory.READ, False),
    "file_read": ("file.read", ActionCategory.READ, False),
    "file_write": ("file.write", ActionCategory.LOCAL, True),
    "file_copy": ("file.modify", ActionCategory.LOCAL, True),
    "file_move": ("file.modify", ActionCategory.LOCAL, True),
    "file_delete": ("file.delete", ActionCategory.LOCAL, True),
    "file_restore": ("file.restore", ActionCategory.LOCAL, True),
    "stop": ("emergency.stop", ActionCategory.READ, False),
}
READ_CAPABILITIES = {
    capability
    for capability, category, _requires_approval in CAPABILITIES.values()
    if category == ActionCategory.READ
}
_SESSION = re.compile(r"^[0-9a-f]{32}$")
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_SELECTOR = re.compile(r"^(?:css|text|role|label|placeholder|testid):.{1,500}$")
_SECRET_PATH_PARTS = {
    ".ssh", ".gnupg", ".aws", ".azure", ".config", "credentials",
    "passwords", "keyrings", "browser", "profiles", "wallet",
}
_SENSITIVE_TEXT = re.compile(
    r"(?:password|passphrase|secret|api[\s_-]*key|access[\s_-]*token|"
    r"recovery[\s_-]*code|verification[\s_-]*code|one[\s_-]*time[\s_-]*code|"
    r"\bpin\b|\botp\b)",
    re.IGNORECASE,
)
_SHORTCUTS = {
    ("CTRL", "L"), ("CTRL", "F"), ("CTRL", "T"), ("CTRL", "W"),
    ("CTRL", "TAB"), ("CTRL", "SHIFT", "TAB"), ("ALT", "TAB"),
    ("CTRL", "A"),
    ("CTRL", "Z"), ("CTRL", "Y"), ("TAB",), ("SHIFT", "TAB"),
    ("ENTER",), ("ESC",), ("LEFT",), ("RIGHT",), ("UP",), ("DOWN",),
    ("HOME",), ("END",), ("PAGEUP",), ("PAGEDOWN",),
}
_WINDOW_ID = re.compile(r"0x[0-9a-fA-F]{1,16}\Z")


def canonical(value: object) -> bytes:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Invalid command payload") from None


def _bounded_int(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("Invalid command parameter")
    return value


def _relative_path(value):
    if (not isinstance(value, str) or not value or len(value) > 1024
            or "\x00" in value or "\\" in value):
        raise ValueError("Invalid workspace-relative path")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Invalid workspace-relative path")
    if any(part.lower() in _SECRET_PATH_PARTS for part in parts):
        raise ValueError("Sensitive paths are not available")
    if any(part.lower().startswith((".env", "id_rsa", "id_ed25519")) for part in parts):
        raise ValueError("Sensitive paths are not available")
    return value


def _selector(value):
    if not isinstance(value, str) or not _SELECTOR.fullmatch(value):
        raise ValueError("Use a typed, bounded browser selector")
    return value


def _valid_host(value):
    if not isinstance(value, str) or not value or len(value) > 253:
        return False
    if value.endswith(".."):
        return False
    value = value[:-1] if value.endswith(".") else value
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        labels = value.lower().rstrip(".").split(".")
        return all(_HOST_LABEL.fullmatch(label) for label in labels)
    return address.version == 4 and address.is_global


def _public_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("Invalid browser URL")
    try:
        parsed = urlsplit(value)
        port = parsed.port
        address = ipaddress.ip_address(parsed.hostname or "")
    except ValueError:
        parsed = urlsplit(value)
        port = parsed.port
        address = None
    if (parsed.scheme not in {"https", "http"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.fragment
            or port not in {None, 80, 443}):
        raise ValueError("Only public HTTP/HTTPS URLs are supported")
    host = parsed.hostname.lower().rstrip(".")
    if not _valid_host(host):
        raise ValueError("Invalid browser hostname")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("Private network URLs are blocked")
    if address is not None and not address.is_global:
        raise ValueError("Private network URLs are blocked")
    return value, host


def validate_parameters(action: str, parameters: dict) -> tuple[dict, str, bool]:
    if not isinstance(action, str) or action not in CAPABILITIES or not isinstance(parameters, dict):
        raise ValueError("Unsupported automation action")
    capability, category, requires_approval = CAPABILITIES[action]
    p = parameters
    expected = {
        "capture_screen": set(),
        "get_active_window": set(),
        "list_windows": set(),
        "mouse_move": {"x", "y"},
        "mouse_click": {"x", "y", "button", "clicks"},
        "mouse_drag": {"from_x", "from_y", "to_x", "to_y", "duration_ms"},
        "scroll": {"delta_x", "delta_y"},
        "keyboard_type": {"text"},
        "keyboard_shortcut": {"keys"},
        "focus_window": {"window_id"},
        "minimize_window": {"window_id"},
        "maximize_window": {"window_id"},
        "resize_window": {"window_id", "width", "height"},
        "open_app": {"app"},
        "browser_open": {"url", "session_id"},
        "browser_read": {"session_id", "mode"},
        "browser_screenshot": {"session_id"},
        "browser_click": {"session_id", "selector"},
        "browser_fill": {"session_id", "selector", "value"},
        "browser_select": {"session_id", "selector", "value"},
        "browser_submit": {"session_id", "selector"},
        "browser_send_message": {"session_id", "selector", "value"},
        "browser_purchase": {"session_id", "selector"},
        "browser_scroll": {"session_id", "delta_y"},
        "browser_new_tab": {"session_id", "url"},
        "browser_close_tab": {"session_id", "index"},
        "browser_upload": {"session_id", "selector", "path"},
        "browser_download": {"session_id", "selector", "path"},
        "file_list": {"path"},
        "file_read": {"path"},
        "file_write": {"path", "content"},
        "file_copy": {"source", "destination"},
        "file_move": {"source", "destination"},
        "file_delete": {"path"},
        "file_restore": {"recovery_id", "destination"},
        "stop": set(),
    }[action]
    # Only opening a window can name a sign-in that the customer saved on that computer.
    if set(p) - ({"sign_in"} if action == "browser_open" else set()) != expected:
        raise ValueError("Unexpected or missing command parameters")
    p = dict(p)
    if action in {"mouse_move", "mouse_click"}:
        p["x"] = _bounded_int(p["x"], 0, 10000)
        p["y"] = _bounded_int(p["y"], 0, 10000)
    if action == "mouse_drag":
        for key in ("from_x", "from_y", "to_x", "to_y"):
            p[key] = _bounded_int(p[key], 0, 10000)
        p["duration_ms"] = _bounded_int(p["duration_ms"], 0, 2500)
    if action == "mouse_click":
        if not isinstance(p["button"], str) or p["button"] not in {"left", "middle", "right"}:
            raise ValueError("Invalid mouse button")
        p["clicks"] = _bounded_int(p["clicks"], 1, 2)
    if action == "scroll":
        p["delta_x"] = _bounded_int(p["delta_x"], -2000, 2000)
        p["delta_y"] = _bounded_int(p["delta_y"], -2000, 2000)
    if action == "keyboard_type":
        if (not isinstance(p["text"], str) or not p["text"] or len(p["text"]) > 500
                or any(ord(ch) < 32 and ch not in "\n\t" for ch in p["text"])
                or _SENSITIVE_TEXT.search(p["text"])):
            raise ValueError("Invalid keyboard input")
    if action == "keyboard_shortcut" and (
        not isinstance(p["keys"], list) or not 1 <= len(p["keys"]) <= 3
        or not all(isinstance(key, str) for key in p["keys"])
        or tuple(p["keys"]) not in _SHORTCUTS
    ):
        raise ValueError("Keyboard shortcut is not allowlisted")
    if action in {
        "focus_window", "minimize_window", "maximize_window", "resize_window",
    }:
        if not isinstance(p["window_id"], str) or not _WINDOW_ID.fullmatch(p["window_id"]):
            raise ValueError("Invalid X11 window ID")
    if action == "resize_window":
        p["width"] = _bounded_int(p["width"], 1, 10000)
        p["height"] = _bounded_int(p["height"], 1, 10000)
    if action == "open_app" and (
        not isinstance(p["app"], str) or p["app"] not in APPLICATIONS
    ):
        raise ValueError("Application is not allowlisted")
    if action.startswith("browser_") and action != "browser_open":
        if not isinstance(p.get("session_id"), str) or not _SESSION.fullmatch(p["session_id"]):
            raise ValueError("Invalid browser session")
    if action in {"browser_open", "browser_new_tab"}:
        p["url"], host = _public_url(p["url"])
        if not _SESSION.fullmatch(p["session_id"]):
            raise ValueError("Invalid browser session")
        if "sign_in" in p and (not _valid_host(p["sign_in"]) or "." not in p["sign_in"]
                               or not (host == p["sign_in"] or host.endswith("." + p["sign_in"]))):
            raise ValueError("This sign-in does not belong to that page")
    if action == "browser_read" and (
        not isinstance(p["mode"], str) or p["mode"] not in {"text", "dom", "structured"}
    ):
        raise ValueError("Invalid browser read mode")
    if action in {"browser_click", "browser_fill", "browser_select",
                  "browser_submit", "browser_send_message", "browser_purchase",
                  "browser_upload", "browser_download"}:
        p["selector"] = _selector(p["selector"])
    if action in {"browser_fill", "browser_select", "browser_send_message"}:
        if not isinstance(p["value"], str) or len(p["value"]) > 2000:
            raise ValueError("Invalid browser value")
    if action == "browser_scroll":
        p["delta_y"] = _bounded_int(p["delta_y"], -2000, 2000)
    if action == "browser_close_tab":
        p["index"] = _bounded_int(p["index"], 0, 20)
    if action in {
        "browser_upload", "browser_download", "file_list", "file_read", "file_delete",
    }:
        if action == "file_list" and p["path"] == ".":
            p["path"] = "."
        else:
            p["path"] = _relative_path(p["path"])
    if action in {"file_copy", "file_move"}:
        p["source"] = _relative_path(p["source"])
        p["destination"] = _relative_path(p["destination"])
    if action == "file_write":
        p["path"] = _relative_path(p["path"])
        if (not isinstance(p["content"], str)
                or len(p["content"].encode("utf-8")) > 12 * 1024
                or "\x00" in p["content"]):
            raise ValueError("File content exceeds the 12 KiB limit")
    if action == "file_restore":
        if (not isinstance(p["recovery_id"], str)
                or not re.fullmatch(r"[0-9a-f]{16}-[^/\\]{1,255}", p["recovery_id"])):
            raise ValueError("Invalid file recovery ID")
        p["destination"] = _relative_path(p["destination"])
    return p, capability, requires_approval


def envelope_hash(envelope: dict) -> str:
    unsigned = {
        key: value for key, value in envelope.items()
        if key not in {"payload_sha256", "execution_status"}
    }
    return hashlib.sha256(canonical(unsigned)).hexdigest()


def make_envelope(*, command_id, owner_id, device_record_id, workflow_id, task_id,
                  action, parameters, expires_at, required_permissions, approval_reference,
                  execution_status="approved"):
    normalized, _capability, _approval = validate_parameters(action, parameters)
    envelope = {
        "type": "execute_command",
        "protocol_version": 2,
        "command_id": command_id,
        "customer_id": owner_id,
        "device_record_id": device_record_id,
        "workflow_id": workflow_id,
        "task_id": task_id,
        "action": action,
        "parameters": normalized,
        "expires_at": int(expires_at),
        "required_permissions": sorted(set(required_permissions)),
        "approval_reference": approval_reference,
        "execution_status": execution_status,
    }
    envelope["payload_sha256"] = envelope_hash(envelope)
    return envelope


def validate_envelope(value: dict, *, owner_id: str, device_record_id: str, now=None):
    fields = {
        "type", "protocol_version", "command_id", "customer_id", "device_record_id",
        "workflow_id", "task_id", "action", "parameters", "expires_at",
        "required_permissions", "approval_reference", "execution_status", "payload_sha256",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("Invalid command envelope")
    if value["type"] != "execute_command" or value["protocol_version"] != 2:
        raise ValueError("Unsupported command protocol")
    try:
        command_id = uuid.UUID(value["command_id"])
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid command ID") from None
    if str(command_id) != value["command_id"] or command_id.version != 4:
        raise ValueError("Invalid command ID")
    if value["customer_id"] != owner_id or value["device_record_id"] != device_record_id:
        raise ValueError("Command identity mismatch")
    try:
        if str(uuid.UUID(value["device_record_id"])) != value["device_record_id"]:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid device record ID") from None
    if (value["workflow_id"] is not None and
            (not isinstance(value["workflow_id"], str) or len(value["workflow_id"]) > 80)):
        raise ValueError("Invalid workflow binding")
    if (value["task_id"] is not None and
            (not isinstance(value["task_id"], str)
             or not re.fullmatch(r"TASK-[A-Za-z0-9_-]{1,64}", value["task_id"]))):
        raise ValueError("Invalid task binding")
    if value["execution_status"] != "dispatched":
        raise ValueError("Command is not in a dispatchable state")
    now = int(time.time()) if now is None else int(now)
    if type(value["expires_at"]) is not int or not now < value["expires_at"] <= now + MAX_COMMAND_SECONDS:
        raise ValueError("Command expired or has an invalid lifetime")
    if (not isinstance(value["required_permissions"], list) or not all(
        isinstance(item, str) and 1 <= len(item) <= 280
        for item in value["required_permissions"]
    ) or value["required_permissions"] != sorted(set(value["required_permissions"]))):
        raise ValueError("Invalid command permissions")
    if value["approval_reference"] is not None and (
        not isinstance(value["approval_reference"], str)
        or not 1 <= len(value["approval_reference"]) <= 128
    ):
        raise ValueError("Invalid approval reference")
    parameters, capability, requires_approval = validate_parameters(
        value["action"], value["parameters"],
    )
    if parameters != value["parameters"] or capability not in value["required_permissions"]:
        raise ValueError("Command permission mismatch")
    host_scopes = [
        item[len("browser.host:"):] for item in value["required_permissions"]
        if item.startswith("browser.host:")
    ]
    expected_permissions = {capability}
    if value["action"] in {"browser_open", "browser_new_tab"}:
        host = urlsplit(value["parameters"]["url"]).hostname.lower().rstrip(".")
        if (len(host_scopes) != 1 or not _valid_host(host_scopes[0])
                or not (host == host_scopes[0]
                        or host.endswith("." + host_scopes[0]))):
            raise ValueError("Browser command lacks an approved host scope")
        expected_permissions.add("browser.host:" + host_scopes[0])
    elif host_scopes:
        raise ValueError("Unexpected browser host scope")
    if set(value["required_permissions"]) != expected_permissions:
        raise ValueError("Command contains unexpected permission scopes")
    if requires_approval and value["approval_reference"] is None:
        raise ValueError("Command lacks required approval")
    if not re.fullmatch(r"[0-9a-f]{64}", str(value["payload_sha256"])):
        raise ValueError("Invalid command integrity hash")
    if not hmac.compare_digest(envelope_hash(value), value["payload_sha256"]):
        raise ValueError("Command integrity check failed")
    return value


class AutomationStore:
    def __init__(self, database):
        self.database = database

    def grant(self, owner, device_id, capability, scope, approval_required, expires_at=None):
        if capability not in {item[0] for item in CAPABILITIES.values()}:
            raise HTTPException(422, "Unknown computer-use capability")
        if type(approval_required) is not bool:
            raise HTTPException(422, "approval_required must be a boolean")
        if capability in READ_CAPABILITIES and approval_required:
            raise HTTPException(
                422,
                "Read-only capabilities use an explicit grant instead of an action approval",
            )
        if not isinstance(scope, dict):
            raise HTTPException(422, "Permission scope must be an object")
        if expires_at is not None and (
            type(expires_at) is not int or not int(time.time()) < expires_at <= int(time.time()) + 31_536_000
        ):
            raise HTTPException(422, "Permission expiry must be within the next year")
        if capability == "browser.navigate":
            hosts = scope.get("hosts", [])
            if (set(scope) != {"hosts"} or not isinstance(hosts, list) or not hosts
                    or len(hosts) > 50 or any(not _valid_host(host) for host in hosts)):
                raise HTTPException(422, "Browser permission requires an explicit host allowlist")
            scope = {"hosts": sorted({host.lower().rstrip(".") for host in hosts})}
        elif scope:
            raise HTTPException(422, "This permission does not accept scope parameters")
        if len(json.dumps(scope, separators=(",", ":")).encode("utf-8")) > 4096:
            raise HTTPException(422, "Permission scope exceeds its size limit")
        with self.database().transaction() as conn:
            device = conn.execute(
                "SELECT 1 FROM devices WHERE owner_id=? AND id=? AND status='active'",
                (owner, device_id),
            ).fetchone()
            if not device:
                raise HTTPException(404, "Device not found")
            permission_id = uuid.uuid4().hex
            conn.execute("""
                INSERT INTO automation_permissions(
                    id,owner_id,device_record_id,capability,scope_json,enabled,
                    approval_required,granted_by,expires_at
                ) VALUES(?,?,?,?,?,1,?,?,?)
                ON CONFLICT(owner_id,device_record_id,capability) DO UPDATE SET
                    scope_json=excluded.scope_json,enabled=1,
                    approval_required=excluded.approval_required,granted_by=excluded.granted_by,
                    expires_at=excluded.expires_at,updated_at=unixepoch()
            """, (permission_id, owner, device_id, capability,
                  json.dumps(scope, separators=(",", ":")), int(approval_required), owner, expires_at))
            conn.execute("""
                INSERT INTO automation_audit_events(owner_id,device_record_id,event,detail)
                VALUES(?,?,'permission.granted',?)
            """, (owner, device_id, capability))
        return {"capability": capability, "enabled": True}

    def revoke(self, owner, device_id, capability):
        with self.database().transaction() as conn:
            changed = conn.execute("""
                UPDATE automation_permissions SET enabled=0,updated_at=unixepoch()
                WHERE owner_id=? AND device_record_id=? AND capability=? AND enabled=1
            """, (owner, device_id, capability)).rowcount
            if not changed:
                raise HTTPException(404, "Permission not found")
            conn.execute("""
                INSERT INTO automation_audit_events(owner_id,device_record_id,event,detail)
                VALUES(?,?,'permission.revoked',?)
            """, (owner, device_id, capability))
        return {"capability": capability, "enabled": False}

    def permissions(self, owner, device_id):
        with self.database().read() as conn:
            if not conn.execute(
                "SELECT 1 FROM devices WHERE owner_id=? AND id=?", (owner, device_id)
            ).fetchone():
                raise HTTPException(404, "Device not found")
            rows = conn.execute("""
                SELECT id,capability,scope_json,enabled,approval_required,expires_at,created_at,updated_at
                FROM automation_permissions WHERE owner_id=? AND device_record_id=?
                ORDER BY capability
            """, (owner, device_id)).fetchall()
        return [{
            **dict(row), "scope": json.loads(row["scope_json"]),
            "enabled": bool(row["enabled"]),
            "approval_required": bool(row["approval_required"]),
        } for row in rows]

    def authorize(self, owner, device_id, action, parameters):
        normalized, capability, approval_required = validate_parameters(action, parameters)
        with self.database().read() as conn:
            row = conn.execute("""
                SELECT scope_json,approval_required FROM automation_permissions
                WHERE owner_id=? AND device_record_id=? AND capability=? AND enabled=1
                  AND (expires_at IS NULL OR expires_at>unixepoch())
            """, (owner, device_id, capability)).fetchone()
        if not row:
            raise HTTPException(403, "This device has not been granted the required capability")
        scope = json.loads(row["scope_json"])
        if action in {"browser_open", "browser_new_tab"}:
            host = urlsplit(normalized["url"]).hostname.lower().rstrip(".")
            if not any(host == allowed or host.endswith("." + allowed)
                       for allowed in scope.get("hosts", [])):
                raise HTTPException(403, "Website is not in the device's approved host list")
        return (
            normalized, capability,
            bool(row["approval_required"] or approval_required), scope,
        )

    def create_command(self, *, owner, device_id, action, parameters, workflow_id=None,
                       task_id=None, approval_reference=None, requires_approval=False,
                       lifetime=60, permission_scope=None):
        if type(lifetime) is not int or not 1 <= lifetime <= MAX_COMMAND_SECONDS:
            raise HTTPException(422, "Invalid command lifetime")
        normalized, capability, policy_approval = validate_parameters(action, parameters)
        requires_approval = bool(requires_approval or policy_approval)
        if requires_approval and not approval_reference:
            raise HTTPException(422, "Sensitive computer actions require an approval reference")
        if approval_reference and not requires_approval:
            requires_approval = True
        required_permissions = [capability]
        permission_scope = permission_scope or {}
        if action in {"browser_open", "browser_new_tab"}:
            host = urlsplit(normalized["url"]).hostname.lower().rstrip(".")
            allowed_hosts = permission_scope.get("hosts", [])
            match = next((
                allowed for allowed in allowed_hosts
                if host == allowed or host.endswith("." + allowed)
            ), None)
            if match is None:
                raise HTTPException(403, "Website is not in the device's approved host list")
            required_permissions.append("browser.host:" + match)
        required_permissions.sort()
        command_id = str(uuid.uuid4())
        expires_at = int(time.time()) + lifetime
        state = "awaiting_approval" if requires_approval else "approved"
        envelope = make_envelope(
            command_id=command_id, owner_id=owner, device_record_id=device_id,
            workflow_id=workflow_id, task_id=task_id, action=action,
            parameters=normalized, expires_at=expires_at,
            required_permissions=required_permissions, approval_reference=approval_reference,
            execution_status=state,
        )
        with self.database().transaction() as conn:
            conn.execute("""
                INSERT INTO computer_commands(
                    id,owner_id,device_record_id,workflow_id,task_id,action,parameters_json,
                    payload_sha256,expires_at,required_permissions_json,approval_reference,state
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """, (command_id, owner, device_id, workflow_id, task_id, action,
                  json.dumps(normalized, separators=(",", ":"), ensure_ascii=False),
                  envelope["payload_sha256"], expires_at,
                  json.dumps(required_permissions), approval_reference, state))
            conn.execute("""
                INSERT INTO computer_command_events(owner_id,command_id,event,detail)
                VALUES(?,?,?,?)
            """, (owner, command_id, "created", action))
            conn.execute("""
                INSERT INTO automation_audit_events(owner_id,device_record_id,command_id,event,detail)
                VALUES(?,?,?,'command.created',?)
            """, (owner, device_id, command_id, action))
        return envelope, state

    def transition(self, owner, command_id, new_state, *, progress=None,
                   result=None, detail=""):
        allowed = {
            "approved", "dispatched", "acknowledged", "executing", "completed",
            "failed", "cancelled", "uncertain", "expired",
        }
        if new_state not in allowed or not isinstance(detail, str) or len(detail) > 300:
            raise ValueError("Invalid command update")
        with self.database().transaction() as conn:
            row = conn.execute(
                "SELECT state FROM computer_commands WHERE owner_id=? AND id=?",
                (owner, command_id),
            ).fetchone()
            if not row:
                raise HTTPException(404, "Command not found")
            if row["state"] == new_state:
                return
            fields, values = ["state=?", "updated_at=unixepoch()"], [new_state]
            if progress is not None:
                if type(progress) is not int or not 0 <= progress <= 100:
                    raise ValueError("Invalid progress")
                fields.append("progress=?")
                values.append(progress)
            if result is not None:
                packed = json.dumps(result, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
                if len(packed.encode()) > MAX_RESULT_BYTES:
                    raise ValueError("Command result exceeds its limit")
                fields.append("result_json=?")
                values.append(packed)
            if new_state in {"failed", "uncertain", "expired"}:
                fields.append("last_error=?")
                values.append((detail or new_state)[:200])
            values.extend((owner, command_id))
            try:
                changed = conn.execute(
                    f"UPDATE computer_commands SET {','.join(fields)} WHERE owner_id=? AND id=?",
                    values,
                ).rowcount
            except Exception as exc:
                if "Invalid computer command transition" in str(exc):
                    raise HTTPException(409, "Command state changed") from None
                raise
            if not changed:
                raise HTTPException(404, "Command not found")
            conn.execute("""
                INSERT INTO computer_command_events(owner_id,command_id,event,progress,detail)
                VALUES(?,?,?,?,?)
            """, (owner, command_id, new_state if new_state != "executing" else "progress",
                  progress, detail))
            conn.execute("""
                INSERT INTO automation_audit_events(owner_id,command_id,event,detail)
                VALUES(?,?,?,?)
            """, (owner, command_id, "command." + new_state, detail))

    def claim_dispatch(self, owner, command_id):
        """Atomically let only one request dispatch an approved command."""
        with self.database().transaction() as conn:
            changed = conn.execute("""
                UPDATE computer_commands SET state='dispatched',updated_at=unixepoch()
                WHERE owner_id=? AND id=? AND state='approved'
            """, (owner, command_id)).rowcount
            if changed != 1:
                raise HTTPException(409, "Computer command is no longer dispatchable")
            conn.execute("""
                INSERT INTO computer_command_events(owner_id,command_id,event,detail)
                VALUES(?,?,'dispatched','Sent to the paired Local Agent')
            """, (owner, command_id))
            conn.execute("""
                INSERT INTO automation_audit_events(owner_id,command_id,event,detail)
                VALUES(?,?,'command.dispatched','Sent to the paired Local Agent')
            """, (owner, command_id))

    def get_command(self, owner, command_id):
        with self.database().read() as conn:
            row = conn.execute("""
                SELECT id,device_record_id,workflow_id,task_id,action,parameters_json,
                    payload_sha256,expires_at,required_permissions_json,approval_reference,
                    state,progress,result_json,last_error,created_at,updated_at
                FROM computer_commands WHERE owner_id=? AND id=?
            """, (owner, command_id)).fetchone()
        if not row:
            raise HTTPException(404, "Command not found")
        item = dict(row)
        item["parameters"] = json.loads(item.pop("parameters_json"))
        item["required_permissions"] = json.loads(item.pop("required_permissions_json"))
        result_json = item.pop("result_json")
        item["result"] = json.loads(result_json) if result_json else None
        return item

    def list_commands(self, owner, *, device_id=None, limit=100):
        with self.database().read() as conn:
            rows = conn.execute("""
                SELECT id,device_record_id,workflow_id,task_id,action,state,progress,
                    result_json,last_error,created_at,updated_at
                FROM computer_commands WHERE owner_id=? AND (? IS NULL OR device_record_id=?)
                ORDER BY created_at DESC,id LIMIT ?
            """, (owner, device_id, device_id, max(1, min(200, int(limit))))).fetchall()
            events = {}
            ids = [row["id"] for row in rows]
            if ids:
                marks = ",".join("?" for _ in ids)
                for event in conn.execute(f"""
                    SELECT command_id,event,progress,detail,created_at
                    FROM computer_command_events WHERE owner_id=? AND command_id IN ({marks})
                    ORDER BY id
                """, (owner, *ids)):
                    events.setdefault(event["command_id"], []).append(dict(event))
        result = []
        for row in rows:
            item = dict(row)
            raw_result = item.pop("result_json")
            item["result"] = json.loads(raw_result) if raw_result else None
            item["events"] = events.get(row["id"], [])
            result.append(item)
        return result

    def events(self, owner, *, device_id=None, limit=200):
        with self.database().read() as conn:
            rows = conn.execute("""
                SELECT id,device_record_id,command_id,event,detail,created_at
                FROM automation_audit_events WHERE owner_id=?
                    AND (? IS NULL OR device_record_id=?)
                ORDER BY id DESC LIMIT ?
            """, (owner, device_id, device_id, max(1, min(500, int(limit))))).fetchall()
        return [dict(row) for row in rows]
