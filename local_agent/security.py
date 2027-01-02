import hashlib
import hmac
import ipaddress
import json
import re
import time
import uuid

from .sign_ins import inside, valid_site


MAX_MESSAGE_BYTES = 64 * 1024
ALLOWED_SERVER_MESSAGES = {
    "ping", "server_status", "device_revoked", "execute_command",
    "emergency_stop", "emergency_resume", "credential_rotated", "cancel_command",
}
V2_CAPABILITIES = {
    "capture_screen": "screen.capture", "get_active_window": "screen.observe",
    "list_windows": "screen.observe",
    "mouse_move": "desktop.pointer", "mouse_click": "desktop.pointer",
    "mouse_drag": "desktop.pointer", "scroll": "desktop.pointer",
    "keyboard_type": "desktop.keyboard", "keyboard_shortcut": "desktop.keyboard",
    "focus_window": "desktop.window", "minimize_window": "desktop.window",
    "maximize_window": "desktop.window", "resize_window": "desktop.window",
    "open_app": "desktop.launch", "browser_open": "browser.navigate",
    "browser_new_tab": "browser.navigate", "browser_read": "browser.read",
    "browser_screenshot": "browser.read", "browser_click": "browser.interact",
    "browser_fill": "browser.interact", "browser_select": "browser.interact",
    "browser_submit": "browser.submit", "browser_send_message": "browser.message",
    "browser_purchase": "browser.purchase", "browser_scroll": "browser.interact",
    "browser_close_tab": "browser.interact", "browser_upload": "file.upload",
    "browser_download": "file.download", "file_list": "file.read",
    "file_read": "file.read", "file_write": "file.write",
    "file_copy": "file.modify", "file_move": "file.modify",
    "file_delete": "file.delete", "file_restore": "file.restore",
    "stop": "emergency.stop",
}
V2_APPROVALS = {
    "mouse_move", "mouse_click", "mouse_drag", "scroll", "keyboard_type",
    "keyboard_shortcut", "focus_window", "minimize_window",
    "maximize_window", "resize_window", "open_app",
    "browser_click", "browser_fill", "browser_select", "browser_submit",
    "browser_send_message", "browser_purchase", "browser_scroll",
    "browser_close_tab", "browser_upload", "browser_download",
    "file_write", "file_copy", "file_move", "file_delete", "file_restore",
    "browser_open", "browser_new_tab",
}
_SAFE_APPS = {
    "firefox", "firefox-esr", "chromium", "chromium-browser", "google-chrome",
    "libreoffice", "gnome-calculator", "nautilus", "mousepad", "thunar",
}
_PARAMETERS = {
    "capture_screen": set(), "get_active_window": set(), "list_windows": set(),
    "mouse_move": {"x", "y"}, "mouse_click": {"x", "y", "button", "clicks"},
    "mouse_drag": {"from_x", "from_y", "to_x", "to_y", "duration_ms"},
    "scroll": {"delta_x", "delta_y"}, "keyboard_type": {"text"},
    "keyboard_shortcut": {"keys"},
    "focus_window": {"window_id"}, "minimize_window": {"window_id"},
    "maximize_window": {"window_id"},
    "resize_window": {"window_id", "width", "height"},
    "open_app": {"app"}, "browser_open": {"url", "session_id"},
    "browser_new_tab": {"session_id", "url"}, "browser_read": {"session_id", "mode"},
    "browser_screenshot": {"session_id"}, "browser_click": {"session_id", "selector"},
    "browser_fill": {"session_id", "selector", "value"},
    "browser_select": {"session_id", "selector", "value"},
    "browser_submit": {"session_id", "selector"},
    "browser_send_message": {"session_id", "selector", "value"},
    "browser_purchase": {"session_id", "selector"},
    "browser_scroll": {"session_id", "delta_y"},
    "browser_close_tab": {"session_id", "index"},
    "browser_upload": {"session_id", "selector", "path"},
    "browser_download": {"session_id", "selector", "path"},
    "file_list": {"path"}, "file_read": {"path"},
    "file_write": {"path", "content"},
    "file_copy": {"source", "destination"}, "file_move": {"source", "destination"},
    "file_delete": {"path"}, "file_restore": {"recovery_id", "destination"},
    "stop": set(),
}
_SENSITIVE_PARTS = {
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


def _no_duplicate_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON field")
        value[key] = item
    return value


def parse_server_message(raw: str) -> dict:
    if not isinstance(raw, str):
        raise ValueError("Only text JSON messages are accepted")
    try:
        encoded = raw.encode("utf-8")
    except UnicodeError:
        raise ValueError("Message is not valid UTF-8") from None
    if len(encoded) > MAX_MESSAGE_BYTES:
        raise ValueError("Message exceeds permitted size")
    try:
        message = json.loads(raw, object_pairs_hook=_no_duplicate_keys)
    except (json.JSONDecodeError, UnicodeError, ValueError):
        raise ValueError("Invalid JSON message") from None
    if not isinstance(message, dict):
        raise ValueError("Message must be a JSON object")
    message_type = message.get("type")
    if message_type not in ALLOWED_SERVER_MESSAGES:
        raise ValueError("Unsupported server message type")
    if message_type == "execute_command":
        validate_execution_command(message)
    elif message_type == "ping":
        if set(message) != {"type", "id"} or not isinstance(message["id"], str) or len(message["id"]) > 100:
            raise ValueError("Invalid heartbeat")
    elif message_type == "credential_rotated":
        if (set(message) != {"type", "device_token"}
                or not isinstance(message["device_token"], str)
                or len(message["device_token"].encode("utf-8")) < 32):
            raise ValueError("Invalid credential rotation")
    elif message_type == "emergency_stop":
        if (set(message) != {"type", "reason"} or not isinstance(message["reason"], str)
                or len(message["reason"]) > 200):
            raise ValueError("Invalid emergency stop")
    elif message_type == "emergency_resume":
        if set(message) != {"type"}:
            raise ValueError("Invalid emergency resume")
    elif message_type == "cancel_command":
        if set(message) != {"type", "command_id"}:
            raise ValueError("Invalid cancellation")
        try:
            parsed = uuid.UUID(message["command_id"])
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Invalid cancellation ID") from None
        if str(parsed) != message["command_id"] or parsed.version != 4:
            raise ValueError("Invalid cancellation ID")
    elif message_type == "device_revoked":
        if set(message) - {"type", "reason"} or not isinstance(message.get("reason", ""), str):
            raise ValueError("Invalid revocation message")
    elif message_type == "server_status":
        if len(message) > 8:
            raise ValueError("Invalid server status")
    return message


def _validate_v2_parameters(action, params):
    if (not isinstance(action, str) or action not in _PARAMETERS
            or not isinstance(params, dict)
            # Only opening a window can name a saved sign-in.
            or set(params) - ({"sign_in"} if action == "browser_open" else set()) != _PARAMETERS[action]):
        raise ValueError("Invalid action parameters")
    if action in {"mouse_move", "mouse_click"} and any(
        type(params[key]) is not int or not 0 <= params[key] <= 10000 for key in ("x", "y")
    ):
        raise ValueError("Invalid pointer coordinates")
    if action == "mouse_drag" and (
        any(type(params[key]) is not int or not 0 <= params[key] <= 10000
            for key in ("from_x", "from_y", "to_x", "to_y"))
        or type(params["duration_ms"]) is not int
        or not 0 <= params["duration_ms"] <= 2500
    ):
        raise ValueError("Invalid drag coordinates or duration")
    if action == "mouse_click" and (
        not isinstance(params["button"], str)
        or params["button"] not in {"left", "middle", "right"}
        or type(params["clicks"]) is not int or not 1 <= params["clicks"] <= 2
    ):
        raise ValueError("Invalid click")
    if action == "scroll" and any(
        type(params[key]) is not int or not -2000 <= params[key] <= 2000
        for key in ("delta_x", "delta_y")
    ):
        raise ValueError("Invalid scroll")
    if action == "browser_scroll" and (
        type(params["delta_y"]) is not int or abs(params["delta_y"]) > 2000
    ):
        raise ValueError("Invalid browser scroll")
    if action == "keyboard_type" and (
        not isinstance(params["text"], str) or not 1 <= len(params["text"]) <= 500
        or any(ord(ch) < 32 and ch not in "\n\t" for ch in params["text"])
        or _SENSITIVE_TEXT.search(params["text"])
    ):
        raise ValueError("Invalid keyboard input")
    if action == "keyboard_shortcut" and (
        not isinstance(params["keys"], list)
        or not 1 <= len(params["keys"]) <= 3
        or not all(isinstance(key, str) for key in params["keys"])
        or tuple(params["keys"]) not in _SHORTCUTS
    ):
        raise ValueError("Keyboard shortcut is not allowlisted")
    if action in {
        "focus_window", "minimize_window", "maximize_window", "resize_window",
    } and (
        not isinstance(params["window_id"], str)
        or not _WINDOW_ID.fullmatch(params["window_id"])
    ):
        raise ValueError("Invalid X11 window ID")
    if action == "resize_window" and any(
        type(params[key]) is not int or not 1 <= params[key] <= 10000
        for key in ("width", "height")
    ):
        raise ValueError("Invalid window dimensions")
    if action == "open_app" and (
        not isinstance(params["app"], str) or params["app"] not in _SAFE_APPS
    ):
        raise ValueError("Application is not allowlisted")
    if action in {"browser_open", "browser_new_tab"}:
        from urllib.parse import urlsplit
        if not isinstance(params["url"], str) or len(params["url"]) > 2048:
            raise ValueError("Unsafe browser URL")
        try:
            parsed = urlsplit(params["url"])
            port = parsed.port
        except ValueError:
            raise ValueError("Unsafe browser URL") from None
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.fragment
                or port not in {None, 80, 443}):
            raise ValueError("Unsafe browser URL")
        try:
            address = ipaddress.ip_address(parsed.hostname)
        except ValueError:
            address = None
        host = parsed.hostname.lower()
        if (host == "localhost" or host.endswith(".localhost")
                or (address is not None and not address.is_global)):
            raise ValueError("Private network URLs are blocked")
        if "sign_in" in params and (
            not valid_site(params["sign_in"]) or not inside(host.rstrip("."), params["sign_in"])
        ):
            raise ValueError("This sign-in does not belong to that page")
    if action.startswith("browser_") and (
        not isinstance(params.get("session_id"), str)
        or not re.fullmatch(r"[0-9a-f]{32}", params["session_id"])
    ):
        raise ValueError("Invalid browser session")
    if "selector" in params and (
        not isinstance(params["selector"], str)
        or not re.fullmatch(r"(?:css|text|role|label|placeholder|testid):.{1,500}", params["selector"])
    ):
        raise ValueError("Invalid typed selector")
    for key in ("value", "content"):
        if key in params and (
            not isinstance(params[key], str)
            or len(params[key].encode("utf-8")) > 12 * 1024
            or "\x00" in params[key]
        ):
            raise ValueError("Text parameter exceeds its limit")
    for key in ("path", "source", "destination"):
        if key not in params:
            continue
        value = params[key]
        if key == "path" and value == "." and action == "file_list":
            continue
        parts = value.split("/") if isinstance(value, str) else []
        if (not value or len(value) > 1024 or value.startswith("/") or "\\" in value
                or "\x00" in value or any(part in {"", ".", ".."} for part in parts)
                or any(part.lower() in _SENSITIVE_PARTS
                       or part.lower().startswith((".env", "id_rsa", "id_ed25519"))
                       for part in parts)):
            raise ValueError("Unsafe workspace path")
    if action == "browser_read" and (
        not isinstance(params["mode"], str)
        or params["mode"] not in {"text", "dom", "structured"}
    ):
        raise ValueError("Invalid browser read mode")
    if action == "browser_close_tab" and (
        type(params["index"]) is not int or not 0 <= params["index"] <= 20
    ):
        raise ValueError("Invalid tab index")
    if action == "file_restore" and (
        not isinstance(params["recovery_id"], str)
        or not re.fullmatch(r"[0-9a-f]{16}-[^/\\]{1,255}", params["recovery_id"])
    ):
        raise ValueError("Invalid file recovery ID")


