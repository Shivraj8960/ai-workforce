"""Cross-platform desktop environment detection for NEX AI."""

import getpass
import importlib.util
import os
import platform
import shutil
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class DesktopInfo:
    os_name: str
    os_version: str
    architecture: str
    username: str
    desktop_environment: str
    display_server: str
    display_available: bool
    capabilities: dict


def detect_desktop() -> DesktopInfo:
    system = platform.system()

    if system == "Windows":
        os_name = "windows"
    elif system == "Darwin":
        os_name = "macos"
    elif system == "Linux":
        os_name = "linux"
    else:
        os_name = "unknown"

    session = os.environ.get("XDG_SESSION_TYPE", "").lower()

    if system == "Windows":
        display_server = "windows"
    elif system == "Darwin":
        display_server = "quartz"
    else:
        display_server = session or (
            "wayland" if os.environ.get("WAYLAND_DISPLAY")
            else "x11" if os.environ.get("DISPLAY")
            else "unknown"
        )

    desktop = (
        os.environ.get("XDG_CURRENT_DESKTOP")
        or os.environ.get("DESKTOP_SESSION")
        or ("Aqua" if system == "Darwin" else "Windows" if system == "Windows" else "unknown")
    )

    capabilities = {
        "screen_capture_module": importlib.util.find_spec(
            "computer_agent.runtime.screen_capture"
        ) is not None,
        "dbus_next": importlib.util.find_spec("dbus_next") is not None,
        "pyautogui_installed": importlib.util.find_spec("pyautogui") is not None,
        "pynput_installed": importlib.util.find_spec("pynput") is not None,
        "pillow_installed": importlib.util.find_spec("PIL") is not None,
        "websockets_installed": importlib.util.find_spec("websockets") is not None,
        "psutil_installed": importlib.util.find_spec("psutil") is not None,
        "application_launcher_available": shutil.which("xdg-open") is not None
        if system == "Linux"
        else True if system in ("Windows", "Darwin") else False,
    }

    return DesktopInfo(
        os_name=os_name,
        os_version=platform.version(),
        architecture=platform.machine(),
        username=getpass.getuser(),
        desktop_environment=desktop,
        display_server=display_server,
        display_available=bool(
            os.environ.get("DISPLAY")
            or os.environ.get("WAYLAND_DISPLAY")
            or system in ("Windows", "Darwin")
        ),
        capabilities=capabilities,
    )


def get_desktop_info() -> dict:
    """Return serializable desktop environment information."""
    return asdict(detect_desktop())
