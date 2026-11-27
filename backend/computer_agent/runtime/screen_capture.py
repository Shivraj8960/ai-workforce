"""User-authorized screenshot capture through the GNOME Desktop Portal."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from dbus_next import BusType, Message, MessageType, Variant
from dbus_next.aio import MessageBus


PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENSHOT_INTERFACE = "org.freedesktop.portal.Screenshot"
REQUEST_INTERFACE = "org.freedesktop.portal.Request"
MAX_IMAGE_BYTES = 25 * 1024 * 1024


class ScreenCaptureError(RuntimeError):
    """Screenshot capture or retrieval failed."""


class CaptureCancelled(ScreenCaptureError):
    """The user cancelled the screenshot request."""


@dataclass(frozen=True)
class ScreenshotResult:
    data: bytes
    content_type: str
    size_bytes: int
    source_uri: str


def _read_local_image(uri: str) -> ScreenshotResult:
    parsed = urlparse(uri)

    if parsed.scheme != "file":
        raise ScreenCaptureError("Non-local screenshot URI rejected.")

    if parsed.netloc not in ("", "localhost"):
        raise ScreenCaptureError("Remote file URI rejected.")

    path = Path(unquote(parsed.path))

    if not path.is_absolute() or not path.is_file():
        raise ScreenCaptureError("Screenshot file does not exist.")

    size = path.stat().st_size

    if size <= 0 or size > MAX_IMAGE_BYTES:
        raise ScreenCaptureError("Invalid screenshot size.")

    data = path.read_bytes()

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        content_type = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        content_type = "image/jpeg"
    elif (
        len(data) >= 12
        and data[:4] == b"RIFF"
        and data[8:12] == b"WEBP"
    ):
        content_type = "image/webp"
    else:
        raise ScreenCaptureError("Unsupported screenshot format.")

    return ScreenshotResult(
        data=data,
        content_type=content_type,
        size_bytes=len(data),
        source_uri=uri,
    )


async def capture_screen(timeout: float = 120.0) -> ScreenshotResult:
    """
    Request an interactive GNOME screenshot.

    Uses direct D-Bus messages instead of introspection because
    some GNOME portal properties are incompatible with dbus-next.
    """

    if timeout <= 0:
        raise ValueError("Timeout must be greater than zero.")

    bus = await MessageBus(bus_type=BusType.SESSION).connect()
    response_queue = asyncio.Queue()

    def response_handler(message):
        if (
            message.message_type == MessageType.SIGNAL
            and message.interface == REQUEST_INTERFACE
            and message.member == "Response"
        ):
            response_queue.put_nowait((message.path, message.body))

        return False

    bus.add_message_handler(response_handler)

    try:
        request_message = Message(
            destination=PORTAL,
            path=PORTAL_PATH,
            interface=SCREENSHOT_INTERFACE,
            member="Screenshot",
            signature="sa{sv}",
            body=[
                "",
                {"interactive": Variant("b", True)},
            ],
        )

        reply = await bus.call(request_message)

        if reply.message_type == MessageType.ERROR:
            raise ScreenCaptureError(
                f"Portal D-Bus error: {reply.error_name}: {reply.body}"
            )

        request_path = reply.body[0]
        deadline = asyncio.get_running_loop().time() + timeout

        while True:
            remaining = deadline - asyncio.get_running_loop().time()

            if remaining <= 0:
                raise ScreenCaptureError("Screenshot request timed out.")

            try:
                signal_path, signal_body = await asyncio.wait_for(
                    response_queue.get(),
                    timeout=remaining,
                )
            except asyncio.TimeoutError as exc:
                raise ScreenCaptureError(
                    "Screenshot request timed out."
                ) from exc

            if signal_path == request_path:
                break

        response_code, results = signal_body

        if response_code == 1:
            raise CaptureCancelled("Screenshot cancelled by user.")

        if response_code != 0:
            raise ScreenCaptureError(
                f"Portal response code: {response_code}"
            )

        uri_variant = results.get("uri")

        if uri_variant is None:
            raise ScreenCaptureError("Screenshot URI missing.")

        return await asyncio.to_thread(
            _read_local_image,
            uri_variant.value,
        )

    finally:
        bus.remove_message_handler(response_handler)
        bus.disconnect()
