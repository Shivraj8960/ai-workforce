"""Central security orchestration for the NEX AI computer agent."""

import asyncio
import threading

from computer_agent.approval_store import PersistentApprovalManager
from computer_agent.permissions import (
    ActionCategory,
    PermissionEngine,
    PolicyError,
)


class ComputerAgentService:
    """Customer-bound approval and read-only computer capability service.

    This first version deliberately does not execute mouse, keyboard,
    shell, browser-write, or external actions.
    """

    def __init__(self, approval_manager=None, policy=None, adapter=None):
        self.policy = policy or PermissionEngine()
        self.approvals = approval_manager or PersistentApprovalManager()
        self.adapter = adapter
        self._lock = threading.RLock()
        self._stopped = False
        self._stop_reason = None

    @staticmethod
    def _validate_owner(owner_id):
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise PolicyError("Valid customer identity is required.")
        return owner_id

    def _ensure_running(self):
        if self._stopped:
            raise PolicyError("Computer agent emergency stop is active.")

    @property
    def stopped(self):
        with self._lock:
            return self._stopped

    def request_action(self, owner_id, action, category, payload):
        """Create an approval request for an allowlisted local/external action."""
        owner_id = self._validate_owner(owner_id)

        if not isinstance(payload, dict):
            raise PolicyError("Action payload must be a dictionary.")

        with self._lock:
            self._ensure_running()

            decision = self.policy.check(action, category)

            if not decision.allowed:
                raise PolicyError(decision.reason)

            if not decision.requires_approval:
                raise PolicyError(
                    "Read-only actions do not require approval requests."
                )

            # PersistentApprovalManager independently rechecks this policy.
            return self.approvals.create_request(
                owner_id,
                action,
                category,
                payload,
                decision,
            )

    def approve_action(self, owner_id, request_id):
        """Approve only a request belonging to the authenticated owner."""
        owner_id = self._validate_owner(owner_id)

        with self._lock:
            self._ensure_running()
            self.approvals.approve(request_id, owner_id)

    def deny_action(self, owner_id, request_id):
        """Deny only a request belonging to the authenticated owner."""
        owner_id = self._validate_owner(owner_id)

        with self._lock:
            self._ensure_running()
            self.approvals.deny(request_id, owner_id)

    async def capture_screen(self, owner_id):
        """Capture through the configured OS adapter after security checks."""
        self._validate_owner(owner_id)

        with self._lock:
            self._ensure_running()
            decision = self.policy.check(
                "capture_screen", ActionCategory.READ
            )
            if not decision.allowed or decision.requires_approval:
                raise PolicyError("Screen capture is not permitted.")

            if self.adapter is None:
                from computer_agent.runtime.linux_adapter import (
                    LinuxDesktopAdapter,
                )
                self.adapter = LinuxDesktopAdapter()

            adapter = self.adapter

        result = await adapter.capture_screen()

        if not result.success:
            raise RuntimeError(result.message)

        # Recheck emergency stop after the potentially interactive capture.
        with self._lock:
            self._ensure_running()

        from computer_agent.runtime.screen_capture import ScreenshotResult

        return ScreenshotResult(
            data=result.data["image_bytes"],
            content_type=result.data["content_type"],
            size_bytes=result.data["size_bytes"],
            source_uri=result.data["source_uri"],
        )

    async def execute_approved_action(
        self, owner_id, request_id, action, category, payload
    ):
        """Consume an owner's approval and execute an allowlisted local action."""

        owner_id = self._validate_owner(owner_id)

        if not isinstance(payload, dict):
            raise PolicyError("Action payload must be a dictionary.")

        if category != ActionCategory.LOCAL or action != "open_app":
            raise PolicyError(
                "Only approved local application launches are enabled."
            )

        decision = self.policy.check(action, category)

        if not decision.allowed or not decision.requires_approval:
            raise PolicyError(decision.reason)

        with self._lock:
            self._ensure_running()

            if self.adapter is None:
                from computer_agent.runtime.linux_adapter import (
                    LinuxDesktopAdapter,
                )
                self.adapter = LinuxDesktopAdapter()

            adapter = self.adapter

            # Approval is owner-bound, payload-bound and one-time.
            self.approvals.consume(
                request_id, owner_id, action, category, payload
            )

        # Release the thread lock before awaiting async adapter I/O so other
        # threads/coroutines (including emergency_stop) cannot deadlock.
        result = await adapter.execute_action(action, payload)

        with self._lock:
            self._ensure_running()

        if not result.success:
            raise PolicyError(result.message)

        return result

    def audit_events(self, owner_id):
        """Return persistent approval events for this owner only."""
        owner_id = self._validate_owner(owner_id)
        return self.approvals.audit_events(owner_id)

    def emergency_stop(self, reason="Emergency stop activated."):
        """Block new service operations until the service is recreated."""
        if not isinstance(reason, str):
            reason = "Emergency stop activated."

        with self._lock:
            self._stopped = True
            self._stop_reason = reason[:200]

        return {"stopped": True, "reason": self._stop_reason}
