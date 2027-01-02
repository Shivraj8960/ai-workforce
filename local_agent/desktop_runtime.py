"""Permission-bound Linux desktop access for the Local Agent. Windows: windows_desktop.py.

Wayland is handled only through XDG Desktop Portals. X11 commands are used
only in an X11 session, never against the compatibility display of a
Wayland/XWayland session.
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from io import BytesIO
import os
import platform
import re
import signal
import shutil
import subprocess
import threading
import time

from PIL import Image, UnidentifiedImageError


MAX_SCREENSHOT_BYTES = 28 * 1024
MAX_SOURCE_IMAGE_BYTES = 25 * 1024 * 1024
_ACTIONS = {
    "capture_screen", "get_active_window", "list_windows",
    "mouse_move", "mouse_click", "mouse_drag", "scroll",
    "keyboard_type", "keyboard_shortcut", "focus_window",
    "minimize_window", "maximize_window", "resize_window",
}
_INPUT_ACTIONS = {
    "mouse_move", "mouse_click", "mouse_drag", "scroll",
    "keyboard_type", "keyboard_shortcut",
}
_WINDOW_ACTIONS = {
    "list_windows", "focus_window", "minimize_window",
    "maximize_window", "resize_window",
}
_WINDOW_ID = re.compile(r"0x[0-9a-fA-F]{1,16}\Z")
_SENSITIVE_CONTROL = re.compile(
    r"(?:password|passphrase|secret|credential|api[\s_-]*key|access[\s_-]*token|"
    r"recovery[\s_-]*code|verification[\s_-]*code|one[\s_-]*time[\s_-]*code|"
    r"\b(?:code|pin|otp|mfa|2fa)\b|authentication|authorization|"
    r"\blogin\b|sign[\s_-]*in|security)",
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
_SHORTCUT_NAMES = {
    "CTRL": "ctrl", "SHIFT": "shift", "ALT": "alt",
    "TAB": "Tab", "ENTER": "Return", "ESC": "Escape",
    "SPACE": "space", "BACKSPACE": "BackSpace", "DELETE": "Delete",
    "HOME": "Home", "END": "End", "LEFT": "Left", "UP": "Up",
    "RIGHT": "Right", "DOWN": "Down", "PAGEUP": "Prior",
    "PAGEDOWN": "Next", "L": "l", "T": "t", "W": "w", "F": "f",
    "A": "a", "C": "c", "V": "v", "S": "s", "R": "r",
    "Z": "z", "Y": "y",
}


def _same_window(window_id):
    """xprop and wmctrl write the same window ID with and without leading zeros."""
    return f"0x{int(window_id, 16):08x}"


def _xprop_text(value):
    """The text of an xprop value. In the C locale xprop writes other bytes than ASCII as octal escapes."""
    data = re.sub(rb"\\([0-3][0-7]{2})", lambda match: bytes([int(match[1], 8)]), value.encode("utf-8"))
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def typing_parts(text):
    """At most 20 characters at once, and never past a tab or a new line: those can move the focus."""
    return re.findall(r"[^\t\n]{0,19}[\t\n]|[^\t\n]{1,20}", text)


class DesktopRuntime:
    """Small, bounded X11 adapter plus consent-gated Wayland portal support."""

    def __init__(self, *, environ=None, which=shutil.which, runner=None):
        self.environ = os.environ if environ is None else environ
        self.which = which
        self.runner = runner
        self._active_processes = set()
        self._process_lock = threading.Lock()
        self._action_generation = threading.local()
        self._generation = 0

    def _is_wayland(self):
        session = self.environ.get("XDG_SESSION_TYPE", "").lower()
        return bool(self.environ.get("WAYLAND_DISPLAY")) or session == "wayland"

    def _display_info(self):
        # Never route a Wayland action through XWayland. It is not the portal
        # permission boundary and cannot safely represent the full desktop.
        if self._is_wayland():
            return None
        display = self.environ.get("DISPLAY", "")
        executable = self.which("xdpyinfo") if display else None
        if not display or not executable:
            return None
        result = self._run([executable, "-display", display], timeout=2)
        if not result or result.returncode != 0:
            return None
        output = result.stdout.decode("utf-8", errors="replace")
        dimensions = re.search(
            r"dimensions:\s+([1-9][0-9]{0,4})x([1-9][0-9]{0,4})\s+pixels",
            output,
        )
        width, height = (
            (int(dimensions.group(1)), int(dimensions.group(2)))
            if dimensions else (None, None)
        )
        return {"width": width, "height": height}

    def capabilities(self, execution_enabled=False):
        if platform.system() != "Linux" or not execution_enabled:
            display_server = (
                "macos" if platform.system() == "Darwin"
                else "wayland" if self._is_wayland()
                else "x11" if self.environ.get("DISPLAY")
                else "unknown"
            )
            return self._capability_result(display_server)

        if self._is_wayland():
            try:
                from . import wayland_portal  # noqa: F401
                portal_available = True
            except ImportError:
                portal_available = False
            return self._capability_result(
                "wayland",
                portal=portal_available,
                consent_required=True,
                accessibility=self._accessibility_available(),
            )

        display = self._display_info()
        if display is None:
            return self._capability_result(
                "unknown", application_launch=False,
            )
        return self._capability_result(
            "x11",
            screen_capture=bool(self.which("import")),
            active_window=bool(self.which("xprop")),
            mouse_control=bool(self.which("xdotool")),
            keyboard_control=bool(self.which("xdotool")),
            keyboard_text=bool(
                self.which("xdotool") and self._accessibility_available()
            ),
            scrolling=bool(self.which("xdotool")),
            window_enumeration=bool(self.which("wmctrl")),
            window_management=bool(
                self.which("wmctrl") and self.which("xprop")
            ),
            desktop_dimensions=(
                {"width": display["width"], "height": display["height"]}
                if display["width"] and display["height"] else None
            ),
            coordinate_space="x11-root-window-pixels",
            display_scale=None,
        )

    @staticmethod
    def _capability_result(
        display_server,
        *,
        portal=False,
        consent_required=False,
        accessibility=False,
        application_launch=None,
        screen_capture=False,
        active_window=False,
        mouse_control=False,
        keyboard_control=False,
        keyboard_text=False,
        scrolling=False,
        window_enumeration=False,
        window_management=False,
        desktop_dimensions=None,
        coordinate_space=None,
        display_scale=None,
    ):
        if display_server == "wayland" and portal:
            screen_capture = True
            mouse_control = True
            keyboard_control = True
            scrolling = True
            keyboard_text = accessibility
            coordinate_space = "selected-monitor-logical-pixels"
        if application_launch is None:
            application_launch = display_server in {"x11", "wayland"}
        return {
            "screen_capture": screen_capture,
            "active_window": active_window,
            "mouse_control": mouse_control,
            "keyboard_control": keyboard_control,
            "keyboard_text": keyboard_text,
            "scrolling": scrolling,
            "window_enumeration": window_enumeration,
            "window_management": window_management,
            "application_launch": application_launch,
            "display_server": display_server,
            "desktop_dimensions": desktop_dimensions,
            "coordinate_space": coordinate_space,
            "display_scale": display_scale,
            "portal_consent_required": consent_required,
        }

    def execute(self, action, parameters):
        """Synchronous X11 entry point retained for isolated adapter tests."""
        if action not in _ACTIONS:
            raise RuntimeError("This desktop action is not implemented.")
        if self._is_wayland():
            raise RuntimeError(
                "Wayland desktop actions must use the consent-based portal."
            )
        generation = self._generation
        previous = getattr(self._action_generation, "value", None)
        self._action_generation.value = generation
        try:
            return self._execute_here(action, parameters)
        finally:
            if previous is None:
                del self._action_generation.value
            else:
                self._action_generation.value = previous

    async def execute_async(self, action, parameters):
        if action not in _ACTIONS:
            raise RuntimeError("This desktop action is not implemented.")
        if not self._is_wayland():
            return await asyncio.to_thread(self.execute, action, parameters)

        capabilities = self.capabilities(execution_enabled=True)
        feature = self._feature_for(action)
        if not capabilities.get(feature, False):
            raise RuntimeError(
                "This Wayland capability is unavailable; no compositor bypass was attempted."
            )
        if action == "capture_screen":
            from .wayland_portal import capture_screen
            raw = await capture_screen()
            return await asyncio.to_thread(
                self._encode_screenshot,
                raw,
                capture_source="wayland-portal",
                coordinate_space="wayland-screenshot-pixels",
            )
        if action in _WINDOW_ACTIONS or action == "get_active_window":
            raise RuntimeError(
                "The XDG Desktop Portal does not expose Wayland window enumeration or management."
            )
        if action not in _INPUT_ACTIONS:
            raise RuntimeError("This Wayland desktop action is not implemented.")
        from .wayland_portal import WaylandPortal
        portal = WaylandPortal()
        return await portal.execute(
            action,
            parameters,
            text_input_allowed=self._typing_gate(),
        )

    @staticmethod
    def _feature_for(action):
        if action == "capture_screen":
            return "screen_capture"
        if action == "get_active_window":
            return "active_window"
        if action == "list_windows":
            return "window_enumeration"
        if action in {"focus_window", "minimize_window", "maximize_window", "resize_window"}:
            return "window_management"
        if action == "scroll":
            return "scrolling"
        if action == "keyboard_type":
            return "keyboard_text"
        if action == "keyboard_shortcut":
            return "keyboard_control"
        if action in {"mouse_move", "mouse_click", "mouse_drag"}:
            return "mouse_control"
        return "unknown"

    def _execute_here(self, action, parameters):
        available = self.capabilities(execution_enabled=True)
        feature = self._feature_for(action)
        if not available.get(feature, False):
            raise RuntimeError("This desktop capability is unavailable in the active X11 session.")
        if action == "capture_screen":
            return self._capture(available["desktop_dimensions"])
        if action == "get_active_window":
            return self._active_window()
        if action == "list_windows":
            return {"windows": self._list_windows()}
        if action in _INPUT_ACTIONS:
            return self._input(action, parameters, available["desktop_dimensions"])
        if action in _WINDOW_ACTIONS:
            return self._manage_window(action, parameters)
        raise RuntimeError("This desktop action is not implemented.")

    def _capture(self, dimensions):
        executable = self.which("import")
        if not executable:
            raise RuntimeError("X11 screen capture is unavailable.")
        result = self._run([
            executable, "-silent", "-window", "root",
            "-resize", "1024x768>", "-quality", "35",
            "-define", f"jpeg:extent={MAX_SCREENSHOT_BYTES}B", "jpeg:-",
        ], timeout=8)
        image = result.stdout if result else b""
        if not result or result.returncode != 0:
            raise RuntimeError("X11 screen capture failed.")
        return self._encode_screenshot(
            image,
            capture_source="x11",
            coordinate_space="x11-root-window-pixels",
            desktop_dimensions=dimensions,
        )

    @staticmethod
    def _encode_screenshot(
        data,
        *,
        capture_source,
        coordinate_space,
        desktop_dimensions=None,
    ):
        if not isinstance(data, bytes) or not 1 <= len(data) <= MAX_SOURCE_IMAGE_BYTES:
            raise RuntimeError("Screen capture exceeded its source-image limit.")
        try:
            with Image.open(BytesIO(data)) as source:
                if source.format not in {"JPEG", "PNG", "WEBP"}:
                    raise RuntimeError("Unsupported screenshot format.")
                width, height = source.size
                if (not 1 <= width <= 8192 or not 1 <= height <= 8192
                        or width * height > 24_000_000):
                    raise RuntimeError("Screenshot dimensions exceed their limit.")
                image = source.convert("RGB")
                image.thumbnail((1024, 768), Image.Resampling.LANCZOS)
                encoded = None
                # A screen full of detail does not fit at this size, so it gets smaller instead of failing.
                for size, quality in (
                        *((image.size, quality) for quality in (35, 30, 25, 20)),
                        ((768, 576), 25), ((640, 480), 25), ((512, 384), 20)):
                    image.thumbnail(size, Image.Resampling.LANCZOS)
                    output = BytesIO()
                    image.save(output, format="JPEG", quality=quality, optimize=True)
                    if output.tell() <= MAX_SCREENSHOT_BYTES:
                        encoded = output.getvalue()
                        break
                if encoded is None:
                    raise RuntimeError("Screenshot could not be reduced to its transfer limit.")
                image_width, image_height = image.size
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise RuntimeError("Screen capture returned an invalid image.") from exc

        scale_x = (
            round(image_width / desktop_dimensions["width"], 4)
            if desktop_dimensions and desktop_dimensions["width"] else None
        )
        scale_y = (
            round(image_height / desktop_dimensions["height"], 4)
            if desktop_dimensions and desktop_dimensions["height"] else None
        )
        return {
            "content_type": "image/jpeg",
            "capture_source": capture_source,
            "image_base64": base64.b64encode(encoded).decode("ascii"),
            "width": width,
            "height": height,
            "image_width": image_width,
            "image_height": image_height,
            "image_to_coordinate_scale_x": scale_x,
            "image_to_coordinate_scale_y": scale_y,
            "display_scale": None,
            "coordinate_space": coordinate_space,
        }

    def _active_window(self):
        executable = self.which("xprop")
        if not executable:
            raise RuntimeError("Active-window inspection is unavailable.")
        active = self._run([executable, "-root", "_NET_ACTIVE_WINDOW"], timeout=3)
        output = active.stdout.decode("utf-8", errors="replace") if active else ""
        match = re.search(r"window id # (0x[0-9a-fA-F]+)", output)
        if not active or active.returncode != 0 or not match or match.group(1).lower() == "0x0":
            return {"active": False, "capture_source": "x11"}
        window_id = _same_window(match.group(1))
        title_result = self._run(
            [executable, "-id", window_id, "_NET_WM_NAME", "WM_NAME"], timeout=3,
        )
        title_output = (
            title_result.stdout.decode("utf-8", errors="replace")
            if title_result else ""
        )
        title = ""
        for line in title_output.splitlines():
            if not re.match(r"^(?:_NET_WM_NAME|WM_NAME)\(", line):
                continue
            value = re.search(r'=\s*"(.*)"\s*$', line)
            if value:
                title = _xprop_text(value.group(1))
                break
        title = "".join(char for char in title if char.isprintable())[:500]
        return {
            "active": True, "window_id": window_id, "title": title,
            "capture_source": "x11",
        }

    def _list_windows(self):
        executable = self.which("wmctrl")
        if not executable:
            raise RuntimeError("X11 window enumeration is unavailable.")
        result = self._run([executable, "-lG"], timeout=3)
        if not result or result.returncode != 0:
            raise RuntimeError("X11 window enumeration failed.")
        active = (
            self._active_window().get("window_id")
            if self.which("xprop") else None
        )
        windows = []
        for line in result.stdout.decode("utf-8", errors="replace").splitlines():
            fields = line.split(None, 7)
            if len(fields) < 6 or not _WINDOW_ID.fullmatch(fields[0]):
                continue
            try:
                desktop, x, y, width, height = map(int, fields[1:6])
            except ValueError:
                continue
            if width <= 0 or height <= 0:
                continue
            window_id = _same_window(fields[0])
            windows.append({
                "window_id": window_id,
                "desktop": desktop,
                "x": x,
                "y": y,
                "width": width,
                "height": height,
                "active": window_id == active,
            })
            if len(windows) >= 100:
                break
        return windows

    def _manage_window(self, action, parameters):
        window_id = parameters.get("window_id")
        if not isinstance(window_id, str) or not _WINDOW_ID.fullmatch(window_id):
            raise RuntimeError("Invalid X11 window ID.")
        window_id = _same_window(window_id)
        if self._window(window_id) is None:
            raise RuntimeError("The selected X11 window is no longer available.")
        executable = self.which("wmctrl")
        if not executable:
            raise RuntimeError("X11 window management is unavailable.")

        if action == "focus_window":
            result = self._run([executable, "-ia", window_id], timeout=4)
            if not result or result.returncode != 0:
                raise RuntimeError("X11 could not focus the selected window.")
            if not self._eventually(lambda: self._active_window().get("window_id") == window_id):
                raise RuntimeError("The window manager did not verify window focus.")
            return {"window_id": window_id, "focused": True, "verified": True}

        if action in {"minimize_window", "maximize_window"}:
            state = (
                "hidden" if action == "minimize_window"
                else "maximized_vert,maximized_horz"
            )
            result = self._run([
                executable, "-ir", window_id, "-b", f"add,{state}",
            ], timeout=4)
            if not result or result.returncode != 0:
                raise RuntimeError("The X11 window state change failed.")
            expected = (
                {"_NET_WM_STATE_HIDDEN"}
                if action == "minimize_window"
                else {"_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ"}
            )
            if not self._eventually(lambda: expected <= self._window_state(window_id)):
                raise RuntimeError("The window manager did not verify the requested state.")
            return {
                "window_id": window_id,
                "minimized": action == "minimize_window",
                "maximized": action == "maximize_window",
                "verified": True,
            }

        if action == "resize_window":
            width, height = parameters["width"], parameters["height"]
            before = self._window(window_id)
            maximized = {"_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ"}
            if maximized & self._window_state(window_id):
                # A window manager ignores a new size while the window is maximized.
                self._run([
                    executable, "-ir", window_id, "-b", "remove,maximized_vert,maximized_horz",
                ], timeout=4)
                if not self._eventually(lambda: not maximized & self._window_state(window_id)):
                    raise RuntimeError("The X11 window could not leave its maximized state.")
                before = self._window(window_id) or before
            result = self._run([
                executable, "-ir", window_id, "-e",
                f"0,-1,-1,{width},{height}",
            ], timeout=4)
            if not result or result.returncode != 0:
                raise RuntimeError("The X11 window resize failed.")

            def size():
                window = self._window(window_id)
                return window and (window["width"], window["height"])

            exact = self._eventually(lambda: size() == (width, height))
            actual = size()
            # Terminals, for example, only take sizes that fit whole characters.
            if not actual or not exact and (
                    actual == (before["width"], before["height"])
                    or abs(actual[0] - width) > 32 or abs(actual[1] - height) > 32):
                raise RuntimeError("The window manager did not verify the requested size.")
            return {
                "window_id": window_id, "width": actual[0], "height": actual[1],
                "verified": True, "exact": exact,
            }
        raise RuntimeError("This X11 window action is not implemented.")

    def _window(self, window_id):
        return next((window for window in self._list_windows() if window["window_id"] == window_id), None)

    def _eventually(self, check, seconds=1.0):
        """A window manager answers a request a moment later."""
        deadline = time.monotonic() + seconds
        while not check():
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
            self._require_generation()
        return True

    def _window_state(self, window_id):
        executable = self.which("xprop")
        if not executable:
            raise RuntimeError("X11 window-state verification is unavailable.")
        result = self._run(
            [executable, "-id", window_id, "_NET_WM_STATE"], timeout=3,
        )
        if not result or result.returncode != 0:
            raise RuntimeError("X11 window-state verification failed.")
        return set(re.findall(
            r"_NET_WM_STATE_[A-Z_]+",
            result.stdout.decode("utf-8", errors="replace"),
        ))

    def _input(self, action, parameters, dimensions):
        executable = self.which("xdotool")
        if not executable:
            raise RuntimeError("X11 input control is unavailable.")
        width = dimensions["width"] if dimensions else None
        height = dimensions["height"] if dimensions else None

        if action in {"mouse_move", "mouse_click"}:
            x, y = parameters["x"], parameters["y"]
            self._check_bounds(x, y, width, height)
            # Checked before the click, so a click never lands somewhere else. xdotool's own
            # --sync waits for a movement and hangs when the pointer is there already.
            self._move_pointer(executable, x, y)
            if action == "mouse_click":
                button = {"left": "1", "middle": "2", "right": "3"}[parameters["button"]]
                try:
                    clicked = self._run([
                        executable, "click", "--repeat", str(parameters["clicks"]), button,
                    ], timeout=4)
                    if not clicked or clicked.returncode != 0:
                        raise RuntimeError("X11 pointer click failed.")
                finally:
                    released = self._run(
                        [executable, "mouseup", button], timeout=3, cleanup=True,
                    )
                    if not released or released.returncode != 0:
                        raise RuntimeError("X11 pointer button release could not be verified.")
            self._require_generation()
            return {
                "x": x, "y": y, "moved": True,
                "clicked": action == "mouse_click",
                "clicks": parameters.get("clicks", 0),
                "capture_source": "x11",
                "verification": (
                    "pointer_position_and_click_dispatched_with_button_release"
                    if action == "mouse_click" else "pointer_position"
                ),
                "coordinate_space": "x11-root-window-pixels",
            }

        if action == "mouse_drag":
            x1, y1 = parameters["from_x"], parameters["from_y"]
            x2, y2 = parameters["to_x"], parameters["to_y"]
            self._check_bounds(x1, y1, width, height)
            self._check_bounds(x2, y2, width, height)
            self._require_generation()
            self._move_pointer(executable, x1, y1)
            try:
                down = self._run([executable, "mousedown", "1"], timeout=3)
                if not down or down.returncode != 0:
                    raise RuntimeError("X11 drag could not press its pointer button.")
                duration = parameters["duration_ms"] / 1000
                # Many small movements: programs recognise a drag only by them.
                points = max(2, min(60, round(duration / 0.02)))
                path = []
                for point in range(1, points + 1):
                    path += [
                        "mousemove", str(round(x1 + (x2 - x1) * point / points)),
                        str(round(y1 + (y2 - y1) * point / points)),
                        "sleep", f"{duration / points:.3f}",
                    ]
                move = self._run([executable, *path], timeout=duration + 5)
                if not move or move.returncode != 0:
                    raise RuntimeError("X11 drag movement failed.")
                self._verify_pointer(executable, x2, y2)
            finally:
                released = self._run(
                    [executable, "mouseup", "1"], timeout=3, cleanup=True,
                )
                if not released or released.returncode != 0:
                    raise RuntimeError("X11 drag release could not be verified.")
            return {
                "from_x": x1, "from_y": y1, "to_x": x2, "to_y": y2,
                "dragged": True, "capture_source": "x11",
                "verification": "pointer_position_and_button_release",
            }

        if action == "keyboard_type":
            return self._type(parameters["text"], "x11")

        if action == "keyboard_shortcut":
            keys = parameters["keys"]
            if not self._valid_shortcut(keys):
                raise RuntimeError("Keyboard shortcut is not allowlisted.")
            key_names = [_SHORTCUT_NAMES[key] for key in keys]
            pressed = []
            try:
                for key in key_names:
                    self._require_generation()
                    pressed.append(key)
                    result = self._run([executable, "keydown", key], timeout=3)
                    if not result or result.returncode != 0:
                        raise RuntimeError("X11 shortcut key press failed.")
                return {
                    "keys": keys, "sent": True, "capture_source": "x11",
                    "verification": "key_press_dispatched",
                }
            finally:
                release_failed = False
                for key in reversed(pressed):
                    released = self._run(
                        [executable, "keyup", key], timeout=3, cleanup=True,
                    )
                    if not released or released.returncode != 0:
                        release_failed = True
                if release_failed:
                    raise RuntimeError("X11 shortcut key release could not be verified.")

        if action == "scroll":
            delta_x, delta_y = parameters["delta_x"], parameters["delta_y"]
            if any(type(value) is not int or not -2000 <= value <= 2000
                   for value in (delta_x, delta_y)):
                raise RuntimeError("Scroll delta is outside its permitted range.")
            for amount, positive_button, negative_button in (
                (delta_y, 5, 4), (delta_x, 7, 6),
            ):
                # One turn of the wheel is the smallest movement there is.
                count = min(16, max(1, abs(amount) // 120)) if amount else 0
                if count:
                    button = positive_button if amount > 0 else negative_button
                    result = self._run([
                        executable, "click", "--repeat", str(count), str(button),
                    ], timeout=4)
                    if not result or result.returncode != 0:
                        raise RuntimeError("X11 scrolling failed.")
            return {
                "delta_x": delta_x, "delta_y": delta_y,
                "scrolled": True, "capture_source": "x11",
                "verification": "event_dispatched",
            }
        raise RuntimeError("This X11 input action is not implemented.")

    def _type(self, text, capture_source):
        if not isinstance(text, str) or not 1 <= len(text) <= 500:
            raise RuntimeError("Keyboard text is outside its permitted range.")
        if _SENSITIVE_CONTROL.search(text):
            raise RuntimeError("Text resembling credentials or recovery codes is blocked.")
        field = self._focused_field()
        allowed = self._typing_gate(field)
        if field is None:
            raise RuntimeError(
                "Typing is blocked because the focused control could not be "
                "verified as a non-sensitive editable field."
            )
        # A letter that the keyboard layout lacks is mapped to a spare key first. Programs
        # need a moment for that, or they lose letters.
        delay = 12 if text.isascii() else 25
        typed = 0
        for part in typing_parts(text):
            # The person, or a click that arrives late, can move the focus at any time.
            if typed:
                time.sleep(0.05)
                if not allowed():
                    raise RuntimeError(
                        f"Typing stopped after {typed} characters because the focus moved to another control."
                    )
            self._type_part(part, delay)
            typed += len(part)
        return {
            "characters_typed": len(text), "capture_source": capture_source,
            "verification": "typed_into_verified_editable_control",
            # None: the program does not say what the field holds.
            "text_arrived": self._text_arrived(field, text),
        }

    def _type_part(self, part, delay):
        result = self._run([
            self.which("xdotool"), "type", "--clearmodifiers", "--delay", str(delay),
            "--", part,
        ], timeout=5)
        if not result or result.returncode != 0:
            raise RuntimeError("X11 keyboard input failed.")

    @staticmethod
    def _check_bounds(x, y, width, height):
        if (type(x) is not int or type(y) is not int or x < 0 or y < 0
                or width is None or height is None or x >= width or y >= height):
            raise RuntimeError("Pointer coordinates are outside the reported display bounds.")

    def _move_pointer(self, executable, x, y):
        moved = self._run([executable, "mousemove", str(x), str(y)], timeout=4)
        if not moved or moved.returncode != 0:
            raise RuntimeError("X11 pointer movement failed.")
        self._verify_pointer(executable, x, y)

    def _verify_pointer(self, executable, expected_x, expected_y):
        result = self._run([executable, "getmouselocation", "--shell"], timeout=3)
        output = result.stdout.decode("ascii", errors="replace") if result else ""
        values = {
            name: int(value)
            for name, value in re.findall(r"^(X|Y)=(-?[0-9]+)$", output, re.MULTILINE)
        }
        if (not result or result.returncode != 0
                or values.get("X") != expected_x or values.get("Y") != expected_y):
            raise RuntimeError("X11 did not verify the requested pointer position.")

    @classmethod
    def _valid_shortcut(cls, keys):
        return (
            isinstance(keys, list)
            and 1 <= len(keys) <= 3
            and all(isinstance(key, str) for key in keys)
            and tuple(keys) in _SHORTCUTS
        )

    @staticmethod
    def _atspi():
        """The accessibility interface of the desktop, from the system's own Python bindings."""
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
        return Atspi

    @classmethod
    def _accessibility_available(cls):
        try:
            cls._atspi()
            return True
        except (ImportError, ValueError):
            return False

    @classmethod
    def _focused_text_input_is_safe(cls):
        """Permit typing only into a focused, editable, non-sensitive control of the active window."""
        return cls._focused_field() is not None

    def _text_arrived(self, field, text):
        """Compare the field with the typed text. What the field holds never leaves this method."""
        def holds():
            content = self._field_text(field)
            return " ".join(text.split()) in " ".join(content.split())

        try:
            return self._eventually(holds)
        except Exception:
            self._require_generation()
            return None

    def _field_text(self, field):
        return self._atspi().Text.get_text(field, 0, -1)

    def _typing_gate(self, field=None):
        """A check that holds while the same safe field has the focus."""
        def allowed():
            nonlocal field
            now = self._focused_field()
            if field is None:
                field = now
            return now is not None and now == field
        return allowed

    @classmethod
    def _focused_field(cls):
        try:
            atspi = cls._atspi()
            states = atspi.StateType
            # Level 1 are programs and level 2 their windows. Only the active window gets the keys;
            # other windows may still remember a focused control of their own.
            pending, visited, editable = deque([(atspi.get_desktop(0), 0)]), 0, []
            while pending and visited < 2500:
                accessible, depth = pending.popleft()
                visited += 1
                try:
                    state = accessible.get_state_set()
                    if depth == 2 and not state.contains(states.ACTIVE):
                        continue
                    if depth > 2 and state.contains(states.FOCUSED):
                        # A password field has a role of its own, "password text".
                        role = str(accessible.get_role_name()).lower()
                        name = str(accessible.get_name() or "")
                        if _SENSITIVE_CONTROL.search(role) or _SENSITIVE_CONTROL.search(name):
                            return None
                        if (role in {"entry", "text", "editable text"}
                                and state.contains(states.EDITABLE)):
                            editable.append(accessible)
                    if depth < 24:
                        for index in range(min(max(0, accessible.get_child_count()), 200)):
                            try:
                                child = accessible.get_child_at_index(index)
                            except Exception:
                                continue
                            if child is not None:
                                pending.append((child, depth + 1))
                except Exception:
                    continue
            return editable[0] if len(editable) == 1 else None
        except Exception:
            return None

    def _run(self, arguments, *, timeout, cleanup=False):
        if self.runner is not None:
            if not cleanup:
                self._require_generation()
            try:
                return self.runner(arguments, timeout=timeout)
            except (OSError, subprocess.SubprocessError):
                return None

        generation = getattr(self._action_generation, "value", self._generation)
        if not cleanup and generation != self._generation:
            return None
        try:
            process = subprocess.Popen(
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
                # Window titles come in one known form. Typing needs the real locale.
                env={**os.environ, "LC_ALL": "C"} if os.path.basename(arguments[0]) == "xprop" else None,
            )
        except OSError:
            return None
        with self._process_lock:
            if not cleanup and generation != self._generation:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except OSError:
                    process.kill()
            self._active_processes.add(process)
        try:
            try:
                stdout, _ = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except OSError:
                    process.kill()
                try:
                    stdout, _ = process.communicate(timeout=0.25)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except OSError:
                        process.kill()
                    stdout, _ = process.communicate()
                return subprocess.CompletedProcess(arguments, -signal.SIGKILL, stdout)
            return subprocess.CompletedProcess(arguments, process.returncode, stdout)
        finally:
            with self._process_lock:
                self._active_processes.discard(process)

    def _require_generation(self):
        generation = getattr(self._action_generation, "value", self._generation)
        if generation != self._generation:
            raise RuntimeError("Desktop action was cancelled.")

    def cancel_active(self):
        """Stop in-flight X11 helper processes when a command is cancelled."""
        with self._process_lock:
            self._generation += 1
            processes = tuple(self._active_processes)
        for process in processes:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except OSError:
                try:
                    process.terminate()
                except OSError:
                    pass
