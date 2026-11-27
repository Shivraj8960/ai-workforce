"""Fail-closed permission and approval engine for NEX AI."""

import hashlib
import json
import secrets
import time

from dataclasses import dataclass
from enum import Enum
from typing import Any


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
        "browser_read",
    }

    LOCAL_ACTIONS = {
        "mouse_click",
        "keyboard_type",
        "scroll",
        "open_app",
        "file_modify",
    }

    EXTERNAL_ACTIONS = {
        "publish_post",
        "send_message",
        "delete_remote",
        "purchase",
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
    """In-memory, one-time approvals bound to an exact action and payload.

    Pending approvals are lost on process restart. This is intentional for
    this first isolated implementation; persistence comes in a later step.
    """

    def __init__(self, ttl_seconds: int = 120):
        if ttl_seconds <= 0:
            raise ValueError("Approval TTL must be positive.")

        self.ttl_seconds = ttl_seconds
        self._requests: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _fingerprint(action: str, payload: dict) -> str:
        canonical = json.dumps(
            {"action": action, "payload": payload},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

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

        request_id = secrets.token_urlsafe(32)
        expires_at = time.monotonic() + self.ttl_seconds

        self._requests[request_id] = {
            "action": action,
            "category": category,
            "fingerprint": self._fingerprint(action, payload),
            "expires_at": expires_at,
            "status": "pending",
        }

        return ApprovalRequest(
            request_id=request_id,
            action=action,
            category=category,
            expires_at=expires_at,
        )

    def approve(self, request_id: str) -> None:
        request = self._get_valid_request(request_id)

        if request["status"] != "pending":
            raise PolicyError("Approval request is not pending.")

        request["status"] = "approved"

    def deny(self, request_id: str) -> None:
        request = self._get_valid_request(request_id)

        if request["status"] != "pending":
            raise PolicyError("Approval request is not pending.")

        request["status"] = "denied"

    def consume(
        self,
        request_id: str,
        action: str,
        payload: dict,
    ) -> bool:
        request = self._get_valid_request(request_id)

        if request["status"] != "approved":
            raise PolicyError("Action has not been approved.")

        expected = self._fingerprint(action, payload)

        if not secrets.compare_digest(request["fingerprint"], expected):
            raise PolicyError("Action or payload differs from the approved request.")

        # Consume before returning. The same approval cannot be reused.
        request["status"] = "consumed"
        return True

    def _get_valid_request(self, request_id: str) -> dict:
        request = self._requests.get(request_id)

        if request is None:
            raise PolicyError("Approval request does not exist.")

        if time.monotonic() >= request["expires_at"]:
            request["status"] = "expired"
            raise PolicyError("Approval request has expired.")

        return request
