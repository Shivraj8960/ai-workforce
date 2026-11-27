"""Persistent, customer-isolated approval storage for NEX AI."""

import hashlib
import json
import os
import secrets
import sqlite3
import time
from contextlib import closing

from dataclasses import dataclass
from pathlib import Path

from computer_agent.permissions import (
    ActionCategory,
    PermissionEngine,
    PolicyDecision,
    PolicyError,
)


@dataclass(frozen=True)
class StoredApprovalRequest:
    request_id: str
    owner_id: str
    action: str
    category: ActionCategory
    expires_at: float


class PersistentApprovalManager:

    def __init__(self, db_path=None, ttl_seconds=120):
        if type(ttl_seconds) is not int or ttl_seconds <= 0:
            raise ValueError("TTL must be a positive integer.")

        default_path = Path(__file__).resolve().parent / "runtime" / "approvals.db"
        self.db_path = Path(db_path) if db_path else default_path
        self.ttl_seconds = ttl_seconds
        self.policy = PermissionEngine()

        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

        self._initialize()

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

    def _connect(self):
        connection = sqlite3.connect(
            str(self.db_path),
            timeout=10,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self):
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode = WAL")

            connection.executescript("""
                CREATE TABLE IF NOT EXISTS approval_requests (
                    request_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    category TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (
                        status IN (
                            'pending', 'approved', 'denied',
                            'consumed', 'expired'
                        )
                    ),
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_approval_owner
                ON approval_requests(owner_id, created_at);

                CREATE TABLE IF NOT EXISTS approval_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    event TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    FOREIGN KEY(request_id)
                        REFERENCES approval_requests(request_id)
                );

                CREATE INDEX IF NOT EXISTS idx_approval_audit_owner
                ON approval_audit(owner_id, id);
            """)

        try:
            os.chmod(self.db_path, 0o600)
        except OSError as exc:
            raise PolicyError("Could not secure approval database permissions.") from exc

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

        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")

            try:
                connection.execute(
                    """
                    INSERT INTO approval_requests (
                        request_id, owner_id, action, category,
                        fingerprint, status, created_at, expires_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        request_id,
                        owner_id,
                        action,
                        category.value,
                        fingerprint,
                        now,
                        expires_at,
                    ),
                )

                self._record(
                    connection, request_id, owner_id, action, "pending"
                )
                connection.commit()

            except Exception:
                connection.rollback()
                raise

        return StoredApprovalRequest(
            request_id=request_id,
            owner_id=owner_id,
            action=action,
            category=category,
            expires_at=expires_at,
        )

    def _get_valid_request(self, connection, request_id, owner_id):
        row = connection.execute(
            """
            SELECT * FROM approval_requests
            WHERE request_id = ? AND owner_id = ?
            """,
            (request_id, owner_id),
        ).fetchone()

        if row is None:
            raise PolicyError("Approval request unavailable.")

        if time.time() >= row["expires_at"]:
            if row["status"] in ("pending", "approved"):
                connection.execute(
                    """
                    UPDATE approval_requests
                    SET status = 'expired'
                    WHERE request_id = ? AND owner_id = ?
                    """,
                    (request_id, owner_id),
                )
                self._record(
                    connection,
                    request_id,
                    owner_id,
                    row["action"],
                    "expired",
                )

            connection.commit()
            raise PolicyError("Approval request has expired.")

        return row

    def approve(self, request_id, owner_id):
        owner_id = self._validate_owner(owner_id)

        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")

            try:
                row = self._get_valid_request(
                    connection, request_id, owner_id
                )

                if row["status"] != "pending":
                    raise PolicyError("Approval request is not pending.")

                connection.execute(
                    """
                    UPDATE approval_requests
                    SET status = 'approved'
                    WHERE request_id = ? AND owner_id = ?
                    """,
                    (request_id, owner_id),
                )

                self._record(
                    connection, request_id, owner_id,
                    row["action"], "approved"
                )
                connection.commit()

            except Exception:
                connection.rollback()
                raise

    def deny(self, request_id, owner_id):
        owner_id = self._validate_owner(owner_id)

        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")

            try:
                row = self._get_valid_request(
                    connection, request_id, owner_id
                )

                if row["status"] != "pending":
                    raise PolicyError("Approval request is not pending.")

                connection.execute(
                    """
                    UPDATE approval_requests
                    SET status = 'denied'
                    WHERE request_id = ? AND owner_id = ?
                    """,
                    (request_id, owner_id),
                )

                self._record(
                    connection, request_id, owner_id,
                    row["action"], "denied"
                )
                connection.commit()

            except Exception:
                connection.rollback()
                raise

    def consume(self, request_id, owner_id, action, category, payload):
        owner_id = self._validate_owner(owner_id)

        if not isinstance(category, ActionCategory):
            raise PolicyError("Invalid action category.")

        if not isinstance(payload, dict):
            raise PolicyError("Invalid action payload.")

        fingerprint = self._fingerprint(
            owner_id, action, category, payload
        )

        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")

            try:
                row = self._get_valid_request(
                    connection, request_id, owner_id
                )

                if row["status"] != "approved":
                    raise PolicyError("Action has not been approved.")

                if not secrets.compare_digest(
                    row["fingerprint"], fingerprint
                ):
                    raise PolicyError(
                        "Action, customer or payload differs from approval."
                    )

                connection.execute(
                    """
                    UPDATE approval_requests
                    SET status = 'consumed'
                    WHERE request_id = ? AND owner_id = ?
                    """,
                    (request_id, owner_id),
                )

                self._record(
                    connection, request_id, owner_id,
                    action, "consumed"
                )
                connection.commit()
                return True

            except Exception:
                connection.rollback()
                raise

    def audit_events(self, owner_id):
        owner_id = self._validate_owner(owner_id)

        with closing(self._connect()) as connection:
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
