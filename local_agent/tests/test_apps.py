"""Which programs open_app finds and starts on each system."""

import base64
import os
import random
import subprocess
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

from local_agent import apps
from local_agent.desktop_runtime import MAX_SCREENSHOT_BYTES, DesktopRuntime
from local_agent.executor import CommandExecutor, local_capabilities


def on(system):
    return patch("platform.system", return_value=system)


class AppTests(unittest.TestCase):
    def test_only_known_names_are_looked_up(self):
        for system in ("Linux", "Windows", "Darwin", "Java"):
            with on(system), patch.object(apps.shutil, "which") as which, patch.object(apps, "_registered") as registered:
                for name in ("calc", "cmd.exe", "/bin/sh", "../firefox", "firefox.exe", ""):
                    self.assertIsNone(apps.find_app(name))
                    with self.assertRaisesRegex(RuntimeError, "unavailable on this platform"):
                        CommandExecutor._open_app(name)
                which.assert_not_called()
                registered.assert_not_called()

    def test_programs_that_a_system_does_not_have_are_not_installed(self):
        for system in ("Windows", "Darwin", "Java"):
            with on(system), patch.object(apps.subprocess, "Popen") as start:
                self.assertIsNone(apps.find_app("nautilus"))
                with self.assertRaisesRegex(RuntimeError, "not installed"):
                    apps.start_app("nautilus")
                start.assert_not_called()

    def test_macos_opens_only_the_program_that_was_found(self):
        with tempfile.TemporaryDirectory() as home, on("Darwin"), \
                patch.object(Path, "home", return_value=Path(home)), \
                patch.object(apps, "_MACOS_FOLDER", Path(home) / "none"):  # This Mac may have the program.
            self.assertIsNone(apps.find_app("google-chrome"))
            program = Path(home) / "Applications" / "Google Chrome.app"
            program.mkdir(parents=True)
            with patch.object(apps.subprocess, "run", return_value=MagicMock(returncode=0)) as run:
                result = apps.start_app("google-chrome")
                self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "-a", str(program)])
                self.assertEqual((result["verified"], result["pid"]), ("process_started", None))
                run.return_value.returncode = 1
                with self.assertRaisesRegex(RuntimeError, "exited before"):
                    apps.start_app("google-chrome")
                run.side_effect = subprocess.TimeoutExpired("open", 15)
                with self.assertRaisesRegex(RuntimeError, "launch failed"):
                    apps.start_app("google-chrome")

    @unittest.skipUnless(os.name == "nt", "the registry is only in Windows")
    def test_windows_uses_only_a_registered_program_that_exists(self):
        import winreg

        key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\firefox.exe"
        try:
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER, key))
        except OSError:
            pass
        else:
            self.skipTest("this computer has an entry of its own")
        self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, key)
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(winreg, "HKEY_LOCAL_MACHINE", winreg.HKEY_CURRENT_USER):
            program = Path(folder) / "Firefox.exe"
            for value, found in ((str(program), False), ("firefox.exe", False), (sys.executable, False)):
                winreg.SetValue(winreg.HKEY_CURRENT_USER, key, winreg.REG_SZ, value)
                self.assertIsNone(apps.find_app("firefox"), value)
            program.write_bytes(b"")
            before = os.getcwd()
            os.chdir(folder)
            try:  # A file that only lies in the current folder.
                winreg.SetValue(winreg.HKEY_CURRENT_USER, key, winreg.REG_SZ, "firefox.exe")
                self.assertIsNone(apps.find_app("firefox"))
            finally:
                os.chdir(before)
            winreg.SetValue(winreg.HKEY_CURRENT_USER, key, winreg.REG_SZ, f'"{program}"')
            self.assertEqual(apps.find_app("firefox"), str(program))
            with self.assertRaisesRegex(RuntimeError, "launch failed"):  # It is empty, so Windows refuses it.
                apps.start_app("firefox")

    def test_a_program_that_ends_at_once(self):
        fails, hands_over = ([sys.executable, "-c", f"raise SystemExit({code})"] for code in (3, 0))
        real = subprocess.Popen

        def start(command):
            def run(_, **options):
                process = real(command, **options)
                process.wait(20)
                return process
            # macOS starts programs in its own way, see the test above.
            with on("Windows" if os.name == "nt" else "Linux"), patch.object(apps, "find_app", return_value="x"), \
                    patch.object(apps.subprocess, "Popen", run):
                return apps.start_app("firefox")

        with self.assertRaisesRegex(RuntimeError, "exited before"):
            start(fails)
        if os.name == "nt":  # The Firefox that runs already took over.
            self.assertEqual(start(hands_over)["verified"], "process_started")
        else:
            with self.assertRaisesRegex(RuntimeError, "exited before"):
                start(hands_over)


class ScreenshotSizeTests(unittest.TestCase):
    def test_a_screen_full_of_detail_gets_smaller_instead_of_failing(self):
        data = BytesIO()
        Image.frombytes("RGB", (1024, 768), random.Random(1).randbytes(1024 * 768 * 3)).resize(
            (1920, 1080), Image.Resampling.BICUBIC).save(data, format="PNG")
        result = DesktopRuntime._encode_screenshot(
            data.getvalue(), capture_source="x", coordinate_space="x",
            desktop_dimensions={"width": 1920, "height": 1080})
        encoded = base64.b64decode(result["image_base64"])
        self.assertLessEqual(len(encoded), MAX_SCREENSHOT_BYTES)
        self.assertEqual(Image.open(BytesIO(encoded)).size, (result["image_width"], result["image_height"]))
        self.assertAlmostEqual(result["image_to_coordinate_scale_x"], result["image_width"] / 1920, 3)


class OfferedFeatureTests(unittest.TestCase):
    """What the Local Agent says about itself decides what people can ask of it."""

    def features(self, system, enabled=True):
        with on(system), patch("local_agent.executor.any_app_installed", return_value=True), \
                patch.dict(os.environ, {"DISPLAY": ":9"}):
            return local_capabilities(execution_enabled=enabled)

    def test_macos_has_files_and_apps_and_no_desktop_control(self):
        result = self.features("Darwin")
        features = result["features"]
        self.assertTrue(features["file_operations"] and features["application_launch"])
        self.assertEqual(result["display_server"], "macos")
        for name in ("screen_capture", "mouse_control", "keyboard_control", "keyboard_text", "scrolling",
                     "active_window", "window_enumeration", "window_management"):
            self.assertIs(features[name], False, name)

    def test_nothing_is_offered_without_permission_or_on_an_unknown_system(self):
        for system, enabled in (("Darwin", False), ("Linux", False), ("FreeBSD", True)):
            result = self.features(system, enabled)
            self.assertFalse(any(result["features"].values()), (system, enabled))
            self.assertIs(result["browser_install_required"], False)


if __name__ == "__main__":
    unittest.main()
