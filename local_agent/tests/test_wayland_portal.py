import asyncio
from io import BytesIO
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from dbus_next import Message, MessageType, Variant

from local_agent.wayland_portal import (
    PORTAL_BUS,
    PORTAL_PATH,
    REMOTE_DESKTOP,
    REQUEST_INTERFACE,
    SCREENCAST,
    SCREENSHOT,
    SESSION_INTERFACE,
    PortalError,
    WaylandPortal,
    capture_screen,
)


class FakePortalBus:
    def __init__(self, *, deny_member=None, fail_notify=None, screenshot_uri=None):
        self.unique_name = ":1.88"
        self.portal_owner = ":1.99"
        self.connected = True
        self.handlers = []
        self.calls = []
        self.selected_devices = 0
        self.deny_member = deny_member
        self.fail_notify = fail_notify
        self.screenshot_uri = screenshot_uri
        self.spoof_response = False
        self.button_pressed = asyncio.Event()

    async def connect(self):
        return self

    def add_message_handler(self, handler):
        self.handlers.append(handler)

    def remove_message_handler(self, handler):
        self.handlers.remove(handler)

    def disconnect(self):
        self.connected = False

    def _emit_response(self, path, code, results, *, sender=None):
        signal = Message.new_signal(
            path,
            REQUEST_INTERFACE,
            "Response",
            "ua{sv}",
            [code, results],
        )
        signal.sender = sender or self.portal_owner
        for handler in list(self.handlers):
            handler(signal)

    async def call(self, message):
        self.calls.append(message)
        if message.member == "GetNameOwner":
            return Message(
                message_type=MessageType.METHOD_RETURN,
                reply_serial=1,
                signature="s",
                body=[self.portal_owner],
            )
        if message.destination != PORTAL_BUS:
            return Message(message_type=MessageType.METHOD_RETURN, reply_serial=1)
        if message.interface == SESSION_INTERFACE and message.member == "Close":
            return Message(message_type=MessageType.METHOD_RETURN, reply_serial=1)
        if message.member.startswith("Notify"):
            if message.member == "NotifyPointerMotionAbsolute":
                observed = tuple(message.body[2:])
            elif message.member in {"NotifyPointerButton", "NotifyKeyboardKeysym"}:
                observed = tuple(message.body[-2:])
            else:
                observed = message.body[-1]
            if self.fail_notify == (message.member, observed):
                return Message(
                    message_type=MessageType.ERROR,
                    reply_serial=1,
                    error_name="org.test.Failed",
                    signature="s",
                    body=["synthetic"],
                )
            if (message.member == "NotifyPointerButton"
                    and message.body[-1] == 1):
                self.button_pressed.set()
            return Message(message_type=MessageType.METHOD_RETURN, reply_serial=1)

        options = message.body[-1]
        token = options["handle_token"].value
        sender = self.unique_name.removeprefix(":").replace(".", "_")
        request_path = f"{PORTAL_PATH}/request/{sender}/{token}"
        response_code = 0
        if message.member == "CreateSession":
            session_token = options["session_handle_token"].value
            results = {
                "session_handle": Variant(
                    "s", f"{PORTAL_PATH}/session/{sender}/{session_token}",
                ),
            }
        elif message.member == "SelectDevices":
            self.selected_devices = options["types"].value
            results = {}
        elif message.member == "SelectSources":
            results = {}
        elif message.member == "Start":
            if self.deny_member == "Start":
                response_code = 1
                results = {}
            else:
                results = {
                    "devices": Variant("u", self.selected_devices),
                    "streams": Variant("a(ua{sv})", [
                        [7, {"size": Variant("(ii)", [800, 600])}],
                    ]),
                }
        elif message.member == "Screenshot":
            if self.deny_member == "Screenshot":
                response_code = 1
                results = {}
            else:
                results = {
                    "uri": Variant("s", self.screenshot_uri),
                }
        else:
            raise AssertionError(f"Unexpected mocked portal method: {message.member}")

        if self.spoof_response:
            spoof_results = {}
            if message.member == "Start":
                spoof_results = {
                    "devices": Variant("u", self.selected_devices),
                    "streams": Variant("a(ua{sv})", [
                        [7, {"size": Variant("(ii)", [800, 600])}],
                    ]),
                }
            elif message.member == "CreateSession":
                spoof_results = results
            elif message.member == "Screenshot":
                spoof_results = {
                    "uri": Variant("s", self.screenshot_uri),
                }
            self._emit_response(
                request_path, 0, spoof_results, sender=":1.666",
            )
        # Emit the legitimate response after the forged one, proving that
        # only a response from the portal owner can resolve the request.
        self._emit_response(request_path, response_code, results)

        return Message(
            message_type=MessageType.METHOD_RETURN,
            reply_serial=1,
            signature="o",
            body=[request_path],
        )


