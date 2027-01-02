"""Consent-gated Linux desktop operations through XDG Desktop Portals.

No compositor-private interface, XWayland fallback, or direct input device is
used. A short-lived RemoteDesktop session is created for each input command;
the portal presents its normal consent UI before any event is sent.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus
from dbus_next.constants import BusType

from .desktop_runtime import typing_parts


PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
REMOTE_DESKTOP = "org.freedesktop.portal.RemoteDesktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"
SCREENSHOT = "org.freedesktop.portal.Screenshot"
REQUEST_INTERFACE = "org.freedesktop.portal.Request"
SESSION_INTERFACE = "org.freedesktop.portal.Session"
DBUS_SERVICE = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"
DBUS_INTERFACE = "org.freedesktop.DBus"
MAX_PORTAL_IMAGE_BYTES = 25 * 1024 * 1024
PORTAL_TIMEOUT_SECONDS = 24


class PortalError(RuntimeError):
    """Portal availability, consent, or operation failure."""


@dataclass(frozen=True)
class PortalScreenshot:
    data: bytes
    width: int
    height: int


class _PortalRequests:
    """Correlate portal Request responses without introspecting the service."""

    def __init__(self, bus_factory=None):
        self.bus_factory = bus_factory or MessageBus
        self.bus = None
        self.portal_owner = None
        self.pending = {}
        self.handler_installed = False

    async def connect(self):
        if self.bus is not None:
            raise PortalError("Portal connection is already initialized.")
        try:
            self.bus = await self.bus_factory(
                bus_type=BusType.SESSION,
                negotiate_unix_fd=True,
            ).connect()
            if not self.bus.unique_name:
                raise PortalError("The portal connection is invalid.")
            # The bus starts the portal on first use. Until then the name has no owner.
            await self._dbus_call("StartServiceByName", "su", [PORTAL_BUS, 0])
            owner_reply = await self._dbus_call(
                "GetNameOwner", "s", [PORTAL_BUS],
            )
            if (
                len(owner_reply.body) != 1
                or not isinstance(owner_reply.body[0], str)
                or not owner_reply.body[0].startswith(":")
            ):
                raise PortalError("The desktop portal owner is invalid.")
            self.portal_owner = owner_reply.body[0]
        except asyncio.CancelledError:
            await self.close()
            raise
        except Exception as exc:
            await self.close()
            if isinstance(exc, PortalError):
                raise
            raise PortalError("The user desktop portal is unavailable.") from exc
        self.bus.add_message_handler(self._on_message)
        self.handler_installed = True

    async def request(self, interface, method, signature, positional, options):
        if self.bus is None or not self.bus.unique_name:
            raise PortalError("The desktop portal is not connected.")

        token = "nex_" + secrets.token_hex(12)
        sender = self.bus.unique_name.removeprefix(":").replace(".", "_")
        request_path = f"{PORTAL_PATH}/request/{sender}/{token}"
        request_options = {
            "handle_token": Variant("s", token),
            **options,
        }
        future = asyncio.get_running_loop().create_future()
        self.pending[request_path] = future
        match_rule = (
            "type='signal',"
            f"sender='{PORTAL_BUS}',"
            f"path='{request_path}',"
            f"interface='{REQUEST_INTERFACE}',"
            "member='Response'"
        )
        try:
            await self._dbus_call("AddMatch", "s", [match_rule])
            reply = await self.bus.call(Message(
                destination=PORTAL_BUS,
                path=PORTAL_PATH,
                interface=interface,
                member=method,
                signature=signature,
                body=[*positional, request_options],
            ))
            self._check_reply(reply, method)
            if not reply.body or reply.body[0] != request_path:
                raise PortalError(f"{method} returned an invalid request handle.")

            code, results = await asyncio.wait_for(
                future, timeout=PORTAL_TIMEOUT_SECONDS,
            )
            if code == 1:
                raise PortalError("Desktop access was cancelled by the user.")
            if code != 0:
                raise PortalError(f"{method} was not approved by the desktop portal.")
            if not isinstance(results, dict):
                raise PortalError(f"{method} returned an invalid response.")
            return results
        except asyncio.TimeoutError as exc:
            raise PortalError(f"{method} did not receive consent in time.") from exc
        finally:
            self.pending.pop(request_path, None)
            try:
                await self._dbus_call("RemoveMatch", "s", [match_rule])
            except Exception:
                pass

    async def call(self, interface, method, signature, body, *, path=PORTAL_PATH):
        if self.bus is None:
            raise PortalError("The desktop portal is not connected.")
        reply = await self.bus.call(Message(
            destination=PORTAL_BUS,
            path=path,
            interface=interface,
            member=method,
            signature=signature,
            body=body,
        ))
        self._check_reply(reply, method)
        return reply

    async def _dbus_call(self, method, signature, body):
        if self.bus is None:
            raise PortalError("The session bus is not connected.")
        reply = await self.bus.call(Message(
            destination=DBUS_SERVICE,
            path=DBUS_PATH,
            interface=DBUS_INTERFACE,
            member=method,
            signature=signature,
            body=body,
        ))
        self._check_reply(reply, f"D-Bus {method}")
        return reply

    @staticmethod
    def _check_reply(reply, method):
        if reply is None:
            raise PortalError(f"{method} returned no response.")
        if reply.message_type == MessageType.ERROR:
            # Do not include portal error details or caller data in logs/results.
            raise PortalError(f"{method} failed in the desktop portal.")

    def _on_message(self, message):
        if (
            message.message_type != MessageType.SIGNAL
            or message.interface != REQUEST_INTERFACE
            or message.member != "Response"
            or message.path not in self.pending
            or message.sender != self.portal_owner
            or len(message.body) != 2
        ):
            return None
        code, results = message.body
        future = self.pending[message.path]
        if type(code) is int and isinstance(results, dict) and not future.done():
            future.set_result((code, results))
        return True

    async def close(self):
        for future in self.pending.values():
            if not future.done():
                future.cancel()
        self.pending.clear()
        if self.bus is not None:
            if self.handler_installed:
                self.bus.remove_message_handler(self._on_message)
                self.handler_installed = False
            try:
                self.bus.disconnect()
            except Exception:
                pass
            self.bus = None
        self.portal_owner = None


class WaylandPortal:
    """Use RemoteDesktop and ScreenCast portals for one approved action."""

    _BUTTONS = {"left": 0x110, "right": 0x111, "middle": 0x112}
    _KEYSYMS = {
        "CTRL": 0xFFE3,
        "SHIFT": 0xFFE1,
        "ALT": 0xFFE9,
        "TAB": 0xFF09,
        "ENTER": 0xFF0D,
        "ESC": 0xFF1B,
        "SPACE": 0x20,
        "BACKSPACE": 0xFF08,
        "DELETE": 0xFFFF,
        "HOME": 0xFF50,
        "END": 0xFF57,
        "LEFT": 0xFF51,
        "UP": 0xFF52,
        "RIGHT": 0xFF53,
        "DOWN": 0xFF54,
        "PAGEUP": 0xFF55,
        "PAGEDOWN": 0xFF56,
        "FIND": 0xFF68,
        "L": ord("l"),
        "T": ord("t"),
        "W": ord("w"),
        "F": ord("f"),
        "A": ord("a"),
        "C": ord("c"),
        "V": ord("v"),
        "S": ord("s"),
        "R": ord("r"),
        "Z": ord("z"),
        "Y": ord("y"),
    }
    _SHORTCUTS = {
        ("CTRL", "L"), ("CTRL", "F"), ("CTRL", "T"), ("CTRL", "W"),
        ("CTRL", "TAB"), ("CTRL", "SHIFT", "TAB"), ("ALT", "TAB"),
        ("CTRL", "A"),
        ("CTRL", "Z"), ("CTRL", "Y"), ("TAB",), ("SHIFT", "TAB"),
        ("ENTER",), ("ESC",), ("LEFT",), ("RIGHT",), ("UP",), ("DOWN",),
        ("HOME",), ("END",), ("PAGEUP",), ("PAGEDOWN",),
    }

    def __init__(self, *, bus_factory=None, timeout=PORTAL_TIMEOUT_SECONDS):
        if type(timeout) not in (int, float) or not 0 < timeout <= 25:
            raise ValueError("Portal timeout is outside its permitted range.")
        self.timeout = timeout
        self.requests = _PortalRequests(bus_factory)
        self.session_handle = None
        self.stream_id = None
        self.width = None
        self.height = None

    async def execute(self, action, parameters, *, text_input_allowed=None):
        if action not in {
            "mouse_move", "mouse_click", "mouse_drag", "scroll",
            "keyboard_type", "keyboard_shortcut",
        }:
            raise PortalError("This action is not supported by the Wayland portal.")
        needs_pointer = action in {"mouse_move", "mouse_click", "mouse_drag", "scroll"}
        needs_monitor = action in {"mouse_move", "mouse_click", "mouse_drag"}
        try:
            async with asyncio.timeout(self.timeout):
                await self._start(pointer=needs_pointer, keyboard=not needs_pointer,
                                  monitor=needs_monitor)
                if action == "mouse_move":
                    self._check_coordinate(parameters["x"], parameters["y"])
                    await self._move(parameters["x"], parameters["y"])
                    return {
                        "x": parameters["x"], "y": parameters["y"],
                        "moved": True, "capture_source": "wayland-portal",
                        "verification": "portal_accepted",
                        "coordinate_space": "selected-monitor-logical-pixels",
                        "coordinate_dimensions": {
                            "width": self.width, "height": self.height,
                        },
                        "display_scale": None,
                    }
                if action == "mouse_click":
                    self._check_coordinate(parameters["x"], parameters["y"])
                    await self._move(parameters["x"], parameters["y"])
                    await self._click(parameters["button"], parameters["clicks"])
                    return {
                        "x": parameters["x"], "y": parameters["y"],
                        "clicked": True, "clicks": parameters["clicks"],
                        "capture_source": "wayland-portal",
                        "verification": "portal_accepted",
                        "coordinate_dimensions": {
                            "width": self.width, "height": self.height,
                        },
                        "display_scale": None,
                    }
                if action == "mouse_drag":
                    self._check_coordinate(parameters["from_x"], parameters["from_y"])
                    self._check_coordinate(parameters["to_x"], parameters["to_y"])
                    await self._drag(parameters)
                    return {
                        "from_x": parameters["from_x"], "from_y": parameters["from_y"],
                        "to_x": parameters["to_x"], "to_y": parameters["to_y"],
                        "dragged": True, "capture_source": "wayland-portal",
                        "verification": "portal_accepted",
                        "coordinate_dimensions": {
                            "width": self.width, "height": self.height,
                        },
                        "display_scale": None,
                    }
                if action == "scroll":
                    await self.requests.call(
                        REMOTE_DESKTOP, "NotifyPointerAxis", "oa{sv}dd",
                        [
                            self.session_handle,
                            {"finish": Variant("b", True)},
                            float(parameters["delta_x"]),
                            float(parameters["delta_y"]),
                        ],
                    )
                    return {
                        "delta_x": parameters["delta_x"],
                        "delta_y": parameters["delta_y"],
                        "scrolled": True, "capture_source": "wayland-portal",
                        "verification": "portal_accepted",
                    }
                if action == "keyboard_shortcut":
                    await self._shortcut(parameters["keys"])
                    return {
                        "keys": parameters["keys"], "sent": True,
                        "capture_source": "wayland-portal",
                        "verification": "portal_accepted",
                    }
                if not callable(text_input_allowed) or not text_input_allowed():
                    raise PortalError(
                        "Typing is blocked because the focused control could not be "
                        "verified as a non-sensitive editable field."
                    )
                await self._type_text(parameters["text"], text_input_allowed)
                return {
                    "characters_typed": len(parameters["text"]),
                    "capture_source": "wayland-portal",
                    "verification": "portal_accepted",
                }
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            raise PortalError("Wayland portal action exceeded its time limit.") from exc
        finally:
            await self.close()

    async def _start(self, *, pointer, keyboard, monitor):
        await self.requests.connect()
        try:
            created = await self.requests.request(
                REMOTE_DESKTOP,
                "CreateSession",
                "a{sv}",
                [],
                {
                    "session_handle_token": Variant(
                        "s", self._token(),
                    ),
                },
            )
            handle = created.get("session_handle")
            # The specification declares this path as a string and keeps it so for compatibility.
            if (not isinstance(handle, Variant) or handle.signature not in {"s", "o"}
                    or not str(handle.value).startswith(PORTAL_PATH + "/session/")):
                raise PortalError("The desktop portal returned an invalid session.")
            self.session_handle = handle.value

            device_types = (2 if pointer else 0) | (1 if keyboard else 0)
            selected = await self.requests.request(
                REMOTE_DESKTOP,
                "SelectDevices",
                "oa{sv}",
                [self.session_handle],
                {"types": Variant("u", device_types)},
            )
            if selected:
                raise PortalError("The desktop portal returned invalid device options.")

            if monitor:
                await self.requests.request(
                    SCREENCAST,
                    "SelectSources",
                    "oa{sv}",
                    [self.session_handle],
                    {
                        "types": Variant("u", 1),
                        "multiple": Variant("b", False),
                        "cursor_mode": Variant("u", 1),
                    },
                )

            started = await self.requests.request(
                REMOTE_DESKTOP,
                "Start",
                "osa{sv}",
                [self.session_handle, ""],
                {},
            )
            granted = started.get("devices")
            if not isinstance(granted, Variant) or granted.signature != "u":
                raise PortalError("The desktop portal did not confirm granted devices.")
            if granted.value & device_types != device_types:
                raise PortalError("The requested desktop input was not granted.")

            if monitor:
                stream = self._stream(started.get("streams"))
                if stream is None:
                    raise PortalError(
                        "The portal did not provide a supported monitor coordinate space."
                    )
                self.stream_id, self.width, self.height = stream
        except Exception:
            await self.close()
            raise

    @staticmethod
    def _stream(value):
        if isinstance(value, Variant):
            value = value.value
        if not isinstance(value, (list, tuple)) or len(value) != 1:
            return None
        item = value[0]
        if not isinstance(item, (list, tuple)) or len(item) != 2 or type(item[0]) is not int:
            return None
        properties = item[1]
        if isinstance(properties, Variant):
            properties = properties.value
        if not isinstance(properties, dict):
            return None
        size = properties.get("size")
        if isinstance(size, Variant):
            size = size.value
        if (not isinstance(size, (list, tuple)) or len(size) != 2
                or any(type(dimension) is not int or dimension <= 0 for dimension in size)):
            return None
        return item[0], size[0], size[1]

    def _check_coordinate(self, x, y):
        if (type(x) is not int or type(y) is not int
                or self.width is None or self.height is None
                or not 0 <= x < self.width or not 0 <= y < self.height):
            raise PortalError("Pointer coordinates are outside the consented monitor bounds.")

    async def _move(self, x, y):
        await self.requests.call(
            REMOTE_DESKTOP,
            "NotifyPointerMotionAbsolute",
            "oa{sv}udd",
            [self.session_handle, {}, self.stream_id, float(x), float(y)],
        )

    async def _click(self, button, clicks):
        code = self._BUTTONS[button]
        for _ in range(clicks):
            pressed = True
            try:
                await self.requests.call(
                    REMOTE_DESKTOP, "NotifyPointerButton", "oa{sv}iu",
                    [self.session_handle, {}, code, 1],
                )
            finally:
                if pressed:
                    await self.requests.call(
                        REMOTE_DESKTOP, "NotifyPointerButton", "oa{sv}iu",
                        [self.session_handle, {}, code, 0],
                    )

    async def _drag(self, parameters):
        button = self._BUTTONS["left"]
        await self._move(parameters["from_x"], parameters["from_y"])
        pressed = True
        try:
            await self.requests.call(
                REMOTE_DESKTOP, "NotifyPointerButton", "oa{sv}iu",
                [self.session_handle, {}, button, 1],
            )
            steps = max(1, min(20, (parameters["duration_ms"] + 99) // 100))
            duration = parameters["duration_ms"] / 1000
            for step in range(1, steps + 1):
                fraction = step / steps
                x = round(parameters["from_x"] + (
                    parameters["to_x"] - parameters["from_x"]
                ) * fraction)
                y = round(parameters["from_y"] + (
                    parameters["to_y"] - parameters["from_y"]
                ) * fraction)
                await self._move(x, y)
                if duration:
                    await asyncio.sleep(duration / steps)
        finally:
            if pressed:
                await self.requests.call(
                    REMOTE_DESKTOP, "NotifyPointerButton", "oa{sv}iu",
                    [self.session_handle, {}, button, 0],
                )

    async def _shortcut(self, keys):
        if not isinstance(keys, list) or tuple(keys) not in self._SHORTCUTS:
            raise PortalError("Keyboard shortcut is not allowlisted.")
        keysyms = [self._KEYSYMS[key] for key in keys]
        pressed = []
        try:
            for keysym in keysyms:
                pressed.append(keysym)
                await self.requests.call(
                    REMOTE_DESKTOP, "NotifyKeyboardKeysym", "oa{sv}iu",
                    [self.session_handle, {}, keysym, 1],
                )
        finally:
            release_error = None
            for keysym in reversed(pressed):
                try:
                    await self.requests.call(
                        REMOTE_DESKTOP, "NotifyKeyboardKeysym", "oa{sv}iu",
                        [self.session_handle, {}, keysym, 0],
                    )
                except Exception as exc:
                    if release_error is None:
                        release_error = exc
            if release_error is not None:
                raise PortalError(
                    "Wayland portal could not release every pressed key."
                ) from release_error

    async def _type_text(self, text, allowed):
        checks, position = set(), 0
        for part in typing_parts(text):
            checks.add(position)
            position += len(part)
        for position, character in enumerate(text):
            if position and position in checks:
                await asyncio.sleep(0.05)
                if not allowed():
                    raise PortalError(
                        f"Typing stopped after {position} characters because the focus moved to another control."
                    )
            if character == "\n":
                keysym = 0xFF0D
            elif character == "\t":
                keysym = 0xFF09
            elif ord(character) < 0x20:
                raise PortalError("Unsupported control character in keyboard text.")
            else:
                keysym = ord(character) if ord(character) <= 0xFF else 0x01000000 | ord(character)
            pressed = True
            try:
                await self.requests.call(
                    REMOTE_DESKTOP, "NotifyKeyboardKeysym", "oa{sv}iu",
                    [self.session_handle, {}, keysym, 1],
                )
            finally:
                if pressed:
                    await self.requests.call(
                        REMOTE_DESKTOP, "NotifyKeyboardKeysym", "oa{sv}iu",
                        [self.session_handle, {}, keysym, 0],
                    )

    @staticmethod
    def _token():
        return "nex_" + secrets.token_hex(12)

    async def close(self):
        try:
            if self.session_handle and self.requests.bus is not None:
                try:
                    await asyncio.wait_for(
                        self.requests.call(
                            SESSION_INTERFACE, "Close", "", [],
                            path=self.session_handle,
                        ),
                        timeout=1,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
        finally:
            self.session_handle = None
            await self.requests.close()


async def capture_screen():
    """Capture only after the Screenshot portal's interactive user consent."""

    client = _PortalRequests()
    response_queue = asyncio.Queue()

    def response_handler(message):
        if (
            message.message_type == MessageType.SIGNAL
            and message.interface == REQUEST_INTERFACE
            and message.member == "Response"
            and message.sender == client.portal_owner
        ):
            response_queue.put_nowait((message.path, message.body))
        return False

    match_rule = None
    try:
        await client.connect()
        client.bus.add_message_handler(response_handler)
        token = "nex_" + secrets.token_hex(12)
        sender = client.bus.unique_name.removeprefix(":").replace(".", "_")
        expected_path = f"{PORTAL_PATH}/request/{sender}/{token}"
        match_rule = (
            "type='signal',"
            f"sender='{PORTAL_BUS}',"
            f"path='{expected_path}',"
            f"interface='{REQUEST_INTERFACE}',"
            "member='Response'"
        )
        await client._dbus_call("AddMatch", "s", [match_rule])
        reply = await client.bus.call(Message(
            destination=PORTAL_BUS,
            path=PORTAL_PATH,
            interface=SCREENSHOT,
            member="Screenshot",
            signature="sa{sv}",
            body=["", {
                "handle_token": Variant("s", token),
                "interactive": Variant("b", True),
            }],
        ))
        client._check_reply(reply, "Screenshot")
        if not reply.body or reply.body[0] != expected_path:
            raise PortalError("Screenshot returned an invalid request handle.")
        deadline = asyncio.get_running_loop().time() + PORTAL_TIMEOUT_SECONDS
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise PortalError("Screenshot did not receive consent in time.")
            signal_path, body = await asyncio.wait_for(
                response_queue.get(), timeout=remaining,
            )
            if signal_path == expected_path:
                if (not isinstance(body, list) or len(body) != 2
                        or type(body[0]) is not int or not isinstance(body[1], dict)):
                    raise PortalError("Screenshot returned an invalid portal response.")
                if body[0] == 1:
                    raise PortalError("Screenshot was cancelled by the user.")
                if body[0] != 0:
                    raise PortalError("Screenshot was not approved by the portal.")
                uri = body[1].get("uri")
                if not isinstance(uri, Variant) or uri.signature != "s":
                    raise PortalError("Screenshot URI is missing.")
                return await asyncio.to_thread(_read_screenshot, uri.value)
    except asyncio.TimeoutError as exc:
        raise PortalError("Screenshot did not receive consent in time.") from exc
    finally:
        try:
            if client.bus is not None and match_rule is not None:
                await client._dbus_call("RemoveMatch", "s", [match_rule])
        except Exception:
            pass
        if client.bus is not None:
            client.bus.remove_message_handler(response_handler)
        await client.close()


def _read_screenshot(uri):
    parsed = urlparse(uri)
    if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"}:
        raise PortalError("A non-local screenshot URI was rejected.")
    path = Path(unquote(parsed.path))
    if not path.is_absolute():
        raise PortalError("The portal screenshot file is unavailable.")
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        with os.fdopen(descriptor, "rb") as image_file:
            metadata = os.fstat(image_file.fileno())
            if not stat.S_ISREG(metadata.st_mode):
                raise PortalError("The portal screenshot file is unavailable.")
            size = metadata.st_size
            if not 1 <= size <= MAX_PORTAL_IMAGE_BYTES:
                raise PortalError("The portal screenshot exceeds its size limit.")
            data = image_file.read(MAX_PORTAL_IMAGE_BYTES + 1)
            if len(data) != size:
                raise PortalError("The portal screenshot changed while being read.")
    except OSError as exc:
        raise PortalError("The portal screenshot could not be read.") from exc
    return data
