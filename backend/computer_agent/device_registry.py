"""Isolated, owner-scoped device pairing and credential registry."""

import hashlib
import hmac
import os
import secrets
import sqlite3
import stat
import time
import uuid
from pathlib import Path


class DeviceRegistryError(Exception):
    pass


class DeviceRegistry:
    def __init__(
        self, db_path, pairing_ttl=300, rate_limit_secret=None
    ):
        self.db_path = Path(db_path).expanduser().resolve()
        self.pairing_ttl = int(pairing_ttl)

        if rate_limit_secret is None:
            rate_limit_secret = os.getenv("NEX_RATE_LIMIT_SECRET")

        if rate_limit_secret is not None:
            if not isinstance(rate_limit_secret, str):
                raise ValueError("Rate-limit secret must be a string")
            if len(rate_limit_secret.encode("utf-8")) < 32:
                raise ValueError(
                    "NEX_RATE_LIMIT_SECRET must contain at least 32 bytes"
                )

        self._rate_limit_secret = (
            rate_limit_secret.encode("utf-8")
            if rate_limit_secret is not None
            else None
        )

        if self.pairing_ttl < 30 or self.pairing_ttl > 900:
            raise ValueError("Pairing TTL must be between 30 and 900 seconds")

        self.db_path.parent.mkdir(
            parents=True,
            exist_ok=True,
            mode=0o700,
        )

        directory_mode = stat.S_IMODE(self.db_path.parent.stat().st_mode)
        if directory_mode & 0o077:
            raise PermissionError(
                "Device registry directory must have 700 permissions"
            )

        if self.db_path.exists():
            if not self.db_path.is_file():
                raise PermissionError(
                    "Device registry path is not a regular file"
                )

            file_mode = stat.S_IMODE(self.db_path.stat().st_mode)
            if file_mode & 0o077:
                raise PermissionError(
                    "Device registry database must have 600 permissions"
                )
        else:
            fd = os.open(
                self.db_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
            os.close(fd)

        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(
            str(self.db_path),
            timeout=5,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @staticmethod
    def _hash(value):
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _initialize(self):
        connection = self._connect()
        try:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS pairing_codes (
                    code_hash TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    used_at REAL
                );

                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    device_name TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'active'
                        CHECK(status IN ('active', 'revoked')),
                    created_at REAL NOT NULL,
                    last_seen REAL,
                    revoked_at REAL,
                    UNIQUE(owner_id, device_id)
                );

                CREATE INDEX IF NOT EXISTS idx_devices_owner
                    ON devices(owner_id);

                CREATE INDEX IF NOT EXISTS idx_pairing_owner
                    ON pairing_codes(owner_id);

               CREATE TABLE IF NOT EXISTS rate_limit_events (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   scope TEXT NOT NULL,
                   identifier_hash TEXT NOT NULL,
                   attempted_at REAL NOT NULL
               );

               CREATE INDEX IF NOT EXISTS idx_rate_limit_lookup
                   ON rate_limit_events(
                       scope, identifier_hash, attempted_at
                   );

               CREATE INDEX IF NOT EXISTS idx_rate_limit_expiry
                   ON rate_limit_events(attempted_at);

            """)
        finally:
            connection.close()
    def cleanup_pairing_codes(self, retention_seconds=86400):
        if not isinstance(retention_seconds, int) or not 0 <= retention_seconds <= 2592000:
            raise ValueError("Invalid cleanup retention period")

        now = time.time()
        cutoff = now - retention_seconds

        connection = self._connect()
        try:
            cursor = connection.execute(
                """
                DELETE FROM pairing_codes
                WHERE
                    (used_at IS NULL AND expires_at <= ?)
                    OR
                    (used_at IS NOT NULL AND used_at <= ?)
                """,
                (now, cutoff),
            )
            return cursor.rowcount
        finally:
            connection.close()

    def _rate_limit_hash(self, scope, identifier):
        if self._rate_limit_secret is None:
            raise RuntimeError(
                "NEX_RATE_LIMIT_SECRET is required for rate limiting"
            )

        message = f"{scope}\\0{identifier}".encode("utf-8")
        return hmac.new(
            self._rate_limit_secret,
            message,
            hashlib.sha256,
        ).hexdigest()

    def check_rate_limit(
        self, scope, identifier, limit, window_seconds
    ):
        allowed_scopes = {"pairing_create", "pairing_exchange"}

        if scope not in allowed_scopes:
            raise ValueError("Invalid rate-limit scope")

        if (
            not isinstance(identifier, str)
            or not identifier.strip()
            or len(identifier) > 256
        ):
            raise ValueError("Invalid rate-limit identifier")

        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Invalid rate limit")

        if (
            type(window_seconds) is not int
            or not 1 <= window_seconds <= 86400
        ):
            raise ValueError("Invalid rate-limit window")

        identifier_hash = self._rate_limit_hash(scope, identifier)
        now = time.time()
        cutoff = now - window_seconds

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")

            connection.execute(
                """
                DELETE FROM rate_limit_events
                WHERE scope = ?
                  AND identifier_hash = ?
                  AND attempted_at <= ?
                """,
                (scope, identifier_hash, cutoff),
            )

            count = connection.execute(
                """
                SELECT COUNT(*)
                FROM rate_limit_events
                WHERE scope = ?
                  AND identifier_hash = ?
                  AND attempted_at > ?
                """,
                (scope, identifier_hash, cutoff),
            ).fetchone()[0]

            if count >= limit:
                connection.commit()
                return False

            connection.execute(
                """
                INSERT INTO rate_limit_events
                    (scope, identifier_hash, attempted_at)
                VALUES (?, ?, ?)
                """,
                (scope, identifier_hash, now),
            )

            connection.commit()
            return True

        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def cleanup_rate_limits(self, retention_seconds=86400):
        if (
            type(retention_seconds) is not int
            or not 0 <= retention_seconds <= 2592000
        ):
            raise ValueError("Invalid rate-limit cleanup retention")

        cutoff = time.time() - retention_seconds
        connection = self._connect()
        try:
            cursor = connection.execute(
                """
                DELETE FROM rate_limit_events
                WHERE attempted_at <= ?
                """,
                (cutoff,),
            )
            return cursor.rowcount
        finally:
            connection.close()

    def create_pairing_code(self, owner_id):
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("Valid owner_id is required")

        self.cleanup_pairing_codes()    

        code = secrets.token_urlsafe(32)
        now = time.time()

        connection = self._connect()
        try:
            connection.execute(
                """
                INSERT INTO pairing_codes
                    (code_hash, owner_id, created_at, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    self._hash(code),
                    owner_id,
                    now,
                    now + self.pairing_ttl,
                ),
            )
        finally:
            connection.close()

        return {
            "pairing_code": code,
            "expires_at": now + self.pairing_ttl,
        }

    def exchange_pairing_code(self, code, device_id, device_name):
        if not isinstance(code, str) or not 32 <= len(code) <= 128:
            raise DeviceRegistryError("Invalid or expired pairing code")

        try:
            canonical_device_id = str(uuid.UUID(device_id))
        except (ValueError, TypeError, AttributeError):
            raise DeviceRegistryError("Invalid device ID")

        if not isinstance(device_name, str):
            raise DeviceRegistryError("Invalid device name")

        device_name = device_name.strip()
        if not device_name or len(device_name) > 100:
            raise DeviceRegistryError("Invalid device name")

        now = time.time()
        token = secrets.token_urlsafe(32)
        connection = self._connect()

        try:
            connection.execute("BEGIN IMMEDIATE")

            pairing = connection.execute(
                """
                SELECT owner_id, expires_at, used_at
                FROM pairing_codes
                WHERE code_hash = ?
                """,
                (self._hash(code),),
            ).fetchone()

            if (
                pairing is None
                or pairing["used_at"] is not None
                or pairing["expires_at"] <= now
            ):
                raise DeviceRegistryError(
                    "Invalid or expired pairing code"
                )

            connection.execute(
                """
                UPDATE pairing_codes
                SET used_at = ?
                WHERE code_hash = ? AND used_at IS NULL
                """,
                (now, self._hash(code)),
            )

            existing_device = connection.execute(
                """
                SELECT id, status
                FROM devices
                WHERE owner_id = ? AND device_id = ?
                """,
                (pairing["owner_id"], canonical_device_id),
            ).fetchone()

            if existing_device is not None and existing_device["status"] == "revoked":
                connection.execute(
                    "DELETE FROM devices WHERE id = ?",
                    (existing_device["id"],),
                )

            device_record_id = str(uuid.uuid4())

            connection.execute(
                """
                INSERT INTO devices (
                    id, owner_id, device_id, device_name,
                    token_hash, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    device_record_id,
                    pairing["owner_id"],
                    canonical_device_id,
                    device_name,
                    self._hash(token),
                    now,
                ),
            )

            connection.commit()

            return {
                "device_id": canonical_device_id,
                "device_record_id": device_record_id,
                "device_token": token,
                "status": "active",
            }

        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def authenticate_device(self, token):
        if not isinstance(token, str) or not 32 <= len(token) <= 128:
            return None

        connection = self._connect()
        try:
            now = time.time()

            connection.execute("BEGIN IMMEDIATE")

            row = connection.execute(
                """
                SELECT id, owner_id, device_id, device_name, status
                FROM devices
                WHERE token_hash = ? AND status = 'active'
                """,
                (self._hash(token),),
            ).fetchone()

            if row is None:
                connection.rollback()
                return None

            connection.execute(
                "UPDATE devices SET last_seen = ? WHERE id = ?",
                (now, row["id"]),
            )
            connection.commit()

            return dict(row)

        finally:
            connection.close()

    def list_devices(self, owner_id):
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT id, device_id, device_name, status,
                       created_at, last_seen, revoked_at
                FROM devices
                WHERE owner_id = ?
                ORDER BY created_at DESC
                """,
                (owner_id,),
            ).fetchall()

            return [dict(row) for row in rows]
        finally:
            connection.close()

    def revoke_device(self, owner_id, device_record_id):
        connection = self._connect()
        try:
            cursor = connection.execute(
                """
                UPDATE devices
                SET status = 'revoked', revoked_at = ?
                WHERE id = ? AND owner_id = ? AND status = 'active'
                """,
                (time.time(), device_record_id, owner_id),
            )
            return cursor.rowcount == 1
        finally:
            connection.close()