@unittest.skipUnless(sys.platform == "linux", "portals are only for Linux")
class WaylandPortalTests(unittest.IsolatedAsyncioTestCase):
    async def test_pointer_drag_uses_screen_cast_portal_and_releases_button(self):
        bus = FakePortalBus()
        portal = WaylandPortal(bus_factory=lambda **_kwargs: bus)
        result = await portal.execute("mouse_drag", {
            "from_x": 10, "from_y": 20, "to_x": 400, "to_y": 300,
            "duration_ms": 100,
        })
        self.assertEqual(result["verification"], "portal_accepted")
        self.assertIn(SCREENCAST, [call.interface for call in bus.calls])
        self.assertNotIn("ConnectToEIS", [call.member for call in bus.calls])
        pointer_events = [
            call for call in bus.calls
            if call.interface == REMOTE_DESKTOP and call.member == "NotifyPointerButton"
        ]
        self.assertEqual([event.body[-1] for event in pointer_events], [1, 0])
        self.assertIsNone(portal.session_handle)

    async def test_user_consent_denial_sends_no_input(self):
        bus = FakePortalBus(deny_member="Start")
        portal = WaylandPortal(bus_factory=lambda **_kwargs: bus)
        with self.assertRaisesRegex(PortalError, "cancelled by the user"):
            await portal.execute("mouse_click", {
                "x": 1, "y": 2, "button": "left", "clicks": 1,
            })
        self.assertFalse(any(call.member.startswith("Notify") for call in bus.calls))
        self.assertIsNone(portal.session_handle)

    async def test_forged_response_cannot_override_portal_consent_denial(self):
        bus = FakePortalBus(deny_member="Start")
        bus.spoof_response = True
        portal = WaylandPortal(bus_factory=lambda **_kwargs: bus)
        with self.assertRaisesRegex(PortalError, "cancelled by the user"):
            await portal.execute("mouse_click", {
                "x": 1, "y": 2, "button": "left", "clicks": 1,
            })
        self.assertFalse(any(call.member.startswith("Notify") for call in bus.calls))
        self.assertIsNone(portal.session_handle)

    async def test_out_of_bounds_pointer_is_rejected_after_consent_and_before_input(self):
        bus = FakePortalBus()
        portal = WaylandPortal(bus_factory=lambda **_kwargs: bus)
        with self.assertRaisesRegex(PortalError, "monitor bounds"):
            await portal.execute("mouse_move", {"x": 800, "y": 599})
        self.assertFalse(any(call.member.startswith("Notify") for call in bus.calls))

    async def test_drag_failure_releases_the_pressed_pointer_button(self):
        bus = FakePortalBus(
            fail_notify=("NotifyPointerMotionAbsolute", (7, 400.0, 300.0)),
        )
        portal = WaylandPortal(bus_factory=lambda **_kwargs: bus)
        with self.assertRaisesRegex(PortalError, "NotifyPointerMotionAbsolute failed"):
            await portal.execute("mouse_drag", {
                "from_x": 10, "from_y": 20, "to_x": 400, "to_y": 300,
                "duration_ms": 0,
            })
        states = [
            call.body[-1] for call in bus.calls
            if call.member == "NotifyPointerButton"
        ]
        self.assertEqual(states, [1, 0])

    async def test_cancelled_drag_releases_button_and_closes_portal_session(self):
        bus = FakePortalBus()
        portal = WaylandPortal(bus_factory=lambda **_kwargs: bus)
        task = asyncio.create_task(portal.execute("mouse_drag", {
            "from_x": 10, "from_y": 20, "to_x": 400, "to_y": 300,
            "duration_ms": 2500,
        }))
        await asyncio.wait_for(bus.button_pressed.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        states = [
            call.body[-1] for call in bus.calls
            if call.member == "NotifyPointerButton"
        ]
        self.assertEqual(states, [1, 0])
        self.assertIsNone(portal.session_handle)
        self.assertFalse(bus.connected)

    async def test_pointer_and_text_key_releases_are_attempted_after_press_errors(self):
        for member, observed, action, parameters, allowed in (
            (
                "NotifyPointerButton", (0x110, 1), "mouse_click",
                {"x": 10, "y": 20, "button": "left", "clicks": 1}, None,
            ),
            (
                "NotifyKeyboardKeysym", (ord("x"), 1), "keyboard_type",
                {"text": "x"}, lambda: True,
            ),
        ):
            with self.subTest(member=member):
                bus = FakePortalBus(fail_notify=(member, observed))
                portal = WaylandPortal(bus_factory=lambda **_kwargs: bus)
                with self.assertRaises(PortalError):
                    await portal.execute(
                        action, parameters, text_input_allowed=allowed,
                    )
                states = [
                    call.body[-1] for call in bus.calls if call.member == member
                ]
                self.assertEqual(states, [1, 0])

    async def test_keyboard_shortcut_releases_modifiers_when_key_press_fails(self):
        bus = FakePortalBus(
            fail_notify=("NotifyKeyboardKeysym", (ord("l"), 1)),
        )
        portal = WaylandPortal(bus_factory=lambda **_kwargs: bus)
        with self.assertRaisesRegex(PortalError, "NotifyKeyboardKeysym failed"):
            await portal.execute(
                "keyboard_shortcut", {"keys": ["CTRL", "L"]},
            )
        key_events = [
            (call.body[-2], call.body[-1]) for call in bus.calls
            if call.member == "NotifyKeyboardKeysym"
        ]
        self.assertEqual(
            key_events,
            [(0xFFE3, 1), (ord("l"), 1), (ord("l"), 0), (0xFFE3, 0)],
        )

    async def test_keyboard_shortcut_attempts_all_releases_when_one_fails(self):
        bus = FakePortalBus(
            fail_notify=("NotifyKeyboardKeysym", (ord("l"), 0)),
        )
        portal = WaylandPortal(bus_factory=lambda **_kwargs: bus)
        with self.assertRaisesRegex(PortalError, "release every pressed key"):
            await portal.execute(
                "keyboard_shortcut", {"keys": ["CTRL", "L"]},
            )
        key_events = [
            (call.body[-2], call.body[-1]) for call in bus.calls
            if call.member == "NotifyKeyboardKeysym"
        ]
        self.assertEqual(
            key_events,
            [(0xFFE3, 1), (ord("l"), 1), (ord("l"), 0), (0xFFE3, 0)],
        )
        self.assertIsNone(portal.session_handle)

    async def test_screenshot_portal_is_interactive_and_returns_local_bytes(self):
        with tempfile.TemporaryDirectory() as root:
            image_path = Path(root) / "synthetic.png"
            from PIL import Image
            Image.new("RGB", (320, 200), (1, 2, 3)).save(image_path, format="PNG")
            bus = FakePortalBus(screenshot_uri=image_path.as_uri())
            with patch(
                "local_agent.wayland_portal.MessageBus",
                side_effect=lambda **_kwargs: bus,
            ):
                data = await capture_screen()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
            request = next(call for call in bus.calls if call.member == "Screenshot")
            self.assertTrue(request.body[-1]["interactive"].value)
            self.assertFalse(bus.connected)

    async def test_screenshot_rejects_non_local_portal_uris(self):
        bus = FakePortalBus(screenshot_uri="https://127.0.0.1/private.png")
        with patch(
            "local_agent.wayland_portal.MessageBus",
            side_effect=lambda **_kwargs: bus,
        ):
            with self.assertRaisesRegex(PortalError, "non-local"):
                await capture_screen()
        self.assertFalse(bus.connected)

    async def test_forged_screenshot_response_cannot_override_portal_denial(self):
        with tempfile.TemporaryDirectory() as root:
            image_path = Path(root) / "synthetic.png"
            from PIL import Image
            Image.new("RGB", (320, 200), (1, 2, 3)).save(image_path, format="PNG")
            bus = FakePortalBus(
                deny_member="Screenshot",
                screenshot_uri=image_path.as_uri(),
            )
            bus.spoof_response = True
            with patch(
                "local_agent.wayland_portal.MessageBus",
                side_effect=lambda **_kwargs: bus,
            ):
                with self.assertRaisesRegex(PortalError, "cancelled by the user"):
                    await capture_screen()
            self.assertFalse(bus.connected)


if __name__ == "__main__":
    unittest.main()
