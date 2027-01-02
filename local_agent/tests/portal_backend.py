"""The desktop side of the portal for test_real_portal.py: it gives consent and writes down the input.

Only this last part is a stand-in. The portal service in front of it is the real
xdg-desktop-portal, which checks every call of the Local Agent as on a customer's computer.
"""

import asyncio
import json
import os
from pathlib import Path

from dbus_next import PropertyAccess, Variant
from dbus_next.aio import MessageBus
from dbus_next.service import ServiceInterface, dbus_property, method

PATH = "/org/freedesktop/portal/desktop"


def say(kind, *values):
    with open(os.environ["NEX_PORTAL_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps([kind, *values]) + "\n")


def plain(options):
    return {name: value.value for name, value in options.items()}


def consent():
    return 1 if os.path.exists(os.environ["NEX_PORTAL_LOG"] + ".refuse") else 0


class Session(ServiceInterface):
    def __init__(self):
        super().__init__("org.freedesktop.impl.portal.Session")
        self.open = True

    @method()
    def Close(self):
        if self.open:
            say("closed")
        self.open = False

    @dbus_property(access=PropertyAccess.READ)
    def version(self) -> "u":
        return 1


class RemoteDesktop(ServiceInterface):
    def __init__(self, bus):
        super().__init__("org.freedesktop.impl.portal.RemoteDesktop")
        self.bus, self.monitor, self.devices = bus, False, 0

    @method()
    def CreateSession(self, handle: "o", session: "o", app: "s", options: "a{sv}") -> "ua{sv}":
        self.monitor = False
        self.bus.export(session, Session())
        return [0, {}]

    @method()
    def SelectDevices(self, handle: "o", session: "o", app: "s", options: "a{sv}") -> "ua{sv}":
        self.devices = plain(options)["types"]
        return [0, {}]

    @method()
    def Start(self, handle: "o", session: "o", app: "s", parent: "s", options: "a{sv}") -> "ua{sv}":
        say("asked", self.devices, self.monitor)
        results = {"devices": Variant("u", self.devices)}
        if self.monitor:
            results["streams"] = Variant("a(ua{sv})", [[42, {
                "size": Variant("(ii)", [1920, 1080]), "position": Variant("(ii)", [0, 0]), "source_type": Variant("u", 1)}]])
        return [consent(), results]

    @method()
    def NotifyPointerMotionAbsolute(self, session: "o", options: "a{sv}", stream: "u", x: "d", y: "d"):
        say("move", stream, x, y)

    @method()
    def NotifyPointerButton(self, session: "o", options: "a{sv}", button: "i", state: "u"):
        say("button", button, state)

    @method()
    def NotifyPointerAxis(self, session: "o", options: "a{sv}", dx: "d", dy: "d"):
        say("axis", dx, dy, plain(options))

    @method()
    def NotifyPointerAxisDiscrete(self, session: "o", options: "a{sv}", axis: "u", steps: "i"):
        say("wheel", axis, steps)

    @method()
    def NotifyKeyboardKeysym(self, session: "o", options: "a{sv}", keysym: "i", state: "u"):
        say("key", keysym, state)

    @dbus_property(access=PropertyAccess.READ)
    def AvailableDeviceTypes(self) -> "u":
        return 3

    @dbus_property(access=PropertyAccess.READ)
    def version(self) -> "u":
        return 2


class ScreenCast(ServiceInterface):
    def __init__(self, remote):
        super().__init__("org.freedesktop.impl.portal.ScreenCast")
        self.remote = remote

    @method()
    def CreateSession(self, handle: "o", session: "o", app: "s", options: "a{sv}") -> "ua{sv}":
        return [2, {}]

    @method()
    def SelectSources(self, handle: "o", session: "o", app: "s", options: "a{sv}") -> "ua{sv}":
        self.remote.monitor = plain(options)["types"] == 1
        return [0, {}]

    @method()
    def Start(self, handle: "o", session: "o", app: "s", parent: "s", options: "a{sv}") -> "ua{sv}":
        return [2, {}]

    @dbus_property(access=PropertyAccess.READ)
    def AvailableSourceTypes(self) -> "u":
        return 1

    @dbus_property(access=PropertyAccess.READ)
    def AvailableCursorModes(self) -> "u":
        return 3

    @dbus_property(access=PropertyAccess.READ)
    def version(self) -> "u":
        return 5


class Screenshot(ServiceInterface):
    def __init__(self):
        super().__init__("org.freedesktop.impl.portal.Screenshot")

    @method()
    def Screenshot(self, handle: "o", app: "s", parent: "s", options: "a{sv}") -> "ua{sv}":
        say("screenshot", plain(options).get("interactive"))
        return [consent(), {"uri": Variant("s", Path(os.environ["NEX_PORTAL_IMAGE"]).as_uri())}]

    @dbus_property(access=PropertyAccess.READ)
    def version(self) -> "u":
        return 2


class Access(ServiceInterface):
    """The portal offers screenshots only on desktops that can also ask questions."""

    def __init__(self):
        super().__init__("org.freedesktop.impl.portal.Access")

    @method()
    def AccessDialog(self, handle: "o", app: "s", parent: "s", title: "s", subtitle: "s", body: "s",
                     options: "a{sv}") -> "ua{sv}":
        say("question", title)
        return [consent(), {}]


async def main():
    bus = await MessageBus().connect()
    remote = RemoteDesktop(bus)
    for interface in (remote, ScreenCast(remote), Screenshot(), Access()):
        bus.export(PATH, interface)
    await bus.request_name("org.freedesktop.impl.portal.desktop.nex")
    say("ready")
    await bus.wait_for_disconnect()


if __name__ == "__main__":
    asyncio.run(main())
