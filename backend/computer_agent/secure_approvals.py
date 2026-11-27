"""Customer-isolated, thread-safe, one-time approval management."""

import hashlib
import json
import secrets
import threading
import time

from dataclasses import dataclass
from typing import Any

from computer_agent.permissions import (
    ActionCategory,
    PermissionEngine,
    PolicyDecision,
    PolicyError,
)


@dataclass(frozen=True)
class SecureApprovalRequest:
    request_id: str
    owner_id: str
    action: str
    category: ActionCategory
    expires_at: float


class SecureApprovalManager:

    def __init__(self, ttl_seconds: int = 120):
        if not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
            raise ValueError("TTL must be a positive integer.")

        self.ttl_seconds = ttl_seconds
        self.policy = PermissionEngine()
        self._requests: dict[str, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        self._lock = threading.RLock()

    @staticmethod
    def _fingerprint(
        owner_id: str,
        action: str,
        category: ActionCategory,
        payload: dict,
    ) -> str:
        canonical = json.dumps(
            {
                "owner_id": owner_id,
                "action": action,
                "category": category.value,
                "payload": payload,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )

        return hashlib.sha256(
            canonical.encode("utf-8")
        ).hexdigest()

    def _record(self, owner_id: str, action: str, status: str) -> None:
        self._events.append({
            "owner_id": owner_id,
            "action": action,
            "status": status,
            "timestamp": time.time(),
        })

    def create_request(
        self,
        owner_id: str,
        action: str,
        category: ActionCategory,
        payload: dict,
        decision: PolicyDecision,
    ) -> SecureApprovalRequest:

        if not isinstance(owner_id, str) or not owner_id.strip():
            raise PolicyError("Valid customer identity is required.")

        if not isinstance(action, str) or not action.strip():
            raise PolicyError("Valid action is required.")

        if not isinstance(category, ActionCategory):
            raise PolicyError("Invalid action category.")

        if not isinstance(payload, dict):
            raise PolicyError("Action payload must be a dictionary.")

        verified_decision = self.policy.check(action, category)

        if not verified_decision.allowed:
            raise PolicyError(verified_decision.reason)

        if not verified_decision.requires_approval:
            raise PolicyError(
                "This action does not require an approval request."
            )

        try:
            fingerprint = self._fingerprint(
                owner_id, action, category, payload
            )
        except (TypeError, ValueError) as exc:
            raise PolicyError("Action payload is not safely serializable.") from exc

        with self._lock:
            request_id = secrets.token_urlsafe(32)
            expires_at = time.monotonic() + self.ttl_seconds

            self._requests[request_id] = {
                "owner_id": owner_id,
                "action": action,
                "category": category,
                "fingerprint": fingerprint,
                "expires_at": expires_at,
                "status": "pending",
            }

            self._record(owner_id, action, "pending")

            return SecureApprovalRequest(
                request_id=request_id,
                owner_id=owner_id,
                action=action,
                category=category,
                expires_at=expires_at,
            )

    def _get_valid_request(
        self,
        request_id: str,
        owner_id: str,
    ) -> dict:

        request = self._requests.get(request_id)

        if request is None:
            raise PolicyError("Approval request unavailable.")

        if not secrets.compare_digest(
            request["owner_id"], owner_id
        ):
            raise PolicyError("Approval request unavailable.")

        if time.monotonic() >= request["expires_at"]:
            if request["status"] in ("pending", "approved"):
                request["status"] = "expired"
                self._record(owner_id, request["action"], "expired")

            raise PolicyError("Approval request has expired.")

        return request

    def approve(self, request_id: str, owner_id: str) -> None:
        with self._lock:
            request = self._get_valid_request(request_id, owner_id)

            if request["status"] != "pending":
                raise PolicyError("Approval request is not pending.")

            request["status"] = "approved"
            self._record(owner_id, request["action"], "approved")

    def deny(self, request_id: str, owner_id: str) -> None:
        with self._lock:
            request = self._get_valid_request(request_id, owner_id)

            if request["status"] != "pending":
                raise PolicyError("Approval request is not pending.")

            request["status"] = "denied"
            self._record(owner_id, request["action"], "denied")

    def consume(
        self,
        request_id: str,
        owner_id: str,
        action: str,
        category: ActionCategory,
        payload: dict,
    ) -> bool:

        with self._lock:
            request = self._get_valid_request(request_id, owner_id)

            if request["status"] != "approved":
                raise PolicyError("Action has not been approved.")

            try:
                fingerprint = self._fingerprint(
                    owner_id, action, category, payload
                )
            except (TypeError, ValueError) as exc:
                raise PolicyError("Invalid action payload.") from exc

            if not secrets.compare_digest(
                request["fingerprint"], fingerprint
            ):
                raise PolicyError(
                    "Action, customer or payload differs from approval."
                )

            request["status"] = "consumed"
            self._record(owner_id, action, "consumed")

            return True

    def audit_events(self, owner_id: str) -> list[dict]:
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise PolicyError("Valid customer identity is required.")

        with self._lock:
            return [
                dict(event)
                for event in self._events
                if secrets.compare_digest(
                    event["owner_id"], owner_id
                )
            ]
