"""Linux desktop adapter for NEX AI."""

import shutil
import subprocess

from typing import Any, Mapping

from .adapter import AdapterCapabilities, AdapterResult
from .platform_info import get_desktop_info


class LinuxDesktopAdapter:
    """Linux adapter using existing GNOME Wayland portal support."""

    def __init__(self):
        self._info = get_desktop_info()

        if self._info["os_name"] != "linux":
            raise RuntimeError("Linux adapter cannot run on this OS")

    @property
    def capabilities(self) -> AdapterCapabilities:
        installed = self._info["capabilities"]

        return AdapterCapabilities(
            os_name="linux",
            display_server=self._info["display_server"],
            screen_capture=(
                installed["screen_capture_module"]
                and installed["dbus_next"]
                and self._info["display_available"]
            ),
            active_window=False,
            mouse_control=False,
            keyboard_control=False,
            scrolling=False,
            application_launch=any(
                shutil.which(app) is not None for app in self.APP_ALLOWLIST
            ),
            file_operations=False,
            metadata={
                "desktop_environment": self._info["desktop_environment"],
                "architecture": self._info["architecture"],
            },
        )

    async def capture_screen(self) -> AdapterResult:
        """Capture through the existing interactive desktop portal."""

        if not self.capabilities.screen_capture:
            return AdapterResult(
                success=False,
                action="capture_screen",
                message="Screen capture is unavailable.",
            )

        from .screen_capture import capture_screen

        result = await capture_screen()

        return AdapterResult(
            success=True,
            action="capture_screen",
            message="Screenshot captured through desktop portal.",
            data={
                "image_bytes": result.data,
                "content_type": result.content_type,
                "size_bytes": result.size_bytes,
                "source_uri": result.source_uri,
            },
        )

    async def get_active_window(self) -> AdapterResult:
        return AdapterResult(
            success=False,
            action="get_active_window",
            message="Active window detection is not implemented.",
        )

    APP_ALLOWLIST = {
        "firefox",
        "firefox-esr",
        "chromium",
        "chromium-browser",
        "google-chrome",
        "libreoffice",
        "gnome-calculator",
        "nautilus",
        "mousepad",
        "thunar",
    }

    async def execute_action(
        self,
        action: str,
        payload: Mapping[str, Any],
    ) -> AdapterResult:
        """Execute only explicitly allowlisted desktop application launches."""

        if action != "open_app":
            return AdapterResult(
                success=False,
                action=action,
                message="Action is not implemented.",
            )

        if not isinstance(payload, Mapping) or set(payload.keys()) != {"app"}:
            return AdapterResult(
                success=False,
                action=action,
                message="Invalid application launch payload.",
            )

        app = payload.get("app")

        if not isinstance(app, str) or app not in self.APP_ALLOWLIST:
            return AdapterResult(
                success=False,
                action=action,
                message="Application is not in the launch allowlist.",
            )

        executable = shutil.which(app)

        if not executable:
            return AdapterResult(
                success=False,
                action=action,
                message=f"Application is not installed: {app}",
            )

        try:
            process = subprocess.Popen(
                [executable],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
        except OSError:
            return AdapterResult(
                success=False,
                action=action,
                message="Application launch failed.",
            )

        return AdapterResult(
            success=True,
            action=action,
            message=f"Application launched: {app}",
            data={"app": app, "pid": process.pid},
        )
