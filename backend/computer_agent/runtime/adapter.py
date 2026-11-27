"""Common cross-platform desktop adapter contract for NEX AI."""

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable


@dataclass(frozen=True)
class AdapterCapabilities:
    """Capabilities supported by a desktop adapter."""

    os_name: str
    display_server: str
    screen_capture: bool = False
    active_window: bool = False
    mouse_control: bool = False
    keyboard_control: bool = False
    scrolling: bool = False
    application_launch: bool = False
    file_operations: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AdapterResult:
    """Standard result returned by desktop adapter operations."""

    success: bool
    action: str
    message: str
    data: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class DesktopAdapter(Protocol):
    """Contract implemented by Linux, Windows and macOS adapters.

    IMPORTANT:
    Implementations provide low-level capabilities only.
    Authorization, approval validation, ownership checks and audit
    logging must happen in the ComputerAgentService before execution.
    """

    @property
    def capabilities(self) -> AdapterCapabilities:
        """Return the adapter's supported capabilities."""
        ...

    async def capture_screen(self) -> AdapterResult:
        """Capture the current desktop using an OS-supported mechanism."""
        ...

    async def get_active_window(self) -> AdapterResult:
        """Return information about the active window."""
        ...

    async def execute_action(
        self,
        action: str,
        payload: Mapping[str, Any],
    ) -> AdapterResult:
        """Execute one supported low-level action.

        Callers must validate authorization before invoking this method.
        Unknown actions must fail closed.
        """
        ...
