import asyncio
import base64
from io import BytesIO
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from local_agent.desktop_runtime import DesktopRuntime
from local_agent.executor import CommandExecutor


def synthetic_jpeg():
    output = BytesIO()
    Image.new("RGB", (1280, 800), (12, 34, 56)).save(output, format="JPEG")
    return output.getvalue()


class FakeDesktop:
    def __init__(self, available=None):
        self.available = set(available or {
            "xdpyinfo", "import", "xprop", "xdotool", "wmctrl",
        })
        self.calls = []
        self.pointer = (0, 0)
        self.active_window = "0x1234"
        self.window_size = (640, 480)
        self.window_states = set()
        self.fail_drag = False
        self.fail_click = False
        self.cancel_after_click = False
        self.fail_key = None
        self.fail_key_up = None
        self.fail_mouse_down = False
        self.ignore_resize = False
        self.cancel_after_press = False
        self.runtime_instance = None

    def which(self, name):
        return f"/usr/bin/{name}" if name in self.available else None

    def run(self, arguments, *, timeout):
        self.calls.append((arguments, timeout))
        command = arguments[0].rsplit("/", 1)[-1]
        if command == "xdpyinfo":
            output = b"dimensions: 1280x800 pixels\n"
        elif command == "import":
            output = synthetic_jpeg()
        elif command == "xprop" and "-root" in arguments:
            output = f"_NET_ACTIVE_WINDOW(WINDOW): window id # {self.active_window}\n".encode()
        elif command == "xprop" and "_NET_WM_STATE" in arguments:
            values = ", ".join(sorted(self.window_states))
            output = f"_NET_WM_STATE(ATOM) = {values}\n".encode()
        elif command == "xprop":
            output = b'_NET_WM_NAME(UTF8_STRING) = "Synthetic \xe2\x9c\x93 window"\n'
        elif command == "wmctrl" and arguments[1:] == ["-lG"]:
            width, height = self.window_size
            output = f"0x00001234  0  10 20 {width} {height} localhost Private title not returned\n".encode()
        elif command == "wmctrl" and arguments[1] == "-ia":
            self.active_window = arguments[-1]
            output = b""
        elif command == "wmctrl" and "-b" in arguments:
            change, state = arguments[-1].split(",", 1)
            names = {f"_NET_WM_STATE_{item.upper()}" for item in state.split(",")}
            self.window_states = self.window_states | names if change == "add" else self.window_states - names
            output = b""
        elif command == "wmctrl" and "-e" in arguments:
            if not self.ignore_resize:
                _, _, _, width, height = arguments[-1].split(",")
                self.window_size = (int(width), int(height))
            output = b""
        elif command == "xdotool" and arguments[1] == "mousemove":
            if "--duration" in arguments or "--sync" in arguments:
                return subprocess.CompletedProcess(arguments, 1, stdout=b"")
            if "sleep" in arguments:
                if self.fail_drag:
                    return subprocess.CompletedProcess(arguments, 1, stdout=b"")
                arguments = arguments[:-2]
            self.pointer = (int(arguments[-2]), int(arguments[-1]))
            output = b""
        elif command == "xdotool" and arguments[1] == "getmouselocation":
            output = f"X={self.pointer[0]}\nY={self.pointer[1]}\n".encode()
        elif command == "xdotool" and arguments[1] == "click":
            if self.fail_click:
                return subprocess.CompletedProcess(arguments, 1, stdout=b"")
            output = b""
            if self.cancel_after_click:
                self.runtime_instance.cancel_active()
        elif command == "xdotool" and arguments[1:] == ["mousedown", "1"]:
            if self.fail_mouse_down:
                return subprocess.CompletedProcess(arguments, 1, stdout=b"")
            output = b""
            if self.cancel_after_press:
                self.runtime_instance.cancel_active()
        elif command == "xdotool" and arguments[1] == "keydown" and arguments[2] == self.fail_key:
            return subprocess.CompletedProcess(arguments, 1, stdout=b"")
        elif command == "xdotool" and arguments[1] == "keyup" and arguments[2] == self.fail_key_up:
            return subprocess.CompletedProcess(arguments, 1, stdout=b"")
        else:
            output = b""
        return subprocess.CompletedProcess(arguments, 0, stdout=output)

    def runtime(self):
        self.runtime_instance = DesktopRuntime(
            environ={"DISPLAY": ":synthetic", "XDG_SESSION_TYPE": "x11"},
            which=self.which,
            runner=self.run,
        )
        return self.runtime_instance


