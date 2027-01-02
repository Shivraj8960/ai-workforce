"""Desktop control for Windows, with the same actions, limits and checks as on Linux.

Only the main screen is used, in real pixels. Windows of programs with more rights than the Local
Agent, such as those started as administrator, are refused. Windows ignores input to them anyway,
without saying so.
"""

import ctypes
import time
from contextlib import contextmanager
from ctypes import wintypes
from io import BytesIO

from . import windows_fields
from .desktop_runtime import _SENSITIVE_CONTROL, _WINDOW_ID, DesktopRuntime, _same_window

SPACE = "windows-primary-monitor-pixels"
_KEYS = {
    "CTRL": 0x11, "SHIFT": 0x10, "ALT": 0x12, "TAB": 0x09, "ENTER": 0x0D, "ESC": 0x1B, "HOME": 0x24, "END": 0x23,
    "LEFT": 0x25, "UP": 0x26, "RIGHT": 0x27, "DOWN": 0x28, "PAGEUP": 0x21, "PAGEDOWN": 0x22,
}
_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28}  # Without the mark these are keys of the number pad.
_MODIFIERS = (0x10, 0x11, 0x12, 0x5B, 0x5C)
_MOUSE = {"left": (0x2, 0x4), "right": (0x8, 0x10), "middle": (0x20, 0x40)}  # Press, release.
_KEY_EXTENDED, _KEY_UP, _KEY_UNICODE = 0x1, 0x2, 0x4
_WHEEL, _WHEEL_SIDEWAYS = 0x800, 0x1000
_MINIMIZE, _MAXIMIZE, _RESTORE = 6, 3, 9
_SHELL = {"Progman", "WorkerW"}  # The desktop itself.


class _Mouse(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG), ("data", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_void_p)]


class _Key(ctypes.Structure):
    _fields_ = [("code", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_void_p)]


class _Event(ctypes.Union):
    _fields_ = [("mouse", _Mouse), ("key", _Key)]


class _Input(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("event", _Event)]


class _Placement(ctypes.Structure):
    _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT), ("show", wintypes.UINT),
                ("minimum", wintypes.POINT), ("maximum", wintypes.POINT), ("normal", wintypes.RECT)]


def _mouse(flags, data=0):
    return _Input(0, _Event(mouse=_Mouse(0, 0, data & 0xffffffff, flags, 0, None)))


