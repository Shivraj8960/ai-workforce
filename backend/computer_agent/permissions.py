"""Fail-closed permission and approval engine for NEX AI."""

from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class ActionCategory(str, Enum):
    READ = "read"
    LOCAL = "local"
    EXTERNAL = "external"


class PolicyError(Exception):
    pass


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    requires_approval: bool
    reason: str


@dataclass(frozen=True)
class ApprovalRequest:
    request_id: str
    action: str
    category: ActionCategory
    expires_at: float


class PermissionEngine:
    READ_ACTIONS = {
        "capture_screen",
        "get_active_window",
        "list_windows",
        "browser_read",
        "browser_screenshot",
        "file_list",
        "file_read",
        "stop",
    }

    LOCAL_ACTIONS = {
        "mouse_click",
        "keyboard_type",
        "scroll",
        "open_app",
        "file_modify",
        "mouse_move",
        "mouse_drag",
        "keyboard_shortcut",
        "focus_window",
        "minimize_window",
        "maximize_window",
        "resize_window",
        "browser_click",
        "browser_fill",
        "browser_select",
        "browser_scroll",
        "browser_close_tab",
        "browser_upload",
        "browser_download",
        "file_write",
        "file_copy",
        "file_move",
        "file_delete",
        "file_restore",
    }

    EXTERNAL_ACTIONS = {
        "publish_post",
        "send_message",
        "delete_remote",
        "purchase",
        "browser_submit",
        "browser_send_message",
        "browser_purchase",
        "browser.navigate",
        "browser_open",
        "browser_new_tab",
    }

    def check(self, action: str, category: ActionCategory) -> PolicyDecision:
        if not isinstance(action, str) or not action.strip():
            return PolicyDecision(False, False, "Invalid action name.")

        if not isinstance(category, ActionCategory):
            return PolicyDecision(False, False, "Invalid action category.")

        allowed_actions = {
            ActionCategory.READ: self.READ_ACTIONS,
            ActionCategory.LOCAL: self.LOCAL_ACTIONS,
            ActionCategory.EXTERNAL: self.EXTERNAL_ACTIONS,
        }

        if action not in allowed_actions[category]:
            return PolicyDecision(
                False, False,
                "Action is not in the permitted action allowlist."
            )

        if category == ActionCategory.READ:
            return PolicyDecision(
                True, False, "Read-only action permitted."
            )

        return PolicyDecision(
            True, True, "Explicit user approval is required."
        )


class ApprovalManager:
    """Compatibility facade for the original single-principal local API."""

    _owner = "local"

    def __init__(self, ttl_seconds: int = 120, *, db_path=None):
        from computer_agent.approval_store import PersistentApprovalManager
        path = db_path or Path(__file__).parent / "runtime" / "local-approvals.db"
        self._store = PersistentApprovalManager(path, ttl_seconds)
        self.ttl_seconds = ttl_seconds

    def create_request(
        self,
        action: str,
        category: ActionCategory,
        payload: dict,
        decision: PolicyDecision,
    ) -> ApprovalRequest:
        if not decision.allowed:
            raise PolicyError(decision.reason)

        if not decision.requires_approval:
            raise PolicyError("This action does not require an approval request.")

        request = self._store.create_request(self._owner, action, category, payload, decision)
        return ApprovalRequest(
            request_id=request.request_id,
            action=action,
            category=category,
            expires_at=request.expires_at,
        )

    def approve(self, request_id: str) -> None:
        self._store.approve(request_id, self._owner)

    def deny(self, request_id: str) -> None:
        self._store.deny(request_id, self._owner)

    def consume(
        self,
        request_id: str,
        action: str,
        payload: dict,
    ) -> bool:
        with self._store.db.read() as conn:
            row = conn.execute(
                "SELECT category FROM approval_requests WHERE request_id=? AND owner_id=?",
                (request_id, self._owner),
            ).fetchone()
        if not row:
            raise PolicyError("Approval request does not exist.")
        return self._store.consume(request_id, self._owner, action, ActionCategory(row[0]), payload)
