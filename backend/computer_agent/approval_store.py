"""Persistent, customer-isolated approval storage for NEX AI."""

import hashlib
import json
import secrets
import time

from dataclasses import dataclass
from pathlib import Path

from computer_agent.permissions import (
    ActionCategory,
    PermissionEngine,
    PolicyError,
)
from database import Database


@dataclass(frozen=True)
class StoredApprovalRequest:
    request_id: str
    owner_id: str
    action: str
    category: ActionCategory
    expires_at: float


class PersistentApprovalManager:

    def __init__(self, db_path=None, ttl_seconds=120, *, database=None):
        if type(ttl_seconds) is not int or ttl_seconds <= 0:
            raise ValueError("TTL must be a positive integer.")

        default_path = Path(__file__).resolve().parent / "runtime" / "approvals.db"
        self.db = database or Database(db_path or default_path, standalone=True)
        self.db_path = self.db.path
        self.ttl_seconds = ttl_seconds
        self.policy = PermissionEngine()

        if database is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self.db_path.exists() and self.db_path.stat().st_mode & 0o077:
                raise PolicyError("Unsafe approval database permissions.")
            self.db.initialize()

    @staticmethod
    def _validate_owner(owner_id):
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise PolicyError("Valid customer identity is required.")

        return owner_id

    @staticmethod
    def _fingerprint(owner_id, action, category, payload):
        try:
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
        except (TypeError, ValueError) as exc:
            raise PolicyError("Action payload is not safely serializable.") from exc

        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _record(connection, request_id, owner_id, action, event):
        connection.execute(
            """
            INSERT INTO approval_audit
                (request_id, owner_id, action, event, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (request_id, owner_id, action, event, time.time()),
        )

    def create_request(self, owner_id, action, category, payload, decision):
        owner_id = self._validate_owner(owner_id)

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
                "This action does not require approval."
            )

        fingerprint = self._fingerprint(
            owner_id, action, category, payload
        )

        request_id = secrets.token_urlsafe(32)
        now = time.time()
        expires_at = now + self.ttl_seconds

        with self.db.transaction() as connection:
            try:
                self.db.require_active(connection, owner_id)
            except ValueError:
                raise PolicyError("Approval request unavailable.") from None
            connection.execute("""
                INSERT INTO approval_requests (
                    request_id, owner_id, action, category,
                    fingerprint, status, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
            """, (request_id, owner_id, action, category.value, fingerprint, now, expires_at))
            self._record(connection, request_id, owner_id, action, "pending")

        return StoredApprovalRequest(
            request_id=request_id,
            owner_id=owner_id,
            action=action,
            category=category,
            expires_at=expires_at,
        )

    def _transition(self, request_id, owner_id, target, fingerprint=None):
        owner_id = self._validate_owner(owner_id)
        with self.db.transaction() as connection:
            row = connection.execute("""
                SELECT r.* FROM approval_requests r JOIN customers c ON c.id=r.owner_id
                WHERE r.request_id=? AND r.owner_id=? AND c.is_active=1
            """, (request_id, owner_id)).fetchone()
            if row is None:
                raise PolicyError("Approval request unavailable.")
            if row["status"] in ("pending", "approved") and time.time() >= row["expires_at"]:
                target = "expired"
            elif target == "consumed":
                if row["status"] != "approved":
                    raise PolicyError("Action has not been approved.")
                if not secrets.compare_digest(row["fingerprint"], fingerprint):
                    raise PolicyError("Action, customer or payload differs from approval.")
            elif row["status"] != "pending":
                raise PolicyError("Approval request is not pending.")

            if not connection.execute("""
                UPDATE approval_requests SET status=?
                WHERE request_id=? AND owner_id=? AND status=?
            """, (target, request_id, owner_id, row["status"])).rowcount:
                raise PolicyError("Approval state changed.")
            self._record(connection, request_id, owner_id, row["action"], target)
        # Persist expiry and its audit event before reporting the denial.
        if target == "expired":
            raise PolicyError("Approval request has expired.")

    def approve(self, request_id, owner_id):
        self._transition(request_id, owner_id, "approved")

    def deny(self, request_id, owner_id):
        self._transition(request_id, owner_id, "denied")

    def consume(self, request_id, owner_id, action, category, payload):
        owner_id = self._validate_owner(owner_id)

        if not isinstance(category, ActionCategory):
            raise PolicyError("Invalid action category.")

        if not isinstance(payload, dict):
            raise PolicyError("Invalid action payload.")

        fingerprint = self._fingerprint(
            owner_id, action, category, payload
        )

        self._transition(request_id, owner_id, "consumed", fingerprint)
        return True

    def audit_events(self, owner_id):
        owner_id = self._validate_owner(owner_id)

        with self.db.read() as connection:
            rows = connection.execute(
                """
                SELECT id, request_id, action, event, created_at
                FROM approval_audit
                WHERE owner_id = ?
                ORDER BY id ASC
                """,
                (owner_id,),
            ).fetchall()

        return [dict(row) for row in rows]
