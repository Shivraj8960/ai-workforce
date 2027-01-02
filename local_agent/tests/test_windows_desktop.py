"""Every desktop action on a real Windows desktop with a real program.

The tests look at what the program received and not at what the runtime says. They move the mouse
and need a desktop of their own. They also run in Wine, which answers most questions like Windows.
Where it has no answer about the focused field, the test asks the field itself; see `wine_focus`.
"""

import base64
import ctypes
from io import BytesIO
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

# A program on Windows is tested with one. Nothing of this exists elsewhere.
if sys.platform != "win32":
    raise unittest.SkipTest("needs Windows")

from ctypes import wintypes  # noqa: E402

from local_agent import windows_fields  # noqa: E402
from local_agent.desktop_runtime import _SHORTCUTS  # noqa: E402
from local_agent.windows_desktop import WindowsDesktop  # noqa: E402

TITLE = "Événement ✓ हिन्दी"
IN_WINE = hasattr(ctypes.WinDLL("ntdll"), "wine_get_version")


class _Threads(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("flags", wintypes.DWORD), ("active", wintypes.HWND),
                ("focus", wintypes.HWND), ("others", wintypes.HWND * 4), ("caret", wintypes.RECT)]


def wine_focus():
    """Wine 9 always names the desktop as the focused element, and cannot say what is read-only."""
    user = ctypes.WinDLL("user32")
    threads = _Threads(size=ctypes.sizeof(_Threads))
    user.GetGUIThreadInfo(0, ctypes.byref(threads))
    automation, found = windows_fields._automation(), ctypes.c_void_p()
    automation.call(6, [ctypes.c_void_p, ctypes.c_void_p], threads.focus, ctypes.byref(found))
    field, window = windows_fields.Field(windows_fields._Object(found)), wintypes.HWND(threads.focus)
    ask = field._read

    def read(which):
        if which == windows_fields._READ_ONLY:
            return bool(user.GetWindowLongW(window, -16) & 0x800)
        if which == windows_fields._VALUE:
            text = ctypes.create_unicode_buffer(2000)
            user.SendMessageW(window, 0xD, 2000, text)
            return text.value
        return ask(which)

    field._read = read
    return field


class Program:
    def __init__(self, title, left):
        self.events = []
        self.process = subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("windows_window.py")), title, str(left)],
            stdout=subprocess.PIPE)
        threading.Thread(target=self.read, daemon=True).start()
        ready = wait(lambda: self.of("ready"), "The test program did not start", 30)[0]
        self.window, self.fields = f"0x{ready['window']:08x}", ready["fields"]

    def read(self):
        for line in self.process.stdout:
            self.events.append(json.loads(line))

    def of(self, kind):
        return [event for event in list(self.events) if event["kind"] == kind]

    def close(self):
        self.process.terminate()
        self.process.wait(10)
        self.process.stdout.close()


