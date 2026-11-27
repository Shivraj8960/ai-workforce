"""Consent-based GNOME RemoteDesktop portal connection.

This module obtains an EIS file descriptor only.
It does not send mouse, keyboard, touch, or scroll events.
"""

from __future__ import annotations

import asyncio
import os
import secrets
from dataclasses import dataclass
from typing import Any

from dbus_next import Message, MessageType, Variant
from dbus_next.aio import MessageBus
from dbus_next.constants import BusType


PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
REMOTE_DESKTOP = "org.freedesktop.portal.RemoteDesktop"
REQUEST_INTERFACE = "org.freedesktop.portal.Request"
SESSION_INTERFACE = "org.freedesktop.portal.Session"
DBUS_SERVICE = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"
DBUS_INTERFACE = "org.freedesktop.DBus"


class PortalError(RuntimeError):
    """Portal connection or consent failure."""


@dataclass(frozen=True)
class PortalConnection:
    session_handle: str
    eis_fd: int


class WaylandPortal:
    """Create a consented portal session and obtain its EIS FD."""

    def __init__(self, timeout: float = 120.0) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")

        self.timeout = timeout
        self.bus: MessageBus | None = None
        self.session_handle: str | None = None
        self.eis_fd: int | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._handler_installed = False

    async def connect(self) -> PortalConnection:
        if self.bus is not None:
            raise PortalError("Portal is already initialized")

        bus = MessageBus(
            bus_type=BusType.SESSION,
            negotiate_unix_fd=True,
        )
        self.bus = await bus.connect()

        if not self.bus.unique_name:
            await self.close()
            raise PortalError("D-Bus did not assign a unique name")

        self.bus.add_message_handler(self._on_message)
        self._handler_installed = True

        try:
            create_results = await self._portal_request(
                "CreateSession",
                "a{sv}",
                [],
                {
                    "session_handle_token": Variant("s", self._token()),
                },
            )

            session = create_results.get("session_handle")
            if not isinstance(session, Variant) or session.signature != "o":
                raise PortalError("Invalid session_handle in portal response")

            self.session_handle = session.value

            await self._portal_request(
                "SelectDevices",
                "oa{sv}",
                [self.session_handle],
                {
                    "device_types": Variant("u", 3),
                },
            )

            await self._portal_request(
                "Start",
                "osa{sv}",
                ["", self.session_handle],
                {},
            )

            reply = await self._method_call(
                "ConnectToEIS",
                "oa{sv}",
                [self.session_handle, {}],
            )

            if len(reply.body) != 1 or type(reply.body[0]) is not int:
                raise PortalError("ConnectToEIS did not return an FD")

            received_fd = reply.body[0]
            try:
                self.eis_fd = os.dup(received_fd)
            finally:
                os.close(received_fd)

            os.set_inheritable(self.eis_fd, False)

            return PortalConnection(
                session_handle=self.session_handle,
                eis_fd=self.eis_fd,
            )

        except Exception:
            await self.close()
            raise

    async def _portal_request(
        self,
        method: str,
        signature: str,
        positional: list[Any],
        extra_options: dict[str, Any],
    ) -> dict[str, Any]:
        if self.bus is None or not self.bus.unique_name:
            raise PortalError("D-Bus is not connected")

        token = self._token()
        sender = self.bus.unique_name.removeprefix(":").replace(".", "_")
        request_path = f"{PORTAL_PATH}/request/{sender}/{token}"

        options = {
            "handle_token": Variant("s", token),
            **extra_options,
        }

        # Subscribe before invoking the portal method.
        future = asyncio.get_running_loop().create_future()
        self._pending[request_path] = future

        match_rule = (
            "type='signal',"
            f"sender='{PORTAL_BUS}',"
            f"path='{request_path}',"
            f"interface='{REQUEST_INTERFACE}',"
            "member='Response'"
        )

        try:
            await self._add_match(match_rule)

            reply = await self._method_call(
                method,
                signature,
                [*positional, options],
            )

            if not reply.body or reply.body[0] != request_path:
                raise PortalError(
                    f"{method} returned an unexpected request path"
                )

            code, results = await asyncio.wait_for(
                future,
                timeout=self.timeout,
            )

            if code != 0:
                descriptions = {
                    1: "cancelled by user",
                    2: "portal reported an error",
                }
                raise PortalError(
                    descriptions.get(code, f"request failed ({code})")
                )

            return results

        except asyncio.TimeoutError as exc:
            raise PortalError(f"{method} portal request timed out") from exc
        finally:
            self._pending.pop(request_path, None)
            await self._remove_match(match_rule)

    async def _add_match(self, rule: str) -> None:
        reply = await self._dbus_daemon_call("AddMatch", rule)
        if reply.message_type == MessageType.ERROR:
            raise PortalError("Could not subscribe to portal response")

    async def _remove_match(self, rule: str) -> None:
        if self.bus is None or not self.bus.connected:
            return

        try:
            reply = await self._dbus_daemon_call("RemoveMatch", rule)
            if reply.message_type == MessageType.ERROR:
                raise PortalError("Could not remove D-Bus match rule")
        except Exception:
            # Cleanup must not hide the original portal failure.
            pass

    async def _dbus_daemon_call(self, method: str, rule: str) -> Message:
        if self.bus is None:
            raise PortalError("D-Bus is not connected")

        reply = await self.bus.call(
            Message(
                destination=DBUS_SERVICE,
                path=DBUS_PATH,
                interface=DBUS_INTERFACE,
                member=method,
                signature="s",
                body=[rule],
            )
        )

        if reply is None:
            raise PortalError(f"D-Bus {method} returned no reply")

        if reply.message_type == MessageType.ERROR:
            detail = reply.body[0] if reply.body else "unknown error"
            raise PortalError(f"D-Bus {method} failed: {detail}")

        return reply

    async def _method_call(
        self,
        method: str,
        signature: str,
        body: list[Any],
    ) -> Message:
        if self.bus is None:
            raise PortalError("D-Bus is not connected")

        reply = await self.bus.call(
            Message(
                destination=PORTAL_BUS,
                path=PORTAL_PATH,
                interface=REMOTE_DESKTOP,
                member=method,
                signature=signature,
                body=body,
            )
        )

        if reply is None:
            raise PortalError(f"{method} returned no reply")

        if reply.message_type == MessageType.ERROR:
            detail = reply.body[0] if reply.body else "unknown error"
            raise PortalError(f"{method} failed: {detail}")

        return reply

    def _on_message(self, message: Message) -> bool | None:
        if (
            message.message_type != MessageType.SIGNAL
            or message.interface != REQUEST_INTERFACE
            or message.member != "Response"
            or message.path not in self._pending
            or len(message.body) != 2
        ):
            return None

        code, results = message.body
        future = self._pending[message.path]

        if (
            type(code) is int
            and isinstance(results, dict)
            and not future.done()
        ):
            future.set_result((code, results))

        return True

    @staticmethod
    def _token() -> str:
        return "nex_" + secrets.token_hex(12)

    async def close(self) -> None:
        """Release the EIS FD and close the portal session."""

        if self.eis_fd is not None:
            try:
                os.close(self.eis_fd)
            except OSError:
                pass
            self.eis_fd = None

        if self.bus is not None:
            if self.session_handle:
                try:
                    await self.bus.call(
                        Message(
                            destination=PORTAL_BUS,
                            path=self.session_handle,
                            interface=SESSION_INTERFACE,
                            member="Close",
                        )
                    )
                except Exception:
                    pass

            if self._handler_installed:
                self.bus.remove_message_handler(self._on_message)
                self._handler_installed = False

            self.bus.disconnect()
            self.bus = None

        for future in self._pending.values():
            if not future.done():
                future.cancel()

        self._pending.clear()
        self.session_handle = None

    async def __aenter__(self) -> "WaylandPortal":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()