def validate_execution_command(message: dict, *, customer_id=None, device_record_id=None, now=None) -> dict:
    """Validate legacy V1 envelopes and authenticated V2 command envelopes."""
    if not isinstance(message, dict):
        raise ValueError("Command must be an object")
    if set(message) == {"type", "command_id", "action", "payload"}:
        return _validate_v1(message)
    expected = {
        "type", "protocol_version", "command_id", "customer_id", "device_record_id",
        "workflow_id", "task_id", "action", "parameters", "expires_at",
        "required_permissions", "approval_reference", "execution_status", "payload_sha256",
    }
    if set(message) != expected or message["type"] != "execute_command" or message["protocol_version"] != 2:
        raise ValueError("Invalid V2 command fields")
    try:
        command_id = uuid.UUID(message["command_id"])
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid command ID") from None
    if str(command_id) != message["command_id"] or command_id.version != 4:
        raise ValueError("Command ID must be canonical UUIDv4")
    if customer_id is not None and message["customer_id"] != customer_id:
        raise ValueError("Customer binding mismatch")
    if device_record_id is not None and message["device_record_id"] != device_record_id:
        raise ValueError("Device binding mismatch")
    if not isinstance(message["customer_id"], str) or not 1 <= len(message["customer_id"]) <= 128:
        raise ValueError("Invalid customer binding")
    try:
        device_uuid = uuid.UUID(message["device_record_id"])
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid device binding") from None
    if str(device_uuid) != message["device_record_id"]:
        raise ValueError("Invalid device binding")
    if message["workflow_id"] is not None and (
        not isinstance(message["workflow_id"], str) or len(message["workflow_id"]) > 80
    ):
        raise ValueError("Invalid workflow binding")
    if message["task_id"] is not None and (
        not isinstance(message["task_id"], str)
        or not re.fullmatch(r"TASK-[A-Za-z0-9_-]{1,64}", message["task_id"])
    ):
        raise ValueError("Invalid task binding")
    if not isinstance(message["action"], str) or message["action"] not in _PARAMETERS:
        raise ValueError("Unsupported command action")
    now = int(time.time()) if now is None else now
    if (type(message["expires_at"]) is not int or not now < message["expires_at"] <= now + 120
            or message["execution_status"] != "dispatched"):
        raise ValueError("Expired or undispatched command")
    _validate_v2_parameters(message["action"], message["parameters"])
    required = message["required_permissions"]
    if (not isinstance(required, list)
            or not all(isinstance(item, str) and 1 <= len(item) <= 280 for item in required)
            or required != sorted(set(required))
            or V2_CAPABILITIES[message["action"]] not in required):
        raise ValueError("Permission set does not match command")
    host_scopes = [
        item[len("browser.host:"):] for item in required
        if item.startswith("browser.host:")
    ]
    if message["action"] in {"browser_open", "browser_new_tab"}:
        from urllib.parse import urlsplit
        host = urlsplit(message["parameters"]["url"]).hostname.lower().rstrip(".")
        if (len(host_scopes) != 1 or len(host_scopes[0]) > 253 or not re.fullmatch(
                r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*",
                host_scopes[0],
        ) or not (host == host_scopes[0] or host.endswith("." + host_scopes[0]))):
            raise ValueError("Browser navigation lacks an approved host scope")
    elif host_scopes:
        raise ValueError("Unexpected browser host scope")
    approval = message["approval_reference"]
    if set(required) != {V2_CAPABILITIES[message["action"]]} | {
        "browser.host:" + host for host in host_scopes
    }:
        raise ValueError("Command contains unexpected permission scopes")
    if message["action"] in V2_APPROVALS and (
        not isinstance(approval, str) or not 1 <= len(approval) <= 128
    ):
        raise ValueError("Approval reference required")
    if approval is not None and (not isinstance(approval, str) or len(approval) > 128):
        raise ValueError("Invalid approval reference")
    if not isinstance(message["payload_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", message["payload_sha256"]):
        raise ValueError("Invalid payload hash")
    unsigned = {
        key: value for key, value in message.items()
        if key not in {"payload_sha256", "execution_status"}
    }
    try:
        packed = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError):
        raise ValueError("Invalid command payload") from None
    actual = hashlib.sha256(packed.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(actual, message["payload_sha256"]):
        raise ValueError("Payload integrity check failed")
    return message


def _validate_v1(message):
    if set(message) != {"type", "command_id", "action", "payload"}:
        raise ValueError("Unexpected or missing command fields")
    if message["type"] != "execute_command":
        raise ValueError("Invalid command type")
    try:
        command_id = uuid.UUID(message["command_id"])
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid command ID") from None
    if str(command_id) != message["command_id"] or command_id.version != 4:
        raise ValueError("Command ID must be a canonical UUIDv4")
    action, payload = message["action"], message["payload"]
    if action == "open_app":
        if (not isinstance(payload, dict) or set(payload) != {"app"}
                or payload["app"] not in _SAFE_APPS):
            raise ValueError("Invalid application launch payload")
    elif action == "capture_screen":
        if not isinstance(payload, dict) or payload:
            raise ValueError("Screen capture payload must be empty")
    else:
        raise ValueError("Unsupported execution action")
    return message