def wait(check, message, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(message)


class WindowsDesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = WindowsDesktop()
        if not cls.runtime.capabilities(execution_enabled=True)["mouse_control"]:
            if os.environ.get("NEX_REQUIRE_REAL_DESKTOP"):
                raise RuntimeError("There is no desktop to test.")
            raise unittest.SkipTest("needs a desktop session")
        if IN_WINE:
            changed = patch.object(windows_fields, "focused", wine_focus)
            changed.start()
            cls.addClassCleanup(changed.stop)

    def setUp(self):
        self.other, self.program = Program("Other", 700), None
        self.addCleanup(self.other.close)
        self.program = Program(TITLE, 40)
        self.addCleanup(self.program.close)
        self.window = self.program.window
        self.do("focus_window", window_id=self.window)
        time.sleep(0.2)
        self.program.events.clear()

    def do(self, action, **parameters):
        return self.runtime.execute(action, parameters)

    def place(self, name):
        area = wintypes.RECT()
        with self.runtime._real_pixels():
            self.runtime.user.GetWindowRect(self.program.fields[name], ctypes.byref(area))
        return (area.left + area.right) // 2, (area.top + area.bottom) // 2

    def click(self, name):
        x, y = self.place(name)
        self.program.events.clear()
        self.do("mouse_click", x=x, y=y, button="left", clicks=1)
        wait(lambda: {"kind": "focus", "field": name} in self.program.events, f"{name} did not get the focus")

    def listed(self, window):
        return next((item for item in self.do("list_windows")["windows"] if item["window_id"] == window), None)

    def text(self, name="Notes"):
        texts = [event["text"] for event in self.program.of("text") if event["field"] == name]
        return texts[-1] if texts else None

    def test_what_is_offered(self):
        result = self.runtime.capabilities(execution_enabled=True)
        self.assertEqual(result["display_server"], "windows")
        self.assertEqual(result["coordinate_space"], "windows-primary-monitor-pixels")
        for name in ("screen_capture", "active_window", "mouse_control", "keyboard_control", "keyboard_text",
                     "scrolling", "window_enumeration", "window_management", "application_launch"):
            self.assertIs(result[name], True, name)
        with patch.object(self.runtime, "_has_desktop", return_value=False):
            hidden = self.runtime.capabilities(execution_enabled=True)
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                self.do("capture_screen")
        for nothing in (hidden, self.runtime.capabilities()):
            self.assertFalse(any(value is True for value in nothing.values()))

    def test_screenshot_shows_the_program(self):
        result = self.do("capture_screen")
        size = self.runtime.capabilities(execution_enabled=True)["desktop_dimensions"]
        self.assertEqual((result["width"], result["height"]), (size["width"], size["height"]))
        image = Image.open(BytesIO(base64.b64decode(result["image_base64"])))
        self.assertEqual(image.size, (result["image_width"], result["image_height"]))
        # The inside of the test window is white.
        x, y = self.runtime._area(int(self.window, 16))["x"] + 250, 60 + 120
        pixel = image.convert("RGB").getpixel((round(x * result["image_to_coordinate_scale_x"]),
                                               round(y * result["image_to_coordinate_scale_y"])))
        self.assertGreater(min(pixel), 230)

    def test_windows_are_listed_focused_and_named(self):
        for window, title in ((self.other.window, "Other"), (self.window, TITLE)):
            self.assertTrue(self.do("focus_window", window_id=window)["verified"])
            self.assertEqual(self.do("get_active_window"), {
                "active": True, "window_id": window, "title": title, "capture_source": "windows"})
            self.assertTrue(self.listed(window)["active"])
        self.assertFalse(self.listed(self.other.window)["active"])
        self.assertNotIn("title", self.listed(self.window))

    def test_window_sizes_and_states(self):
        self.assertTrue(self.do("maximize_window", window_id=self.window)["maximized"])
        self.assertGreater(self.listed(self.window)["width"], 900)
        result = self.do("resize_window", window_id=self.window, width=640, height=420)
        self.assertEqual((result["width"], result["height"], result["exact"]), (640, 420, True))
        self.assertTrue(self.do("minimize_window", window_id=self.window)["minimized"])
        small = self.listed(self.window)
        self.assertFalse(small["active"])
        if not IN_WINE:  # Wine does not say how large a minimized window was.
            self.assertEqual((small["width"], small["height"]), (640, 420))
        self.do("focus_window", window_id=self.window)
        self.assertFalse(self.runtime.user.IsIconic(int(self.window, 16)))
        self.do("maximize_window", window_id=self.window)
        self.do("minimize_window", window_id=self.window)
        self.assertEqual(self.do("resize_window", window_id=self.window, width=600, height=400)["width"], 600)

    def test_a_window_that_is_gone_or_was_never_there(self):
        self.other.close()
        wait(lambda: not self.listed(self.other.window), "The window did not go away")
        for window in (self.other.window, "0x1", "0xffffffffffff", "title", None):
            with self.assertRaises(RuntimeError):
                self.do("focus_window", window_id=window)

    def test_clicks_reach_the_program_in_every_kind(self):
        area = self.runtime._area(int(self.window, 16))
        x, y = area["x"] + 200, area["y"] + 120
        for button, clicks in (("left", 1), ("right", 1), ("middle", 1), ("left", 2)):
            self.program.events.clear()
            result = self.do("mouse_click", x=x, y=y, button=button, clicks=clicks)
            self.assertTrue(result["clicked"])
            released = lambda: [e for e in self.program.of("button") if not e["down"]]  # noqa: E731
            wait(lambda: len(released()) == clicks, f"{button} did not arrive")
            self.assertEqual({event["button"] for event in self.program.of("button")}, {button})

    @unittest.skipIf(IN_WINE, "Wine does not exchange the buttons of simulated clicks")
    def test_exchanged_buttons_still_mean_what_programs_see(self):
        before = self.runtime.user.SwapMouseButton(True)
        self.addCleanup(self.runtime.user.SwapMouseButton, before)
        if not self.runtime.user.GetSystemMetrics(23):
            self.skipTest("the buttons cannot be exchanged here")
        area = self.runtime._area(int(self.window, 16))
        self.program.events.clear()
        self.do("mouse_click", x=area["x"] + 200, y=area["y"] + 120, button="left", clicks=1)
        wait(lambda: self.program.of("button"), "The click did not arrive")
        self.assertEqual(self.program.of("button")[0]["button"], "left")

    def test_dragging_moves_with_a_pressed_button(self):
        area = self.runtime._area(int(self.window, 16))
        x, y = area["x"] + 100, area["y"] + 80
        self.do("mouse_drag", from_x=x, from_y=y, to_x=x + 150, to_y=y + 50, duration_ms=300)
        buttons = wait(lambda: len(self.program.of("button")) == 2 and self.program.of("button"), "No drag arrived")
        self.assertEqual([event["down"] for event in buttons], [True, False])
        self.assertEqual((buttons[1]["x"] - buttons[0]["x"], buttons[1]["y"] - buttons[0]["y"]), (150, 50))
        self.assertGreater(len(self.program.of("drag")), 5)

    def test_a_cancelled_drag_releases_the_button(self):
        area = self.runtime._area(int(self.window, 16))
        x, y = area["x"] + 100, area["y"] + 80
        threading.Timer(0.4, self.runtime.cancel_active).start()
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.do("mouse_drag", from_x=x, from_y=y, to_x=x + 150, to_y=y + 50, duration_ms=2000)
        wait(lambda: any(not event["down"] for event in self.program.of("button")), "The button stayed pressed")
        self.assertGreaterEqual(self.runtime.user.GetAsyncKeyState(1), 0)

    def test_wheel_directions(self):
        area = self.runtime._area(int(self.window, 16))
        self.do("mouse_move", x=area["x"] + 100, y=area["y"] + 80)
        for parameters, sideways, amount, count in (
                ({"delta_x": 0, "delta_y": 360}, False, -120, 3), ({"delta_x": 0, "delta_y": -50}, False, 120, 1),
                ({"delta_x": 240, "delta_y": 0}, True, 120, 2)):
            self.program.events.clear()
            self.do("scroll", **parameters)
            # Windows may join turns that follow each other quickly, so only their sum is certain.
            deadline, turned = time.monotonic() + 8, 0
            while turned != amount * count and time.monotonic() < deadline:
                time.sleep(0.05)
                turned = sum(event["amount"] for event in self.program.of("wheel"))
            self.assertEqual(turned, amount * count, self.program.events)
            self.assertEqual({event["sideways"] for event in self.program.of("wheel")}, {sideways})

    def test_places_outside_the_screen_are_refused(self):
        size = self.runtime.capabilities(execution_enabled=True)["desktop_dimensions"]
        for x, y in ((-1, 5), (size["width"], 5), (5, size["height"])):
            with self.assertRaisesRegex(RuntimeError, "outside"):
                self.do("mouse_move", x=x, y=y)
            with self.assertRaisesRegex(RuntimeError, "outside"):
                self.do("mouse_drag", from_x=5, from_y=5, to_x=x, to_y=y, duration_ms=100)

    def test_typing_arrives_in_every_script(self):
        self.click("Notes")
        text = "Hello, Wörld! हिन्दी ✓ 😀 and more than twenty characters"
        result = self.do("keyboard_type", text=text)
        self.assertEqual(result["characters_typed"], len(text))
        self.assertIs(result["text_arrived"], True)
        wait(lambda: self.text() == text, f"Wrong text: {self.text()!r}")

    def test_new_lines_and_tabs_are_keys(self):
        self.click("Notes")
        self.do("keyboard_type", text="one\ntwo")
        wait(lambda: self.text() == "one\r\ntwo", f"Wrong text: {self.text()!r}")

    def test_typing_only_into_open_fields(self):
        for name in ("Hidden", "Access code", "Fixed"):  # Hidden shows dots, like a password.
            with self.subTest(name=name):
                self.click(name)
                with self.assertRaisesRegex(RuntimeError, "Typing is blocked"):
                    self.do("keyboard_type", text="hello")
                self.assertIsNone(self.text(name))
        self.click("Notes")
        with self.assertRaisesRegex(RuntimeError, "credentials"):
            self.do("keyboard_type", text="my password is x")

    def test_typing_stops_when_the_focus_moves(self):
        self.click("Notes")
        x, y = self.place("More")
        part, parts = self.runtime._type_part, []

        def type_part(text, delay):
            part(text, delay)
            parts.append(text)
            if len(parts) == 1:
                self.runtime._point("mouse_click", {"x": x, "y": y, "button": "left", "clicks": 1})
                time.sleep(0.3)

        with patch.object(self.runtime, "_type_part", type_part), \
                self.assertRaisesRegex(RuntimeError, "stopped after 20 characters"):
            self.do("keyboard_type", text="a" * 50)
        self.assertIsNone(self.text("More"))

    def test_keyboard_shortcuts(self):
        self.click("Notes")
        self.do("keyboard_type", text="hello")
        self.program.events.clear()
        self.assertTrue(self.do("keyboard_shortcut", keys=["CTRL", "A"])["sent"])
        wait(lambda: len(self.program.of("key up")) == 2, "The keys did not arrive")
        self.assertEqual([event["code"] for event in self.program.of("key")], [0x11, ord("A")])
        self.assertEqual([event["code"] for event in self.program.of("key up")], [ord("A"), 0x11])
        self.program.events.clear()
        self.do("keyboard_shortcut", keys=["HOME"])
        self.assertEqual(wait(lambda: self.program.of("key"), "No key")[0], {"kind": "key", "code": 0x24, "extended": True})
        for keys in (["ALT", "F4"], ["CTRL", "ALT", "DELETE"], ["WIN", "R"], "TAB"):
            with self.assertRaisesRegex(RuntimeError, "not allowlisted"):
                self.do("keyboard_shortcut", keys=keys)

    def test_every_allowed_shortcut_has_keys(self):
        with patch.object(self.runtime, "_send") as send, patch.object(self.runtime, "_require_keyboard"):
            for keys in _SHORTCUTS:
                self.do("keyboard_shortcut", keys=list(keys))
                events = send.call_args.args[0]
                codes = [event.event.key.code for event in events]
                self.assertEqual(codes, codes[::-1])
                self.assertEqual(len(codes), 2 * len(keys))

    def test_windows_of_programs_with_more_rights_are_left_alone(self):
        area = self.runtime._area(int(self.window, 16))
        x, y = area["x"] + 100, area["y"] + 80
        self.assertIsInstance(self.runtime._rights(self.runtime.kernel.GetCurrentProcess()), int)
        for theirs in (0x3000, None):
            with patch.object(self.runtime, "_rights", side_effect=lambda process, theirs=theirs: (
                    0x2000 if process == self.runtime.kernel.GetCurrentProcess() else theirs)):
                for action, parameters in (
                        ("mouse_click", {"x": x, "y": y, "button": "left", "clicks": 1}),
                        ("mouse_drag", {"from_x": x, "from_y": y, "to_x": x + 9, "to_y": y, "duration_ms": 100}),
                        ("keyboard_shortcut", {"keys": ["TAB"]}), ("minimize_window", {"window_id": self.window})):
                    with self.subTest(action=action), self.assertRaisesRegex(RuntimeError, "more rights"):
                        self.do(action, **parameters)
        time.sleep(0.2)
        self.assertEqual(self.program.of("button") + self.program.of("key"), [])

    def test_a_held_key_stops_the_keyboard(self):
        with patch.object(self.runtime, "user") as user:
            user.GetAsyncKeyState.side_effect = lambda key: -32768 if key == 0x11 else 0
            with patch.object(self.runtime, "_require_reachable"), \
                    self.assertRaisesRegex(RuntimeError, "Somebody is using"):
                self.runtime._require_keyboard()

    def test_nothing_happens_behind_a_lock_screen(self):
        with patch.object(self.runtime.user, "OpenInputDesktop", return_value=None), \
                self.assertRaisesRegex(RuntimeError, "locked"):
            self.do("capture_screen")

    def test_blocked_input_is_an_error(self):
        with patch.object(self.runtime.user, "SendInput", return_value=0), \
                self.assertRaisesRegex(RuntimeError, "blocked the input"):
            self.do("keyboard_shortcut", keys=["TAB"])


if __name__ == "__main__":
    unittest.main()