@unittest.skipUnless(sys.platform == "linux", "the X11 and Wayland runtime is only for Linux")
class DesktopRuntimeTests(unittest.TestCase):
    def test_capabilities_require_live_x11_tools_and_report_dimensions(self):
        fake = FakeDesktop()
        result = fake.runtime().capabilities(execution_enabled=True)
        self.assertEqual(result["display_server"], "x11")
        self.assertEqual(result["desktop_dimensions"], {"width": 1280, "height": 800})
        self.assertEqual(result["coordinate_space"], "x11-root-window-pixels")
        self.assertIsNone(result["display_scale"])
        self.assertTrue(result["screen_capture"])
        self.assertTrue(result["active_window"])
        self.assertTrue(result["mouse_control"])
        self.assertTrue(result["keyboard_control"])
        self.assertTrue(result["scrolling"])
        self.assertTrue(result["window_enumeration"])
        self.assertTrue(result["window_management"])

        no_input = FakeDesktop({"xdpyinfo", "import", "xprop"})
        limited = no_input.runtime().capabilities(execution_enabled=True)
        self.assertTrue(limited["screen_capture"])
        self.assertTrue(limited["active_window"])
        self.assertFalse(limited["mouse_control"])
        self.assertFalse(limited["keyboard_control"])
        self.assertFalse(limited["scrolling"])
        self.assertFalse(limited["window_management"])

    def test_wayland_never_falls_back_to_xwayland(self):
        fake = FakeDesktop()
        runtime = DesktopRuntime(
            environ={
                "DISPLAY": ":xwayland-synthetic",
                "WAYLAND_DISPLAY": "wayland-synthetic",
                "XDG_SESSION_TYPE": "wayland",
            },
            which=fake.which,
            runner=fake.run,
        )
        reported = runtime.capabilities(execution_enabled=True)
        self.assertEqual(reported["display_server"], "wayland")
        self.assertTrue(reported["portal_consent_required"])
        self.assertTrue(reported["mouse_control"])
        self.assertTrue(reported["screen_capture"])
        self.assertFalse(reported["active_window"])
        self.assertFalse(reported["window_management"])
        self.assertIsNone(reported["desktop_dimensions"])
        self.assertEqual(fake.calls, [])
        with self.assertRaisesRegex(RuntimeError, "consent-based portal"):
            runtime.execute("mouse_click", {
                "x": 1, "y": 1, "button": "left", "clicks": 1,
            })

    def test_capture_returns_bounded_jpeg_and_dimension_scaling_metadata(self):
        fake = FakeDesktop()
        result = fake.runtime().execute("capture_screen", {})
        self.assertEqual(result["content_type"], "image/jpeg")
        self.assertEqual(result["capture_source"], "x11")
        self.assertEqual((result["width"], result["height"]), (1280, 800))
        self.assertEqual((result["image_width"], result["image_height"]), (1024, 640))
        self.assertEqual(
            (result["image_to_coordinate_scale_x"], result["image_to_coordinate_scale_y"]),
            (0.8, 0.8),
        )
        self.assertIsNone(result["display_scale"])
        image = base64.b64decode(result["image_base64"], validate=True)
        self.assertLessEqual(len(image), 28 * 1024)
        command = next(args for args, _ in fake.calls if args[0].endswith("import"))
        self.assertIn("-window", command)
        self.assertIn("root", command)
        self.assertTrue(command[-1].endswith(":-"))
        self.assertFalse(any(arg.endswith(".jpg") or arg.endswith(".png") for arg in command))

    def test_active_window_is_sanitized_and_window_list_omits_titles(self):
        fake = FakeDesktop()
        runtime = fake.runtime()
        result = runtime.execute("get_active_window", {})
        self.assertEqual(result["window_id"], "0x00001234")
        self.assertEqual(result["title"], "Synthetic ✓ window")
        listed = runtime.execute("list_windows", {})["windows"]
        self.assertEqual(listed, [{
            "window_id": "0x00001234",
            "desktop": 0,
            "x": 10,
            "y": 20,
            "width": 640,
            "height": 480,
            "active": True,
        }])
        self.assertNotIn("title", listed[0])

    def test_pointer_click_and_double_click_are_bounded_and_verified(self):
        fake = FakeDesktop()
        runtime = fake.runtime()
        moved = runtime.execute("mouse_move", {"x": 40, "y": 50})
        self.assertEqual((moved["x"], moved["y"]), (40, 50))
        self.assertEqual(moved["verification"], "pointer_position")
        clicked = runtime.execute(
            "mouse_click", {"x": 41, "y": 51, "button": "left", "clicks": 2},
        )
        self.assertEqual(clicked["clicks"], 2)
        click_call = next(args for args, _ in fake.calls if "click" in args)
        self.assertEqual(click_call[-3:], ["--repeat", "2", "1"])
        self.assertTrue(any(args[1:] == ["mouseup", "1"] for args, _ in fake.calls))

        with self.assertRaisesRegex(RuntimeError, "outside"):
            runtime.execute(
                "mouse_click", {"x": 1280, "y": 50, "button": "left", "clicks": 1},
            )
        with self.assertRaisesRegex(RuntimeError, "outside"):
            runtime.execute("mouse_move", {"x": -1, "y": 0})

    def test_click_always_attempts_button_release_after_failure_or_cancellation(self):
        fake = FakeDesktop()
        runtime = fake.runtime()
        fake.fail_click = True
        with self.assertRaisesRegex(RuntimeError, "pointer click failed"):
            runtime.execute(
                "mouse_click", {"x": 20, "y": 30, "button": "left", "clicks": 1},
            )
        self.assertTrue(any(args[1:] == ["mouseup", "1"] for args, _ in fake.calls))

        fake.fail_click = False
        fake.cancel_after_click = True
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            runtime.execute(
                "mouse_click", {"x": 20, "y": 30, "button": "left", "clicks": 1},
            )
        self.assertEqual(
            sum(args[1:] == ["mouseup", "1"] for args, _ in fake.calls), 2,
        )

    def test_drag_always_releases_pointer_even_when_motion_fails(self):
        fake = FakeDesktop()
        runtime = fake.runtime()
        result = runtime.execute("mouse_drag", {
            "from_x": 10, "from_y": 20, "to_x": 100, "to_y": 120,
            "duration_ms": 250,
        })
        self.assertTrue(result["dragged"])
        self.assertTrue(any(args[1:] == ["mouseup", "1"] for args, _ in fake.calls))
        fake.fail_mouse_down = True
        with self.assertRaisesRegex(RuntimeError, "could not press"):
            runtime.execute("mouse_drag", {
                "from_x": 10, "from_y": 20, "to_x": 100, "to_y": 120,
                "duration_ms": 250,
            })
        self.assertTrue(any(args[1:] == ["mouseup", "1"] for args, _ in fake.calls))
        fake.fail_mouse_down = False
        fake.fail_drag = True
        with self.assertRaisesRegex(RuntimeError, "drag movement failed"):
            runtime.execute("mouse_drag", {
                "from_x": 10, "from_y": 20, "to_x": 100, "to_y": 120,
                "duration_ms": 250,
            })
        self.assertTrue(any(args[1:] == ["mouseup", "1"] for args, _ in fake.calls))

    def test_cancelled_drag_stops_and_releases_its_pointer_button(self):
        fake = FakeDesktop()
        runtime = fake.runtime()
        fake.cancel_after_press = True
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            runtime.execute("mouse_drag", {
                "from_x": 10, "from_y": 20, "to_x": 100, "to_y": 120,
                "duration_ms": 250,
            })
        self.assertTrue(any(args[1:] == ["mouseup", "1"] for args, _ in fake.calls))

    def test_scroll_uses_bounded_direct_calls(self):
        fake = FakeDesktop()
        result = fake.runtime().execute("scroll", {"delta_x": -120, "delta_y": 240})
        self.assertTrue(result["scrolled"])
        calls = [args for args, _ in fake.calls if "click" in args]
        self.assertIn(["/usr/bin/xdotool", "click", "--repeat", "2", "5"], calls)
        self.assertIn(["/usr/bin/xdotool", "click", "--repeat", "1", "6"], calls)

    def test_keyboard_text_requires_safe_accessibility_focus(self):
        fake = FakeDesktop()
        runtime = fake.runtime()
        with patch.object(DesktopRuntime, "_accessibility_available", return_value=True):
            with patch.object(
                DesktopRuntime, "_focused_field", return_value=None,
            ):
                with self.assertRaisesRegex(RuntimeError, "focused control"):
                    runtime.execute("keyboard_type", {"text": "synthetic text"})
        self.assertFalse(any("type" in args for args, _ in fake.calls))

        with patch.object(DesktopRuntime, "_accessibility_available", return_value=True):
            with patch.object(
                DesktopRuntime, "_focused_field", return_value=object(),
            ):
                result = runtime.execute("keyboard_type", {"text": "synthetic text"})
        self.assertEqual(result["characters_typed"], len("synthetic text"))
        command = next(args for args, _ in fake.calls if "type" in args)
        self.assertEqual(command[-1], "synthetic text")
        with self.assertRaisesRegex(RuntimeError, "credentials"):
            with patch.object(DesktopRuntime, "_accessibility_available", return_value=True):
                with patch.object(
                    DesktopRuntime, "_focused_field", return_value=object(),
                ):
                    runtime.execute("keyboard_type", {"text": "API key: synthetic"})

    def test_typing_stops_when_the_focus_moves(self):
        for later in (None, "another field"):
            fake = FakeDesktop()
            with patch.object(DesktopRuntime, "_accessibility_available", return_value=True), \
                    patch.object(DesktopRuntime, "_focused_field", side_effect=["field", "field", later]):
                with self.assertRaisesRegex(RuntimeError, "stopped after 40 characters"):
                    fake.runtime().execute("keyboard_type", {"text": "x" * 70})
            self.assertEqual([args[-1] for args, _ in fake.calls if "type" in args], ["x" * 20] * 2)

    def test_accessibility_text_gate_rejects_protected_and_sensitive_fields(self):
        class StateSet:
            def __init__(self, states):
                self.states = set(states)

            def contains(self, state):
                return state in self.states

        class Accessible:
            def __init__(self, *, role="entry", name="", states=(), children=()):
                self.role = role
                self.name = name
                self.states = StateSet(states)
                self.children = list(children)

            def get_state_set(self):
                return self.states

            def get_role_name(self):
                return self.role

            def get_name(self):
                return self.name

            def get_child_count(self):
                return len(self.children)

            def get_child_at_index(self, index):
                return self.children[index]

        # The real interface has no state for protected fields; their role says it.
        class Atspi:
            class StateType:
                ACTIVE, FOCUSED, EDITABLE = "active", "focused", "editable"

        def safe(*windows):
            Atspi.get_desktop = staticmethod(lambda _index: Accessible(role="desktop frame", children=[
                Accessible(role="application", children=windows)]))
            with patch.object(DesktopRuntime, "_atspi", return_value=Atspi):
                return DesktopRuntime._focused_text_input_is_safe()

        def window(*children, states=("active",)):
            return Accessible(role="frame", states=states, children=children)

        ready = {"focused", "editable"}
        search = Accessible(name="Search", states=ready)
        self.assertTrue(safe(window(search)))
        self.assertFalse(safe(window(Accessible(role="password text", states=ready))))
        self.assertFalse(safe(window(Accessible(name="Verification code", states=ready))))
        self.assertFalse(safe(window(Accessible(name="Editor", states={"focused"}))))
        self.assertFalse(safe(window(Accessible(name="Search", states={"editable"}))))
        # A window in the background remembers its focus, but does not get the keys.
        self.assertFalse(safe(window(search, states=())))
        self.assertTrue(safe(window(Accessible(role="password text", states=ready), states=()), window(search)))
        self.assertFalse(safe(window(search, Accessible(role="password text", states=ready))))

    def test_keyboard_shortcut_releases_pressed_keys_after_failure(self):
        fake = FakeDesktop()
        runtime = fake.runtime()
        fake.fail_key = "ctrl"
        with self.assertRaisesRegex(RuntimeError, "key press failed"):
            runtime.execute("keyboard_shortcut", {"keys": ["CTRL", "L"]})
        self.assertTrue(any(args[1:] == ["keyup", "ctrl"] for args, _ in fake.calls))

        fake.fail_key = "l"
        with self.assertRaisesRegex(RuntimeError, "key press failed"):
            runtime.execute("keyboard_shortcut", {"keys": ["CTRL", "L"]})
        self.assertTrue(any(args[1:] == ["keyup", "l"] for args, _ in fake.calls))

        fake.fail_key = None
        result = runtime.execute("keyboard_shortcut", {"keys": ["CTRL", "L"]})
        self.assertTrue(result["sent"])
        self.assertTrue(any(args[1:] == ["keyup", "l"] for args, _ in fake.calls))

    def test_shortcut_attempts_all_key_releases_after_one_release_fails(self):
        fake = FakeDesktop()
        runtime = fake.runtime()
        fake.fail_key_up = "l"
        with self.assertRaisesRegex(RuntimeError, "key release"):
            runtime.execute("keyboard_shortcut", {"keys": ["CTRL", "L"]})
        releases = [
            args[2] for args, _ in fake.calls
            if args[1] == "keyup"
        ]
        self.assertEqual(releases, ["l", "ctrl"])

    def test_window_actions_report_only_verified_changes(self):
        fake = FakeDesktop()
        runtime = fake.runtime()
        focused = runtime.execute("focus_window", {"window_id": "0x1234"})
        self.assertTrue(focused["verified"])
        minimized = runtime.execute("minimize_window", {"window_id": "0x1234"})
        self.assertTrue(minimized["verified"])
        maximized = runtime.execute("maximize_window", {"window_id": "0x1234"})
        self.assertTrue(maximized["verified"])
        resized = runtime.execute(
            "resize_window", {"window_id": "0x1234", "width": 800, "height": 600},
        )
        self.assertTrue(resized["verified"])

        fake.ignore_resize = True
        with self.assertRaisesRegex(RuntimeError, "did not verify"):
            runtime.execute(
                "resize_window", {"window_id": "0x1234", "width": 900, "height": 700},
            )
        with self.assertRaisesRegex(RuntimeError, "no longer available"):
            runtime.execute("focus_window", {"window_id": "0xdead"})

    def test_wayland_runtime_uses_only_mocked_portal_client(self):
        fake = FakeDesktop()
        runtime = DesktopRuntime(
            environ={"WAYLAND_DISPLAY": "wayland-synthetic"},
            which=fake.which,
            runner=fake.run,
        )

        class Portal:
            async def execute(self, action, parameters, *, text_input_allowed):
                return {
                    "action": action,
                    "portal": True,
                    "consent_required": True,
                }

        with patch("local_agent.wayland_portal.WaylandPortal", return_value=Portal()):
            result = asyncio.run(runtime.execute_async(
                "mouse_click",
                {"x": 10, "y": 20, "button": "left", "clicks": 1},
            ))
        self.assertTrue(result["portal"])
        self.assertEqual(fake.calls, [])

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
