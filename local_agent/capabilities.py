import os
import platform
import shutil


def detect_capabilities() -> dict:
    system = platform.system().lower()

    if system == "darwin":
        os_name = "macos"
    elif system == "windows":
        os_name = "windows"
    elif system == "linux":
        os_name = "linux"
    else:
        os_name = "unknown"

    display_server = "unknown"

    if system == "linux":
        if os.getenv("WAYLAND_DISPLAY") or os.getenv("XDG_SESSION_TYPE", "").lower() == "wayland":
            display_server = "wayland"
        elif os.getenv("DISPLAY"):
            display_server = "x11"

    return {
        "os": os_name,
        "os_version": platform.release(),
        "architecture": platform.machine(),
        "display_server": display_server,
        "features": {
            "websocket": True,
            "heartbeat": True,
            "screen_capture": False,
            "mouse_control": False,
            "keyboard_control": False,
            "keyboard_text": False,
            "scrolling": False,
            "active_window": False,
            "window_enumeration": False,
            "window_management": False,
            "application_launch": False,
            "file_operations": False,
            "browser_sign_ins": False,
        },
        "installed_tools": {
            "xdg_open": bool(shutil.which("xdg-open"))
            if system == "linux" else False,
        },
    }
