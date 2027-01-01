"""Every X11 desktop action on a real X server with a real window manager and a real program.

Simulated tools once hid that dragging, focusing a window and typing could not work at all, so
these tests look at what the program received and not at what the runtime says.

Needs the system's Python for its desktop bindings:
    apt install xvfb openbox xdotool wmctrl x11-utils imagemagick dbus-x11 at-spi2-core \\
        python3-gi gir1.2-gtk-3.0 gir1.2-atspi-2.0 python3-pil
    NEX_REQUIRE_REAL_DESKTOP=1 /usr/bin/python3 -m unittest local_agent.tests.test_real_desktop
Without these programs the tests are skipped, or fail if NEX_REQUIRE_REAL_DESKTOP is set.
"""

import base64
from io import BytesIO
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from local_agent.desktop_runtime import DesktopRuntime

TITLE = "Événement ✓ हिन्दी"
PROGRAMS = ("Xvfb", "openbox", "xdotool", "wmctrl", "xprop", "xdpyinfo", "import", "dbus-daemon")


def missing():
    lacking = [name for name in PROGRAMS if not shutil.which(name)]
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi, Gtk  # noqa: F401
    except (ImportError, ValueError) as error:
        lacking.append(f"desktop bindings ({error})")
    return ", ".join(lacking)


MISSING = missing()
if MISSING and sys.platform == "linux" and os.environ.get("NEX_REQUIRE_REAL_DESKTOP"):
    raise RuntimeError("The real desktop tests need: " + MISSING)


class Program:
    def __init__(self, title, env):
        self.events, self.focused = [], None
        self.process = subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("desktop_window.py")), title],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            event = json.loads(line)
            if event["kind"] == "focus":
                self.focused = event["field"]
            self.events.append(event)

    def of(self, kind):
        return [event for event in list(self.events) if event["kind"] == kind]

    def place(self, name):
        return [event for event in self.of("place") if event["name"] == name][-1]


