"""Bounded Local Agent command execution; no shell or personal-browser access."""

import asyncio
import importlib.util
import json
import logging
import platform
import shutil
import subprocess
import time
from pathlib import Path

from .browser_runtime import BrowserOperationError, BrowserRuntime
from .desktop_runtime import DesktopRuntime
from .file_store import FileOperationError, WorkspaceFiles
from .sign_ins import SignIns


APP_ALLOWLIST = {
    "firefox", "firefox-esr", "chromium", "chromium-browser", "google-chrome",
    "libreoffice", "gnome-calculator", "nautilus", "mousepad", "thunar",
}
MAX_RESULT_BYTES = 48 * 1024
MAX_COMMAND_SECONDS = 30
logger = logging.getLogger("nex.local_agent")


class CommandExecutor:
    def __init__(self, config, *, workspace_files=None, browser=None, desktop=None):
        self.config = config
        root = getattr(config, "workspace_directory", None)
        if root is None:
            root = Path.home() / ".local" / "state" / "nex-ai-agent" / "workspaces" / "unpaired"
        self.workspace_files = workspace_files or WorkspaceFiles(Path(root))
        self.browser = browser or BrowserRuntime(self.workspace_files, SignIns.for_workspace(root))
        self.desktop = desktop or DesktopRuntime()

    async def execute(self, command):
        if not getattr(self.config, "execution_enabled", False):
            return self._result(
                command, False,
                error="Execution is disabled on this Local Agent. Set NEX_AGENT_EXECUTION_ENABLED=1 to opt in.",
            )

        action = command["action"]
        parameters = command["parameters"]
        try:
            async with asyncio.timeout(MAX_COMMAND_SECONDS):
                data = await self._execute_action(action, parameters, command["required_permissions"])
            result = self._result(command, True, data=data)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            await self.close()
            result = self._result(command, False, error="Action exceeded the 30-second execution limit.")
        except (FileOperationError, BrowserOperationError, OSError, RuntimeError, ValueError) as exc:
            result = self._result(command, False, error=str(exc)[:500])
        except Exception:
            result = self._result(command, False, error="Local Agent action failed.")

        packed = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(packed.encode("utf-8")) > MAX_RESULT_BYTES:
            return self._result(command, False, error="Action result exceeds its size limit.")
        return result

    async def _execute_action(self, action, parameters, required_permissions):
        if action in {
            "browser_open", "browser_new_tab", "browser_read", "browser_screenshot",
            "browser_click", "browser_fill", "browser_select", "browser_submit",
            "browser_send_message", "browser_purchase", "browser_scroll",
            "browser_close_tab", "browser_upload", "browser_download",
        }:
            return await self.browser.execute(action, parameters, required_permissions)

        if action == "open_app":
            return await asyncio.to_thread(self._open_app, parameters["app"])

        if action == "file_list":
            return {"entries": self.workspace_files.list(parameters["path"])}
        if action == "file_read":
            return {"path": parameters["path"], "content": self.workspace_files.read(parameters["path"])}
        if action == "file_write":
            return self.workspace_files.write_new(parameters["path"], parameters["content"])
        if action == "file_copy":
            return self.workspace_files.copy(parameters["source"], parameters["destination"])
        if action == "file_move":
            return self.workspace_files.move(parameters["source"], parameters["destination"])
        if action == "file_delete":
            return self.workspace_files.delete_to_trash(parameters["path"])
        if action == "file_restore":
            return self.workspace_files.restore_from_trash(
                parameters["recovery_id"], parameters["destination"],
            )
        if action == "stop":
            await self.browser.close()
            return {"stopped": True}

        if action in {
            "capture_screen", "get_active_window", "mouse_move", "mouse_click",
            "mouse_drag", "scroll", "keyboard_type", "keyboard_shortcut",
            "list_windows", "focus_window", "minimize_window",
            "maximize_window", "resize_window",
        }:
            execute_async = getattr(self.desktop, "execute_async", None)
            if execute_async is not None:
                return await execute_async(action, parameters)
            return await asyncio.to_thread(self.desktop.execute, action, parameters)
        raise RuntimeError("This Local Agent action is not implemented.")

    @staticmethod
    def _open_app(app):
        if platform.system() != "Linux" or app not in APP_ALLOWLIST:
            raise RuntimeError("Allowlisted application launch is unavailable on this platform.")
        if not DesktopRuntime().capabilities(execution_enabled=True)["application_launch"]:
            raise RuntimeError("Allowlisted application launch requires an active Linux desktop session.")
        executable = shutil.which(app)
        if not executable:
            raise RuntimeError(f"Allowlisted application is not installed: {app}")
        try:
            process = subprocess.Popen(
                [executable],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except OSError:
            raise RuntimeError("Allowlisted application launch failed.") from None
        time.sleep(0.1)
        if process.poll() is not None:
            raise RuntimeError("Allowlisted application exited before process-start verification.")
        return {
            "app": app,
            "pid": process.pid,
            "verified": "process_started",
            "visible_window_verified": False,
        }

    @staticmethod
    def _result(command, success, *, data=None, error=None):
        return {
            "type": "command_result",
            "command_id": command["command_id"],
            "action": command["action"],
            "success": bool(success),
            "result": data or {},
            "error": error,
        }

    async def close(self):
        try:
            cancel_active = getattr(self.desktop, "cancel_active", None)
            if cancel_active is not None:
                cancel_active()
        finally:
            await self.browser.close()


def local_capabilities(execution_enabled=False):
    is_linux = platform.system() == "Linux"
    desktop = DesktopRuntime().capabilities(execution_enabled=execution_enabled and is_linux)
    browser_installed = False
    if execution_enabled and is_linux and importlib.util.find_spec("playwright") is not None:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as runtime:
                browser_installed = Path(runtime.chromium.executable_path).is_file()
        except Exception as exc:
            logger.warning("The browser could not be looked up: %s", type(exc).__name__)
    return {
        "features": {
            "application_launch": bool(execution_enabled and is_linux and any(
                shutil.which(app) for app in APP_ALLOWLIST
            ) and desktop["application_launch"]),
            "browser_automation": bool(execution_enabled and is_linux and browser_installed),
            "browser_sign_ins": bool(execution_enabled and is_linux and browser_installed),
            "file_operations": bool(execution_enabled and is_linux),
            "screen_capture": bool(execution_enabled and is_linux and desktop["screen_capture"]),
            "mouse_control": bool(execution_enabled and is_linux and desktop["mouse_control"]),
            "keyboard_control": bool(execution_enabled and is_linux and desktop["keyboard_control"]),
            "scrolling": bool(execution_enabled and is_linux and desktop["scrolling"]),
            "active_window": bool(execution_enabled and is_linux and desktop["active_window"]),
            "window_enumeration": bool(
                execution_enabled and is_linux and desktop["window_enumeration"]
            ),
            "window_management": bool(
                execution_enabled and is_linux and desktop["window_management"]
            ),
            "keyboard_text": bool(
                execution_enabled and is_linux and desktop["keyboard_text"]
            ),
        },
        "display_server": desktop["display_server"],
        "desktop_dimensions": desktop["desktop_dimensions"],
        "coordinate_space": desktop["coordinate_space"],
        "display_scale": desktop["display_scale"],
        "portal_consent_required": desktop["portal_consent_required"],
        "browser_profile": "ephemeral-isolated",
        "browser_install_required": bool(
            execution_enabled and is_linux and not browser_installed
        ),
        "execution_enabled": bool(execution_enabled),
    }
