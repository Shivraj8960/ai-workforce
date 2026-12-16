"""Opt-in desktop access through the active X11/XWayland session only."""

import base64
import ast
import os
import re
import shutil
import subprocess


MAX_SCREENSHOT_BYTES = 28 * 1024
_ACTIONS = {
    "capture_screen", "get_active_window", "mouse_move", "mouse_click",
    "scroll", "keyboard_type",
}
_INPUT_ACTIONS = {"mouse_move", "mouse_click", "scroll", "keyboard_type"}


def _run(arguments, *, timeout):
    try:
        return subprocess.run(
            arguments,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            close_fds=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None


class DesktopRuntime:
    """Small allowlisted X11 adapter; Wayland is never bypassed via shell tools."""

    def __init__(self, *, environ=None, which=shutil.which, runner=_run):
        self.environ = os.environ if environ is None else environ
        self.which = which
        self.runner = runner

    def _display_info(self):
        display = self.environ.get("DISPLAY", "")
        executable = self.which("xdpyinfo") if display else None
        if not display or not executable:
            return None
        result = self.runner([executable, "-display", display], timeout=2)
        if not result or result.returncode != 0:
            return None
        output = result.stdout.decode("utf-8", errors="replace")
        dimensions = re.search(r"dimensions:\s+([1-9][0-9]{0,4})x([1-9][0-9]{0,4})\s+pixels", output)
        width, height = (int(dimensions.group(1)), int(dimensions.group(2))) if dimensions else (None, None)
        session = self.environ.get("XDG_SESSION_TYPE", "").lower()
        wayland = bool(self.environ.get("WAYLAND_DISPLAY")) or session == "wayland"
        return {
            "width": width,
            "height": height,
            "display_server": "wayland+x11" if wayland else "x11",
        }

    def capabilities(self, execution_enabled=False):
        display = self._display_info() if execution_enabled else None
        import_screen = bool(display and self.which("import"))
        xprop = bool(display and self.which("xprop"))
        xdotool = bool(display and self.which("xdotool"))
        return {
            "screen_capture": import_screen,
            "active_window": xprop,
            "mouse_control": xdotool,
            "keyboard_control": xdotool,
            "scrolling": xdotool,
            "display_server": display["display_server"] if display else (
                "wayland" if self.environ.get("WAYLAND_DISPLAY") else
                "x11" if self.environ.get("DISPLAY") else "unknown"
            ),
            "desktop_dimensions": (
                {"width": display["width"], "height": display["height"]}
                if display and display["width"] and display["height"] else None
            ),
        }

    def execute(self, action, parameters):
        if action not in _ACTIONS:
            raise RuntimeError("This desktop action is not implemented.")
        available = self.capabilities(execution_enabled=True)
        feature = {
            "capture_screen": "screen_capture",
            "get_active_window": "active_window",
            "mouse_move": "mouse_control",
            "mouse_click": "mouse_control",
            "scroll": "scrolling",
            "keyboard_type": "keyboard_control",
        }[action]
        if not available[feature]:
            raise RuntimeError("This desktop capability is unavailable in the active X11 session.")
        if action == "capture_screen":
            return self._capture()
        if action == "get_active_window":
            return self._active_window()
        if action in _INPUT_ACTIONS:
            return self._input(action, parameters, available["desktop_dimensions"])
        raise RuntimeError("This desktop action is not implemented.")

    def _capture(self):
        executable = self.which("import")
        if not executable:
            raise RuntimeError("X11 screen capture is unavailable.")
        result = self.runner([
            executable, "-silent", "-window", "root",
            "-resize", "1024x768>", "-quality", "35",
            "-define", f"jpeg:extent={MAX_SCREENSHOT_BYTES}B", "jpeg:-",
        ], timeout=8)
        image = result.stdout if result else b""
        if (not result or result.returncode != 0 or not image.startswith(b"\xff\xd8")
                or len(image) > MAX_SCREENSHOT_BYTES):
            raise RuntimeError("X11 screen capture failed or exceeded its transfer limit.")
        return {
            "content_type": "image/jpeg",
            "capture_source": "x11",
            "image_base64": base64.b64encode(image).decode("ascii"),
        }

    def _active_window(self):
        executable = self.which("xprop")
        if not executable:
            raise RuntimeError("Active-window inspection is unavailable.")
        active = self.runner([executable, "-root", "_NET_ACTIVE_WINDOW"], timeout=3)
        output = active.stdout.decode("utf-8", errors="replace") if active else ""
        match = re.search(r"window id # (0x[0-9a-fA-F]+)", output)
        if not active or active.returncode != 0 or not match or match.group(1).lower() == "0x0":
            return {"active": False, "capture_source": "x11"}
        window_id = match.group(1)
        title_result = self.runner(
            [executable, "-id", window_id, "_NET_WM_NAME", "WM_NAME"], timeout=3,
        )
        title_output = title_result.stdout.decode("utf-8", errors="replace") if title_result else ""
        title = ""
        for line in title_output.splitlines():
            if not re.match(r"^(?:_NET_WM_NAME|WM_NAME)\(", line):
                continue
            value = re.search(r"=\s*(\".*\")\s*$", line)
            if value:
                try:
                    parsed = ast.literal_eval(value.group(1))
                    title = parsed if isinstance(parsed, str) else ""
                except (SyntaxError, ValueError):
                    title = ""
                break
        title = "".join(char for char in title if char.isprintable())[:500]
        return {"active": True, "window_id": window_id, "title": title, "capture_source": "x11"}

    def _input(self, action, parameters, dimensions):
        executable = self.which("xdotool")
        if not executable:
            raise RuntimeError("X11 input control is unavailable.")
        if action in {"mouse_move", "mouse_click"}:
            width = dimensions["width"] if dimensions else None
            height = dimensions["height"] if dimensions else None
            x, y = parameters["x"], parameters["y"]
            if width is None or height is None or x >= width or y >= height:
                raise RuntimeError("Pointer coordinates are outside the reported X11 display bounds.")
            command = [executable, "mousemove", "--sync", str(x), str(y)]
            if action == "mouse_click":
                button = {"left": "1", "middle": "2", "right": "3"}[parameters["button"]]
                command += ["click", "--repeat", str(parameters["clicks"]), button]
            result = self.runner(command, timeout=5)
            if not result or result.returncode != 0:
                raise RuntimeError("X11 pointer action failed.")
            return {"x": x, "y": y, "moved": True, "clicked": action == "mouse_click"}
        if action == "keyboard_type":
            result = self.runner([
                executable, "type", "--clearmodifiers", "--delay", "1",
                "--", parameters["text"],
            ], timeout=8)
            if not result or result.returncode != 0:
                raise RuntimeError("X11 keyboard input failed.")
            return {"characters_typed": len(parameters["text"])}
        if action == "scroll":
            delta_x, delta_y = parameters["delta_x"], parameters["delta_y"]
            for amount, positive_button, negative_button in (
                (delta_y, 5, 4), (delta_x, 7, 6),
            ):
                count = min(16, abs(amount) // 120)
                if count:
                    button = positive_button if amount > 0 else negative_button
                    result = self.runner([
                        executable, "click", "--repeat", str(count), str(button),
                    ], timeout=5)
                    if not result or result.returncode != 0:
                        raise RuntimeError("X11 scrolling failed.")
            return {"delta_x": delta_x, "delta_y": delta_y}
        raise RuntimeError("This desktop action is not implemented.")