def wait(check, message, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(message)


@unittest.skipIf(MISSING, "needs " + MISSING)
class RealDesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.processes = []
        cls.addClassCleanup(cls.stop)
        cls.home = tempfile.TemporaryDirectory(prefix="nex-desktop-")
        cls.addClassCleanup(cls.home.cleanup)
        read, write = os.pipe()
        cls.start(["Xvfb", "-displayfd", str(write), "-screen", "0", "1600x900x24", "-nolisten", "tcp"], pass_fds=(write,))
        os.close(write)
        with os.fdopen(read) as ready:
            display = ":" + ready.readline().strip()
        bus = cls.start(["dbus-daemon", "--session", "--print-address", "--nofork"], stdout=subprocess.PIPE)
        environment = {
            "PATH": os.environ["PATH"], "HOME": cls.home.name, "XDG_RUNTIME_DIR": cls.home.name, "LANG": "C.UTF-8",
            "DISPLAY": display, "XDG_SESSION_TYPE": "x11", "GTK_MODULES": "gail:atk-bridge", "GDK_BACKEND": "x11",
            "DBUS_SESSION_BUS_ADDRESS": bus.stdout.readline().decode().strip(),
        }
        changed = patch.dict(os.environ, environment, clear=True)
        changed.start()
        cls.addClassCleanup(changed.stop)
        cls.start(["openbox"])
        cls.runtime = DesktopRuntime()
        cls.program, cls.other = Program(TITLE, environment), None
        cls.processes.append(cls.program.process)
        wait(lambda: len([n for n in ("area", "Notes", "Access") if any(
            e["name"] == n for e in cls.program.of("place"))]) == 3, "The test program did not start", 20)
        cls.other = Program("Other", environment)
        cls.processes.append(cls.other.process)
        wait(lambda: cls.other.of("place"), "The second program did not start", 20)

    @classmethod
    def start(cls, command, **options):
        process = subprocess.Popen(command, stderr=subprocess.DEVNULL, **{"stdout": subprocess.DEVNULL, **options})
        cls.processes.append(process)
        return process

    @classmethod
    def stop(cls):
        for process in reversed(cls.processes):
            process.terminate()
        for process in cls.processes:
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            if process.stdout:
                process.stdout.close()

    def do(self, action, **parameters):
        return self.runtime.execute(action, parameters)

    def windows(self):
        """IDs of the test program and of the other one."""
        def find():
            found = {}
            for window in self.do("list_windows")["windows"]:
                title = subprocess.run(["xdotool", "getwindowname", window["window_id"]],
                                       capture_output=True, text=True).stdout.strip()
                found[title] = window["window_id"]
            return found if {TITLE, "Other"} <= set(found) else None
        found = wait(find, "The windows did not appear")
        return found[TITLE], found["Other"]

    def setUp(self):
        self.window, self.second = self.windows()
        for window in (self.second, self.window):
            self.do("focus_window", window_id=window)
        # Known places: side by side, not maximized.
        for window, x in ((self.window, 40), (self.second, 800)):
            subprocess.run(["wmctrl", "-ir", window, "-b", "remove,maximized_vert,maximized_horz"], check=True)
            subprocess.run(["wmctrl", "-ir", window, "-e", f"0,{x},60,500,400"], check=True)
        wait(lambda: self.program.place("area")["x"] < 200 and self.program.place("area")["width"] == 500,
             "The window did not move")
        time.sleep(0.3)
        self.program.events[:] = [e for e in self.program.events if e["kind"] == "place"]

    def middle(self, name):
        place = self.program.place(name)
        return place["x"] + place["width"] // 2, place["y"] + place["height"] // 2

    def click(self, name):
        """Click into a field and wait for the program, which gets the click through the window manager."""
        x, y = self.middle(name)
        self.do("mouse_click", x=x, y=y, button="left", clicks=1)
        wait(lambda: self.program.focused == name, f"{name} did not get the focus")

    def test_reported_abilities(self):
        able = self.runtime.capabilities(execution_enabled=True)
        self.assertEqual(able["desktop_dimensions"], {"width": 1600, "height": 900})
        self.assertEqual([name for name, value in able.items() if value is False], ["portal_consent_required"])

    def test_screenshot_coordinates_fit_the_screen(self):
        shot = self.do("capture_screen")
        self.assertEqual((shot["image_width"], shot["image_height"]), (1024, 576))
        self.assertEqual(shot["image_to_coordinate_scale_x"], 0.64)
        image = Image.open(BytesIO(base64.b64decode(shot["image_base64"]))).convert("L")
        x, y = self.middle("area")
        on_window, on_desktop = image.getpixel((round(x * 0.64), round(y * 0.64))), image.getpixel((1000, 560))
        self.assertGreater(on_window - on_desktop, 60, "the window is light and the empty desktop dark")

    def test_active_window_with_its_title_in_any_script(self):
        active = self.do("get_active_window")
        self.assertEqual((active["window_id"], active["title"]), (self.window, TITLE))
        listed = {item["window_id"]: item["active"] for item in self.do("list_windows")["windows"]}
        self.assertEqual(listed, {self.window: True, self.second: False})

    def test_clicks_arrive_at_the_exact_place_also_twice_at_the_same_one(self):
        x, y = self.middle("area")
        for button, number in (("left", 1), ("middle", 2), ("right", 3)):
            self.do("mouse_click", x=x, y=y, button=button, clicks=1)
            press = wait(lambda: [e for e in self.program.of("press") if e["button"] == number], f"no {button} click")[-1]
            self.assertEqual((press["x"], press["y"]), (x, y))
        time.sleep(0.6)
        self.do("mouse_click", x=x, y=y, button="left", clicks=2)
        wait(lambda: any(e["double"] for e in self.program.of("press")), "no double click")
        self.assertEqual(self.do("mouse_move", x=x, y=y)["verification"], "pointer_position")
        self.assertEqual(self.do("mouse_move", x=x, y=y)["verification"], "pointer_position")

    def test_drag_moves_with_the_button_held_and_lets_go_at_the_end(self):
        x, y = self.middle("area")
        began = time.monotonic()
        self.do("mouse_drag", from_x=x - 100, from_y=y - 50, to_x=x + 100, to_y=y + 50, duration_ms=400)
        self.assertGreater(time.monotonic() - began, 0.35)
        release = wait(lambda: self.program.of("release"), "the button was not released")
        self.assertEqual([(e["button"], e["x"], e["y"]) for e in self.program.of("press")], [(1, x - 100, y - 50)])
        self.assertEqual([(e["button"], e["x"], e["y"]) for e in release], [(1, x + 100, y + 50)])
        self.assertGreater(len([e for e in self.program.of("motion") if e["held"]]), 5)

    def test_cancelling_a_drag_releases_the_button(self):
        x, y = self.middle("area")
        threading.Timer(0.5, self.runtime.cancel_active).start()
        with self.assertRaises(RuntimeError):
            self.do("mouse_drag", from_x=x - 100, from_y=y, to_x=x + 100, to_y=y, duration_ms=3000)
        release = wait(lambda: self.program.of("release"), "the button stayed pressed")
        self.assertLess(release[0]["x"], x + 90)

    def test_scrolling_turns_the_wheel_in_every_direction(self):
        x, y = self.middle("area")
        self.do("mouse_move", x=x, y=y)
        for delta, expected in (((0, 360), ["down"] * 3), ((0, -120), ["up"]), ((120, 0), ["right"]),
                                ((-120, 0), ["left"]), ((0, 40), ["down"]), ((0, 0), [])):
            self.program.events[:] = [e for e in self.program.events if e["kind"] == "place"]
            self.do("scroll", delta_x=delta[0], delta_y=delta[1])
            time.sleep(0.2)
            self.assertEqual([e["direction"] for e in self.program.of("scroll")], expected, delta)

    def test_shortcuts_arrive_and_no_key_stays_pressed(self):
        self.click("Notes")
        self.do("keyboard_shortcut", keys=["CTRL", "A"])
        wait(lambda: any(e["key"] == "a" and e["ctrl"] for e in self.program.of("key")), "no CTRL+A")
        self.do("keyboard_shortcut", keys=["END"])
        end = wait(lambda: [e for e in self.program.of("key") if e["key"] == "End"], "no END")
        self.assertFalse(end[0]["ctrl"])

    def test_typing_reaches_a_normal_field_and_never_a_password_field(self):
        text = "Grüße an Asha, 100 % ✓ नमस्ते"
        self.click("Notes")
        wait(self.runtime._focused_text_input_is_safe, "the normal field was not recognised")
        for again in (text, "plain words with spaces " * 8, text):
            self.assertIs(self.do("keyboard_type", text=again)["text_arrived"], True)
        wait(lambda: self.program.of("text") and self.program.of("text")[-1]["text"].endswith(text), self.program.of("text"))
        self.click("Access")
        with self.assertRaisesRegex(RuntimeError, "non-sensitive"):
            self.do("keyboard_type", text="abc")
        time.sleep(0.2)
        self.assertEqual({e["field"] for e in self.program.of("text")}, {"Notes"})

    def test_typing_stops_when_the_focus_moves_to_a_password_field(self):
        self.click("Notes")
        x, y = self.middle("Access")
        late = threading.Timer(0.7, lambda: subprocess.run(["xdotool", "mousemove", str(x), str(y), "click", "1"]))
        late.start()
        with self.assertRaisesRegex(RuntimeError, "focus moved"):
            self.do("keyboard_type", text="one two three four " * 20)
        late.join()
        time.sleep(0.3)
        leaked = [e["text"] for e in self.program.of("text") if e["field"] == "Access"]
        self.assertLessEqual(len(leaked[-1]) if leaked else 0, 20)

    def test_a_tab_in_the_text_never_carries_it_into_a_password_field(self):
        self.click("Notes")
        with self.assertRaisesRegex(RuntimeError, "stopped after 3 characters"):
            self.do("keyboard_type", text="ab\tcd")
        time.sleep(0.3)
        self.assertEqual({e["field"] for e in self.program.of("text")}, {"Notes"})

    def test_windows_are_focused_resized_maximized_and_minimized(self):
        self.assertTrue(self.do("focus_window", window_id=self.second)["focused"])
        self.assertEqual(self.do("get_active_window")["window_id"], self.second)
        # xprop writes the same ID without leading zeros.
        self.do("focus_window", window_id=hex(int(self.window, 16)))
        self.assertEqual(self.do("get_active_window")["window_id"], self.window)
        sized = self.do("resize_window", window_id=self.window, width=640, height=500)
        self.assertEqual((sized["width"], sized["height"], sized["exact"]), (640, 500, True))
        self.assertTrue(self.do("maximize_window", window_id=self.window)["maximized"])
        self.assertEqual(self.do("resize_window", window_id=self.window, width=600, height=450)["width"], 600)
        self.assertTrue(self.do("minimize_window", window_id=self.window)["minimized"])
        self.assertTrue(self.do("focus_window", window_id=self.window)["verified"])
        with self.assertRaisesRegex(RuntimeError, "did not verify"):
            self.do("resize_window", window_id=self.window, width=40, height=40)
        with self.assertRaisesRegex(RuntimeError, "no longer available"):
            self.do("focus_window", window_id="0xdead")


if __name__ == "__main__":
    unittest.main()
