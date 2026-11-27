import json


MAX_MESSAGE_BYTES = 64 * 1024
ALLOWED_SERVER_MESSAGES = {
    "ping",
    "server_status",
    "device_revoked",
    "execute_command",
}


def parse_server_message(raw: str) -> dict:
    if not isinstance(raw, str):
        raise ValueError("Only text JSON messages are accepted")

    if len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ValueError("Message exceeds permitted size")

    try:
        message = json.loads(raw)
    except (json.JSONDecodeError, UnicodeError):
        raise ValueError("Invalid JSON message")

    if not isinstance(message, dict):
        raise ValueError("Message must be a JSON object")

    message_type = message.get("type")

    if message_type not in ALLOWED_SERVER_MESSAGES:
        raise ValueError("Unsupported server message type")

    if message_type == "execute_command":
        validate_execution_command(message)

    return message


def validate_execution_command(message: dict) -> dict:
    """Validate command structure without authorizing execution."""
    import uuid

    if not isinstance(message, dict):
        raise ValueError("Command must be an object")

    if set(message) != {
        "type", "command_id", "action", "payload"
    }:
        raise ValueError("Unexpected or missing command fields")

    if message["type"] != "execute_command":
        raise ValueError("Invalid command type")

    command_id = message["command_id"]

    if not isinstance(command_id, str):
        raise ValueError("Invalid command ID")

    try:
        parsed_id = uuid.UUID(command_id)
    except (ValueError, AttributeError):
        raise ValueError("Invalid command ID") from None

    if str(parsed_id) != command_id or parsed_id.version != 4:
        raise ValueError("Command ID must be a canonical UUIDv4")

    action = message["action"]
    payload = message["payload"]

    if action == "open_app":
        if (
            not isinstance(payload, dict)
            or set(payload) != {"app"}
            or not isinstance(payload["app"], str)
            or payload["app"] not in {
                "firefox",
                "firefox-esr",
                "chromium",
                "chromium-browser",
                "google-chrome",
                "libreoffice",
                "gnome-calculator",
                "nautilus",
                "mousepad",
                "thunar",
            }
        ):
            raise ValueError("Invalid application launch payload")

    elif action == "capture_screen":
        if not isinstance(payload, dict) or payload:
            raise ValueError("Screen capture payload must be empty")

    else:
        raise ValueError("Unsupported execution action")

    return message
