import base64
import asyncio
import subprocess
import unittest
import tempfile
from pathlib import Path

from local_agent.desktop_runtime import DesktopRuntime
from local_agent.executor import CommandExecutor


class FakeDesktop:
    def __init__(self, available=None):
        self.available = set(available or {"xdpyinfo", "import", "xprop", "xdotool"})
        self.calls = []

    def which(self, name):
        return f"/usr/bin/{name}" if name in self.available else None

    def run(self, arguments, *, timeout):
        self.calls.append((arguments, timeout))
        if arguments[0].endswith("xdpyinfo"):
            output = b"dimensions: 1280x800 pixels\n"
        elif arguments[0].endswith("import"):
            output = b"\xff\xd8synthetic jpeg\xff\xd9"
        elif arguments[0].endswith("xprop") and "-root" in arguments:
            output = b"_NET_ACTIVE_WINDOW(WINDOW): window id # 0x1234\n"
        elif arguments[0].endswith("xprop"):
            output = b'_NET_WM_NAME(UTF8_STRING) = "Synthetic \xe2\x9c\x93 window"\n'
        else:
            output = b""
        return subprocess.CompletedProcess(arguments, 0, stdout=output)

    def runtime(self):
        return DesktopRuntime(
            environ={
                "DISPLAY": ":synthetic",
                "WAYLAND_DISPLAY": "wayland-synthetic",
                "XDG_SESSION_TYPE": "wayland",
            },
            which=self.which,
            runner=self.run,
        )


class DesktopRuntimeTests(unittest.TestCase):
    def test_capabilities_are_reported_only_for_live_allowlisted_x11_tools(self):
        fake = FakeDesktop()
        result = fake.runtime().capabilities(execution_enabled=True)
        self.assertEqual(result["display_server"], "wayland+x11")
        self.assertEqual(result["desktop_dimensions"], {"width": 1280, "height": 800})
        self.assertTrue(result["screen_capture"])
        self.assertTrue(result["active_window"])
        self.assertTrue(result["mouse_control"])
        self.assertTrue(result["keyboard_control"])
        self.assertTrue(result["scrolling"])

        no_input = FakeDesktop({"xdpyinfo", "import", "xprop"})
        limited = no_input.runtime().capabilities(execution_enabled=True)
        self.assertTrue(limited["screen_capture"])
        self.assertTrue(limited["active_window"])
        self.assertFalse(limited["mouse_control"])
        self.assertFalse(limited["keyboard_control"])
        self.assertFalse(limited["scrolling"])

    def test_capture_returns_bounded_synthetic_jpeg_without_writing_a_file(self):
        fake = FakeDesktop()
        result = fake.runtime().execute("capture_screen", {})
        self.assertEqual(result["content_type"], "image/jpeg")
        self.assertEqual(result["capture_source"], "x11")
        self.assertEqual(
            result["image_base64"],
            base64.b64encode(b"\xff\xd8synthetic jpeg\xff\xd9").decode("ascii"),
        )
        command = next(args for args, _ in fake.calls if args[0].endswith("import"))
        self.assertIn("-window", command)
        self.assertIn("root", command)
        self.assertTrue(command[-1].endswith(":-"))
        self.assertFalse(any(arg.endswith(".jpg") or arg.endswith(".png") for arg in command))

    def test_active_window_uses_xprop_and_returns_a_sanitized_title(self):
        fake = FakeDesktop()
        result = fake.runtime().execute("get_active_window", {})
        self.assertEqual(result["window_id"], "0x1234")
        self.assertEqual(result["title"], "Synthetic ✓ window")
        title_call = fake.calls[-1][0]
        self.assertEqual(title_call[-3:], ["0x1234", "_NET_WM_NAME", "WM_NAME"])

    def test_input_is_directly_invoked_and_rejects_out_of_bounds_coordinates(self):
        fake = FakeDesktop()
        runtime = fake.runtime()
        moved = runtime.execute("mouse_move", {"x": 40, "y": 50})
        self.assertEqual(moved, {"x": 40, "y": 50, "moved": True, "clicked": False})
        pointer = next(args for args, _ in fake.calls if "mousemove" in args)
        self.assertEqual(pointer[-2:], ["40", "50"])

        runtime.execute("keyboard_type", {"text": "synthetic text"})
        keyboard = next(args for args, _ in fake.calls if "type" in args)
        self.assertIn("synthetic text", keyboard)
        self.assertNotIn("shell", keyboard)

        with self.assertRaisesRegex(RuntimeError, "outside"):
            runtime.execute("mouse_click", {"x": 1280, "y": 50, "button": "left", "clicks": 1})

    def test_unsupported_display_input_fails_closed(self):
        fake = FakeDesktop({"xdpyinfo", "import", "xprop"})
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            fake.runtime().execute("keyboard_type", {"text": "not sent"})

    def test_command_executor_routes_desktop_actions_to_the_runtime(self):
        class StubDesktop:
            def __init__(self):
                self.calls = []

            def execute(self, action, parameters):
                self.calls.append((action, parameters))
                return {"capture_source": "synthetic"}

        with tempfile.TemporaryDirectory() as root:
            desktop = StubDesktop()
            executor = CommandExecutor(
                type("Config", (), {"execution_enabled": True, "workspace_directory": Path(root)})(),
                desktop=desktop,
            )
            result = asyncio.run(executor.execute({
                "command_id": "synthetic-command",
                "action": "capture_screen",
                "parameters": {},
                "required_permissions": ["screen.capture"],
            }))
            self.assertTrue(result["success"])
            self.assertEqual(result["result"], {"capture_source": "synthetic"})
            self.assertEqual(desktop.calls, [("capture_screen", {})])


if __name__ == "__main__":
    unittest.main()
