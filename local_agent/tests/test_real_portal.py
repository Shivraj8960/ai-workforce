"""Wayland input and screenshots through the real xdg-desktop-portal service.

The portal's real checks matter here: a simulated portal once answered with a type that no real
portal uses, so input on Wayland could not work. Consent and the compositor are stand-ins, see
portal_backend.py. Needs `apt install xdg-desktop-portal dbus`. Without them the tests are skipped,
or fail if NEX_REQUIRE_REAL_DESKTOP is set.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from local_agent.desktop_runtime import DesktopRuntime

MISSING = not shutil.which("dbus-daemon") or not any(
    Path(folder, "xdg-desktop-portal").exists() for folder in ("/usr/libexec", "/usr/lib", "/usr/lib/xdg-desktop-portal"))
if MISSING and sys.platform == "linux" and os.environ.get("NEX_REQUIRE_REAL_DESKTOP"):
    raise RuntimeError("The real portal tests need xdg-desktop-portal and dbus-daemon")


@unittest.skipIf(MISSING, "needs xdg-desktop-portal and dbus-daemon")
class RealPortalTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="nex-portal-")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.log = root / "log"
        self.log.touch()
        settings = root / "config" / "xdg-desktop-portal"
        settings.mkdir(parents=True)
        (settings / "portals.conf").write_text("[preferred]\ndefault=nex\n")
        portals = root / "portals"
        portals.mkdir()
        (portals / "nex.portal").write_text(
            "[portal]\nDBusName=org.freedesktop.impl.portal.desktop.nex\nUseIn=nex\nInterfaces=" + "".join(
                f"org.freedesktop.impl.portal.{name};" for name in ("RemoteDesktop", "ScreenCast", "Screenshot", "Access")) + "\n")
        image = root / "screen shot.png"
        Image.new("RGB", (1920, 1080), (200, 10, 10)).save(image)
        environment = {
            "PATH": os.environ["PATH"], "HOME": str(root), "XDG_RUNTIME_DIR": str(root), "LANG": "C.UTF-8",
            "XDG_CONFIG_HOME": str(root / "config"), "XDG_DATA_HOME": str(root / "data"), "XDG_CURRENT_DESKTOP": "nex",
            "XDG_DESKTOP_PORTAL_DIR": str(portals), "XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-test",
            "NEX_PORTAL_LOG": str(self.log), "NEX_PORTAL_IMAGE": str(image),
        }
        # The portal would also start its document service, which mounts a folder here and may still hold it
        # when the folder is removed. Nothing here shares documents. This place wins over the system's.
        services = root / "dbus-1" / "services"
        services.mkdir(parents=True)
        (services / "org.freedesktop.portal.Documents.service").write_text(
            "[D-BUS Service]\nName=org.freedesktop.portal.Documents\nExec=/bin/false\n")
        # The bus starts the portal when the Local Agent asks for it, as on a real desktop.
        bus = subprocess.Popen(["dbus-daemon", "--session", "--print-address", "--nofork"],
                               env=environment, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(bus.stdout.close)
        self.addCleanup(bus.wait, 5)
        self.addCleanup(bus.terminate)
        environment["DBUS_SESSION_BUS_ADDRESS"] = bus.stdout.readline().decode().strip()
        backend = subprocess.Popen([sys.executable, str(Path(__file__).with_name("portal_backend.py"))],
                                   env=environment, stderr=subprocess.DEVNULL)
        self.addCleanup(backend.wait, 5)
        self.addCleanup(backend.terminate)
        changed = patch.dict(os.environ, environment, clear=True)
        changed.start()
        self.addCleanup(changed.stop)
        deadline = time.monotonic() + 15
        while ["ready"] not in self.events():
            self.assertLess(time.monotonic(), deadline, "the backend did not start")
            time.sleep(0.05)
        self.runtime = DesktopRuntime()

    def events(self, *kinds):
        found = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [event for event in found if not kinds or event[0] in kinds]

    def do(self, action, **parameters):
        return asyncio.run(self.runtime.execute_async(action, parameters))

    def test_pointer_actions_arrive_after_consent_and_the_session_ends(self):
        done = self.do("mouse_click", x=100, y=200, button="right", clicks=2)
        self.assertEqual(done["coordinate_dimensions"], {"width": 1920, "height": 1080})
        self.assertEqual(self.events()[1:], [
            ["asked", 2, True], ["move", 42, 100, 200], ["button", 273, 1], ["button", 273, 0],
            ["button", 273, 1], ["button", 273, 0], ["closed"]])

    def test_dragging_holds_the_button_on_the_way(self):
        self.do("mouse_drag", from_x=10, from_y=20, to_x=110, to_y=220, duration_ms=300)
        events = self.events("move", "button")
        self.assertEqual(events[:2], [["move", 42, 10, 20], ["button", 272, 1]])
        self.assertEqual(events[-2:], [["move", 42, 110, 220], ["button", 272, 0]])

    def test_scrolling_and_shortcuts(self):
        self.do("scroll", delta_x=0, delta_y=240)
        self.assertEqual(self.events("asked", "axis")[0], ["asked", 2, False])
        self.assertEqual(self.events("axis")[0][1:3], [0, 240])
        self.do("keyboard_shortcut", keys=["CTRL", "L"])
        self.assertEqual(self.events("key"), [["key", 0xFFE3, 1], ["key", 108, 1], ["key", 108, 0], ["key", 0xFFE3, 0]])

    def test_typing_in_any_script_only_into_a_safe_field(self):
        with patch.object(DesktopRuntime, "_accessibility_available", return_value=True):
            with patch.object(DesktopRuntime, "_focused_field", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "non-sensitive"):
                    self.do("keyboard_type", text="abc")
            self.assertEqual(self.events("key"), [])
            with patch.object(DesktopRuntime, "_focused_field", return_value="field"):
                self.do("keyboard_type", text="aन")
        self.assertEqual(self.events("key"), [["key", 97, 1], ["key", 97, 0], ["key", 0x1000928, 1], ["key", 0x1000928, 0]])

    def test_typing_stops_when_the_focus_moves(self):
        for text, later, typed in (("x" * 50, ["a", "a", "b"], 40), ("ab\tcd", ["a", None], 3)):
            before = len(self.events("key"))
            with patch.object(DesktopRuntime, "_accessibility_available", return_value=True), \
                    patch.object(DesktopRuntime, "_focused_field", side_effect=later):
                with self.assertRaisesRegex(RuntimeError, f"stopped after {typed} characters"):
                    self.do("keyboard_type", text=text)
            self.assertEqual(len(self.events("key")) - before, typed * 2)

    def test_screenshot_is_taken_only_interactively(self):
        shot = self.do("capture_screen")
        self.assertEqual((shot["width"], shot["height"], shot["image_width"]), (1920, 1080, 1024))
        self.assertEqual(self.events("screenshot"), [["screenshot", True]])

    def test_refused_consent_sends_nothing(self):
        Path(str(self.log) + ".refuse").touch()
        for action, parameters in (("mouse_move", {"x": 1, "y": 1}), ("capture_screen", {})):
            with self.assertRaisesRegex(RuntimeError, "cancelled by the user"):
                self.do(action, **parameters)
        self.assertEqual(self.events("move", "button"), [])

    def test_points_outside_the_shared_monitor_are_refused(self):
        with self.assertRaisesRegex(RuntimeError, "outside"):
            self.do("mouse_click", x=1920, y=5, button="left", clicks=1)
        self.assertEqual(self.events("move", "button"), [])


if __name__ == "__main__":
    unittest.main()