class WindowsDesktop(DesktopRuntime):
    def __init__(self):
        super().__init__(environ={})
        self.user = user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.security = security = ctypes.WinDLL("advapi32", use_last_error=True)
        window, pointer = wintypes.HWND, ctypes.POINTER
        for function, arguments, result in (
            (user.GetForegroundWindow, [], window),
            (user.WindowFromPoint, [wintypes.POINT], window),
            (user.GetAncestor, [window, wintypes.UINT], window),
            (user.IsWindow, [window], wintypes.BOOL),
            (user.IsWindowVisible, [window], wintypes.BOOL),
            (user.IsIconic, [window], wintypes.BOOL),
            (user.IsZoomed, [window], wintypes.BOOL),
            (user.GetWindowRect, [window, pointer(wintypes.RECT)], wintypes.BOOL),
            (user.GetWindowPlacement, [window, pointer(_Placement)], wintypes.BOOL),
            (user.GetWindowLongW, [window, ctypes.c_int], wintypes.LONG),
            (user.GetClassNameW, [window, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            (user.GetWindowTextW, [window, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            (user.GetWindowThreadProcessId, [window, pointer(wintypes.DWORD)], wintypes.DWORD),
            (user.SetForegroundWindow, [window], wintypes.BOOL),
            (user.ShowWindowAsync, [window, ctypes.c_int], wintypes.BOOL),
            (user.SetWindowPos, [window, window, *[ctypes.c_int] * 4, wintypes.UINT], wintypes.BOOL),
            (user.SendInput, [wintypes.UINT, pointer(_Input), ctypes.c_int], wintypes.UINT),
            (user.GetAsyncKeyState, [ctypes.c_int], ctypes.c_short),
            (user.OpenInputDesktop, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            (user.CloseDesktop, [wintypes.HANDLE], wintypes.BOOL),
            (user.GetProcessWindowStation, [], wintypes.HANDLE),
            (user.GetUserObjectInformationW,
             [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL),
            (user.SetThreadDpiAwarenessContext, [ctypes.c_void_p], ctypes.c_void_p),
            (kernel.GetCurrentProcess, [], wintypes.HANDLE),
            (kernel.OpenProcess, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
            (kernel.CloseHandle, [wintypes.HANDLE], wintypes.BOOL),
            (security.OpenProcessToken, [wintypes.HANDLE, wintypes.DWORD, pointer(wintypes.HANDLE)], wintypes.BOOL),
            (security.GetTokenInformation,
             [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL),
            (security.GetSidSubAuthorityCount, [ctypes.c_void_p], pointer(ctypes.c_ubyte)),
            (security.GetSidSubAuthority, [ctypes.c_void_p, wintypes.DWORD], pointer(wintypes.DWORD)),
        ):
            function.argtypes, function.restype = arguments, result
        self._window_check = ctypes.WINFUNCTYPE(wintypes.BOOL, window, wintypes.LPARAM)
        user.EnumWindows.argtypes = [self._window_check, wintypes.LPARAM]
        self._cloaked = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
        self._cloaked.argtypes = [window, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]

    def _is_wayland(self):
        return False

    @contextmanager
    def _real_pixels(self):
        """Without this, Windows gives scaled positions on screens with large text."""
        # Version 2 came a little later than version 1. Both use real pixels.
        before = self.user.SetThreadDpiAwarenessContext(-4) or self.user.SetThreadDpiAwarenessContext(-3)
        if not before:
            raise RuntimeError("Windows did not switch to real screen pixels.")
        try:
            yield
        finally:
            self.user.SetThreadDpiAwarenessContext(before)

    def _has_desktop(self):
        """A service, or a session over SSH, has no desktop that a person can see."""
        name = ctypes.create_unicode_buffer(64)
        return bool(self.user.GetUserObjectInformationW(
            self.user.GetProcessWindowStation(), 2, name, ctypes.sizeof(name), None)) and name.value == "WinSta0"

    def capabilities(self, execution_enabled=False):
        if not execution_enabled or not self._has_desktop():
            return self._capability_result("windows", application_launch=False)
        with self._real_pixels():
            size = self._size()
        return self._capability_result(
            "windows", application_launch=True, screen_capture=True, active_window=True, mouse_control=True,
            keyboard_control=True, keyboard_text=windows_fields.available(), scrolling=True,
            window_enumeration=True, window_management=True, desktop_dimensions=size, coordinate_space=SPACE)

    def _size(self):
        return {"width": self.user.GetSystemMetrics(0), "height": self.user.GetSystemMetrics(1)}

    def _execute_here(self, action, parameters):
        if not self.capabilities(execution_enabled=True).get(self._feature_for(action)):
            raise RuntimeError("This desktop capability is unavailable in this Windows session.")
        desktop = self.user.OpenInputDesktop(0, False, 1)
        if not desktop:
            raise RuntimeError("The screen is locked, or Windows shows a question that only a person may answer.")
        self.user.CloseDesktop(desktop)
        with self._real_pixels():
            if action == "capture_screen":
                return self._capture(self._size())
            if action == "get_active_window":
                return self._active_window()
            if action == "list_windows":
                return {"windows": self._list_windows()}
            if action == "keyboard_type":
                return self._type(parameters["text"], "windows")
            if action == "keyboard_shortcut":
                return self._shortcut(parameters["keys"])
            if action == "scroll":
                return self._scroll(parameters["delta_x"], parameters["delta_y"])
            if action == "mouse_drag":
                return self._drag(*(parameters[name] for name in ("from_x", "from_y", "to_x", "to_y", "duration_ms")))
            if action in {"mouse_move", "mouse_click"}:
                return self._point(action, parameters)
            return self._manage_window(action, parameters)

    def _capture(self, dimensions):
        from PIL import ImageGrab

        try:
            image = ImageGrab.grab()
        except OSError:
            raise RuntimeError("Windows screen capture failed.") from None
        if image.size != (dimensions["width"], dimensions["height"]):
            raise RuntimeError("The screen changed its size during the capture.")
        output = BytesIO()
        image.save(output, format="PNG", compress_level=1)
        return self._encode_screenshot(
            output.getvalue(), capture_source="windows", coordinate_space=SPACE, desktop_dimensions=dimensions)

    # Windows

    def _active_window(self):
        window = self.user.GetForegroundWindow()
        if not window:
            return {"active": False, "capture_source": "windows"}
        title = ctypes.create_unicode_buffer(501)
        self.user.GetWindowTextW(window, title, len(title))
        return {"active": True, "window_id": _same_window(hex(window)), "capture_source": "windows",
                "title": "".join(char for char in title.value if char.isprintable())[:500]}

    def _list_windows(self):
        found, active = [], self.user.GetForegroundWindow()

        def look(window, _):
            area = self._area(window) if self._is_shown(window) else None
            if area:
                found.append({"window_id": _same_window(hex(window)), "desktop": 0, **area, "active": window == active})
            return len(found) < 100

        self.user.EnumWindows(self._window_check(look), 0)
        return found

    def _is_shown(self, window):
        if not self.user.IsWindowVisible(window) or self.user.GetWindowLongW(window, -20) & 0x80:  # A tool window.
            return False
        name, cloaked = ctypes.create_unicode_buffer(64), wintypes.DWORD()
        self.user.GetClassNameW(window, name, len(name))
        # Apps that Windows keeps ready in the background, and windows on other virtual desktops.
        self._cloaked(window, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        return name.value not in _SHELL and not cloaked.value

    def _area(self, window):
        area = wintypes.RECT()
        if self.user.IsIconic(window):
            placement = _Placement(length=ctypes.sizeof(_Placement))
            if not self.user.GetWindowPlacement(window, ctypes.byref(placement)):
                return None
            area = placement.normal
        elif not self.user.GetWindowRect(window, ctypes.byref(area)):
            return None
        width, height = area.right - area.left, area.bottom - area.top
        return {"x": area.left, "y": area.top, "width": width, "height": height} if width > 0 < height else None

    def _rights(self, process):
        """How much Windows trusts a program: 0x2000 for normal ones, 0x3000 for administrators."""
        token, size = wintypes.HANDLE(), wintypes.DWORD()
        if not self.security.OpenProcessToken(process, 0x8, ctypes.byref(token)):
            return None
        try:
            label = ctypes.create_string_buffer(256)
            if not self.security.GetTokenInformation(token, 25, label, len(label), ctypes.byref(size)):
                return None
            account = ctypes.cast(label, ctypes.POINTER(ctypes.c_void_p))[0]
            last = self.security.GetSidSubAuthorityCount(account)[0] - 1
            return self.security.GetSidSubAuthority(account, last)[0]
        finally:
            self.kernel.CloseHandle(token)

    def _require_reachable(self, window):
        number = wintypes.DWORD()
        self.user.GetWindowThreadProcessId(window, ctypes.byref(number))
        process = self.kernel.OpenProcess(0x1000, False, number.value)  # Only to ask about it.
        try:
            theirs = self._rights(process) if process else None
        finally:
            if process:
                self.kernel.CloseHandle(process)
        own = self._rights(self.kernel.GetCurrentProcess())
        if theirs is None or own is None or theirs > own:
            raise RuntimeError("This window belongs to a program with more rights, so it is not controlled.")

    def _require_reachable_at(self, x, y):
        window = self.user.WindowFromPoint(wintypes.POINT(x, y))
        if window:
            self._require_reachable(window)

    def _require_keyboard(self):
        window = self.user.GetForegroundWindow()
        if not window:
            raise RuntimeError("No window has the keyboard focus.")
        self._require_reachable(window)
        # A key that the person holds would turn letters into commands.
        if not self._eventually(lambda: not any(self.user.GetAsyncKeyState(key) < 0 for key in _MODIFIERS)):
            raise RuntimeError("Somebody is using the keyboard of this computer.")

    def _manage_window(self, action, parameters):
        name = parameters.get("window_id")
        if not isinstance(name, str) or not _WINDOW_ID.fullmatch(name):
            raise RuntimeError("Invalid window ID.")
        name = _same_window(name)
        if self._window(name) is None:
            raise RuntimeError("The selected window is no longer available.")
        window = int(name, 16)
        self._require_reachable(window)
        self._require_generation()
        if action == "focus_window":
            if self.user.IsIconic(window):
                self._show(window, _RESTORE, lambda: not self.user.IsIconic(window))
            # Windows lets only the program that had the last input choose the front window.
            self._send([_mouse(0)])
            self.user.SetForegroundWindow(window)
            if not self._eventually(lambda: self.user.GetForegroundWindow() == window):
                raise RuntimeError("Windows did not verify window focus.")
            return {"window_id": name, "focused": True, "verified": True}
        if action in {"minimize_window", "maximize_window"}:
            smaller = action == "minimize_window"
            check = self.user.IsIconic if smaller else self.user.IsZoomed
            self._show(window, _MINIMIZE if smaller else _MAXIMIZE, lambda: check(window))
            return {"window_id": name, "minimized": smaller, "maximized": not smaller, "verified": True}
        if action == "resize_window":
            return self._resize(window, name, parameters["width"], parameters["height"])
        raise RuntimeError("This window action is not implemented.")

    def _show(self, window, state, check):
        self.user.ShowWindowAsync(window, state)
        if not self._eventually(check):
            raise RuntimeError("Windows did not verify the requested window state.")

    def _leave_state(self, window):
        if self.user.IsIconic(window) or self.user.IsZoomed(window):
            self._show(window, _RESTORE, lambda: not self.user.IsIconic(window))
            if self.user.IsZoomed(window):  # It was maximized before it was minimized.
                self._show(window, _RESTORE, lambda: not self.user.IsZoomed(window))

    def _resize(self, window, name, width, height):
        def size():
            area = self._area(window)
            return area and (area["width"], area["height"])

        before, exact = None, False
        # Asked twice: a window can go back once to the state that it just left.
        for _ in range(2):
            self._leave_state(window)
            before = before or size()
            # Keeps the place, the order and the focus, and does not wait for a program that hangs.
            if not self.user.SetWindowPos(window, None, 0, 0, width, height, 0x2 | 0x4 | 0x10 | 0x4000):
                raise RuntimeError("The window resize failed.")
            exact = self._eventually(lambda: size() == (width, height))
            if exact:
                break
        actual = size()
        if not actual or not exact and (
                actual == before or abs(actual[0] - width) > 32 or abs(actual[1] - height) > 32):
            raise RuntimeError("Windows did not verify the requested size.")
        return {"window_id": name, "width": actual[0], "height": actual[1], "verified": True, "exact": exact}

    # Mouse and keyboard

    def _send(self, events, *, cleanup=False):
        """Returns only if Windows took all events."""
        if not cleanup:
            self._require_generation()
        sent = self.user.SendInput(len(events), (_Input * len(events))(*events), ctypes.sizeof(_Input))
        if sent != len(events):
            raise RuntimeError("Windows blocked the input.")

    def _move(self, x, y):
        self._require_generation()
        if not self.user.SetCursorPos(x, y):
            raise RuntimeError("Pointer movement failed.")

    def _position(self):
        now = wintypes.POINT()
        if not self.user.GetCursorPos(ctypes.byref(now)):
            raise RuntimeError("Windows did not say where the pointer is.")
        return now.x, now.y

    def _verify_position(self, x, y):
        if not self._eventually(lambda: self._position() == (x, y), 0.5):
            raise RuntimeError("Windows did not verify the requested pointer position.")

    def _button(self, name):
        """Events for a button as programs see it. Left-handed people can have the two exchanged."""
        if self.user.GetSystemMetrics(23):
            name = {"left": "right", "right": "left"}.get(name, name)
        return [_mouse(flags) for flags in _MOUSE[name]]

    def _point(self, action, parameters):
        x, y, clicks = parameters["x"], parameters["y"], parameters.get("clicks", 0)
        size = self._size()
        self._check_bounds(x, y, size["width"], size["height"])
        click = action == "mouse_click"
        if click:
            self._require_reachable_at(x, y)
        self._move(x, y)
        self._verify_position(x, y)
        if click:
            # All at once, so no movement of the person gets between them and no button stays pressed.
            self._send(self._button(parameters["button"]) * clicks)
        return {
            "x": x, "y": y, "moved": True, "clicked": click, "clicks": clicks, "capture_source": "windows",
            "verification": ("pointer_position_and_click_dispatched_with_button_release"
                             if click else "pointer_position"),
            "coordinate_space": SPACE,
        }

    def _drag(self, x1, y1, x2, y2, duration):
        size = self._size()
        for x, y in ((x1, y1), (x2, y2)):
            self._check_bounds(x, y, size["width"], size["height"])
            self._require_reachable_at(x, y)
        press, release = self._button("left")
        self._move(x1, y1)
        self._verify_position(x1, y1)
        # Many small movements: programs recognise a drag only by them.
        points = max(2, min(60, round(duration / 20)))
        self._send([press])
        try:
            for point in range(1, points + 1):
                self._move(round(x1 + (x2 - x1) * point / points), round(y1 + (y2 - y1) * point / points))
                time.sleep(duration / 1000 / points)
            self._verify_position(x2, y2)
        finally:
            self._send([release], cleanup=True)
        return {
            "from_x": x1, "from_y": y1, "to_x": x2, "to_y": y2, "dragged": True, "capture_source": "windows",
            "verification": "pointer_position_and_button_release",
        }

    def _scroll(self, delta_x, delta_y):
        if any(type(value) is not int or not -2000 <= value <= 2000 for value in (delta_x, delta_y)):
            raise RuntimeError("Scroll delta is outside its permitted range.")
        self._require_reachable_at(*self._position())
        # Windows counts up as positive, and right as positive.
        for amount, flags, direction in ((delta_y, _WHEEL, -1), (delta_x, _WHEEL_SIDEWAYS, 1)):
            count = min(16, max(1, abs(amount) // 120)) if amount else 0
            if count:
                # One event for the whole way: of several at the same moment, Windows delivers only one.
                self._send([_mouse(flags, 120 * count * direction * (1 if amount > 0 else -1))])
        return {"delta_x": delta_x, "delta_y": delta_y, "scrolled": True, "capture_source": "windows",
                "verification": "event_dispatched"}

    def _key(self, code, flags=0):
        scan = self.user.MapVirtualKeyW(code, 0)
        return _Input(1, _Event(key=_Key(code, scan, flags | (_KEY_EXTENDED if code in _EXTENDED else 0), 0, None)))

    def _shortcut(self, keys):
        if not self._valid_shortcut(keys):
            raise RuntimeError("Keyboard shortcut is not allowlisted.")
        codes = [_KEYS.get(key) or ord(key) for key in keys]
        self._require_keyboard()
        release = [self._key(code, _KEY_UP) for code in reversed(codes)]
        try:
            self._send([self._key(code) for code in codes] + release)
        except RuntimeError:
            self.user.SendInput(len(release), (_Input * len(release))(*release), ctypes.sizeof(_Input))
            raise
        return {"keys": keys, "sent": True, "capture_source": "windows", "verification": "key_press_dispatched"}

    def _type_part(self, part, delay):
        self._require_keyboard()
        for char in part:
            if char in "\t\n":
                code = _KEYS["TAB" if char == "\t" else "ENTER"]
                events = [self._key(code), self._key(code, _KEY_UP)]
            else:
                data = char.encode("utf-16-le")
                units = [int.from_bytes(data[at:at + 2], "little") for at in range(0, len(data), 2)]
                events = [_Input(1, _Event(key=_Key(0, unit, _KEY_UNICODE | up, 0, None)))
                          for up in (0, _KEY_UP) for unit in units]
            self._send(events)
            time.sleep(delay / 1000)

    @classmethod
    def _accessibility_available(cls):
        return windows_fields.available()

    @classmethod
    def _focused_field(cls):
        try:
            field = windows_fields.focused()
            if field is None or not field.is_editable():
                return None
            return None if any(_SENSITIVE_CONTROL.search(text) for text in field.descriptions()) else field
        except Exception:
            return None

    def _field_text(self, field):
        return field.text()
