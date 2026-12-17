"""Isolated, owner-scoped device pairing and credential registry."""

import hashlib
import hmac
import json
import os
import secrets
import stat
import time
import uuid

from database import Database
from database.repositories import audit


class DeviceRegistryError(Exception):
    pass


class DeviceRegistry:
    def __init__(
        self, db_path=None, pairing_ttl=300, rate_limit_secret=None, *, database=None
    ):
        self.db = database or Database(db_path, standalone=True)
        self.db_path = self.db.path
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
            if not self.db_path.is_file() or self.db_path.is_symlink():
                raise PermissionError(
                    "Device registry path is not a regular file"
                )

            file_mode = stat.S_IMODE(self.db_path.stat().st_mode)
            if file_mode & 0o077:
                raise PermissionError(
                    "Device registry database must have 600 permissions"
                )
        if database is None:
            self.db.initialize()

    @staticmethod
    def _hash(value):
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def cleanup_pairing_codes(self, retention_seconds=86400):
        if not isinstance(retention_seconds, int) or not 0 <= retention_seconds <= 2592000:
            raise ValueError("Invalid cleanup retention period")

        now = time.time()
        cutoff = now - retention_seconds

        with self.db.transaction() as connection:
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

        with self.db.transaction() as connection:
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
                return False

            connection.execute(
                """
                INSERT INTO rate_limit_events
                    (scope, identifier_hash, attempted_at)
                VALUES (?, ?, ?)
                """,
                (scope, identifier_hash, now),
            )

            return True

    def cleanup_rate_limits(self, retention_seconds=86400):
        if (
            type(retention_seconds) is not int
            or not 0 <= retention_seconds <= 2592000
        ):
            raise ValueError("Invalid rate-limit cleanup retention")

        cutoff = time.time() - retention_seconds
        with self.db.transaction() as connection:
            cursor = connection.execute(
                """
                DELETE FROM rate_limit_events
                WHERE attempted_at <= ?
                """,
                (cutoff,),
            )
            return cursor.rowcount

    def create_pairing_code(self, owner_id):
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("Valid owner_id is required")

        self.cleanup_pairing_codes()

        code = secrets.token_urlsafe(32)
        now = time.time()

        with self.db.transaction() as connection:
            try:
                self.db.require_active(connection, owner_id)
            except ValueError:
                raise DeviceRegistryError("Inactive owner") from None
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
            audit(connection, owner_id, "pairing.created", owner_id)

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

        token = secrets.token_urlsafe(32)
        with self.db.transaction() as connection:
            now = time.time()
            pairing = connection.execute(
                """
                SELECT p.owner_id, p.expires_at, p.used_at
                FROM pairing_codes p JOIN customers c ON c.id=p.owner_id
                WHERE p.code_hash = ? AND c.is_active=1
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

            updated = connection.execute(
                """
                UPDATE pairing_codes
                SET used_at = ?
                WHERE code_hash = ? AND owner_id=? AND used_at IS NULL
                """,
                (now, self._hash(code), pairing["owner_id"]),
            )
            if updated.rowcount != 1:
                raise DeviceRegistryError("Invalid or expired pairing code")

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
                    "DELETE FROM devices WHERE id=? AND owner_id=? AND status='revoked'",
                    (existing_device["id"], pairing["owner_id"]),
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

            audit(connection, pairing["owner_id"], "device.registered", device_record_id)

            return {
                "device_id": canonical_device_id,
                "device_record_id": device_record_id,
                "device_token": token,
                "customer_id": pairing["owner_id"],
                "status": "active",
            }

    def authenticate_device(self, token):
        if not isinstance(token, str) or not 32 <= len(token) <= 128:
            return None

        with self.db.transaction() as connection:
            now = time.time()

            row = connection.execute(
                """
                SELECT d.id, d.owner_id, d.device_id, d.device_name, d.status
                FROM devices d JOIN customers c ON c.id=d.owner_id
                WHERE d.token_hash = ? AND d.status = 'active' AND c.is_active=1
                """,
                (self._hash(token),),
            ).fetchone()

            if row is None:
                return None

            connection.execute(
                "UPDATE devices SET last_seen = ? WHERE id = ? AND owner_id=?",
                (now, row["id"], row["owner_id"]),
            )

            return dict(row)

    def store_capabilities(self, owner_id, device_record_id, capabilities, protocol_version=1):
        if (not isinstance(capabilities, dict) or len(capabilities) > 100
                or type(protocol_version) is not int or protocol_version not in (1, 2)):
            raise DeviceRegistryError("Invalid device capabilities")
        packed = json.dumps(
            capabilities, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False,
        )
        if len(packed.encode("utf-8")) > 8192:
            raise DeviceRegistryError("Device capabilities exceed their limit")
        with self.db.transaction() as connection:
            device = connection.execute("""
                SELECT 1 FROM devices WHERE owner_id=? AND id=? AND status='active'
            """, (owner_id, device_record_id)).fetchone()
            if not device:
                raise DeviceRegistryError("Device is unavailable")
            exists = connection.execute("""
                SELECT 1 FROM sqlite_master WHERE type='table' AND name='device_capabilities'
            """).fetchone()
            if not exists:
                return
            connection.execute("""
                INSERT INTO device_capabilities(
                    owner_id,device_record_id,protocol_version,capabilities_json,updated_at
                ) VALUES(?,?,?,?,unixepoch())
                ON CONFLICT(owner_id,device_record_id) DO UPDATE SET
                    protocol_version=excluded.protocol_version,
                    capabilities_json=excluded.capabilities_json,updated_at=unixepoch()
            """, (owner_id, device_record_id, protocol_version, packed))

    def connection_event(self, owner_id, device_record_id, event, detail=""):
        if event not in {"online", "offline", "rejected", "revoked", "credential_rotated"}:
            raise ValueError("Invalid device connection event")
        with self.db.transaction() as connection:
            exists = connection.execute("""
                SELECT 1 FROM sqlite_master WHERE type='table' AND name='device_connection_events'
            """).fetchone()
            if exists:
                connection.execute("""
                    INSERT INTO device_connection_events(owner_id,device_record_id,event,detail)
                    SELECT ?,?,?,? WHERE EXISTS (
                        SELECT 1 FROM devices WHERE owner_id=? AND id=?
                    )
                """, (owner_id, device_record_id, event, detail[:200], owner_id, device_record_id))

    def rotate_credential(self, owner_id, device_record_id):
        """Replace the device secret atomically and return it exactly once."""
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise DeviceRegistryError("Valid owner_id is required")
        token = secrets.token_urlsafe(32)
        with self.db.transaction() as connection:
            changed = connection.execute("""
                UPDATE devices SET token_hash=?,last_seen=NULL
                WHERE owner_id=? AND id=? AND status='active'
            """, (self._hash(token), owner_id, device_record_id)).rowcount
            if changed != 1:
                raise DeviceRegistryError("Device not found or inactive")
            audit(connection, owner_id, "device.credential_rotated", device_record_id)
        self.connection_event(owner_id, device_record_id, "credential_rotated")
        return token

    def list_devices(self, owner_id):
        with self.db.read() as connection:
            has_capabilities = connection.execute("""
                SELECT 1 FROM sqlite_master WHERE type='table' AND name='device_capabilities'
            """).fetchone()
            if has_capabilities:
                rows = connection.execute("""
                    SELECT d.id,d.device_id,d.device_name,d.status,d.created_at,d.last_seen,
                        d.revoked_at,c.protocol_version,c.capabilities_json,c.updated_at capabilities_updated_at
                    FROM devices d LEFT JOIN device_capabilities c
                      ON c.owner_id=d.owner_id AND c.device_record_id=d.id
                    WHERE d.owner_id=? ORDER BY d.created_at DESC
                """, (owner_id,)).fetchall()
                result = []
                for row in rows:
                    item = dict(row)
                    item["device_record_id"] = item["id"]
                    item["capabilities"] = json.loads(item.pop("capabilities_json") or "{}")
                    result.append(item)
                return result
            rows = connection.execute("""
                SELECT id,device_id,device_name,status,created_at,last_seen,revoked_at
                FROM devices WHERE owner_id=? ORDER BY created_at DESC
            """, (owner_id,)).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["device_record_id"] = item["id"]
                item["capabilities"] = {}
                result.append(item)
            return result

    def revoke_device(self, owner_id, device_record_id):
        with self.db.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE devices
                SET status = 'revoked', revoked_at = ?
                WHERE id = ? AND owner_id = ? AND status = 'active'
                """,
                (time.time(), device_record_id, owner_id),
            )
            if cursor.rowcount == 1:
                audit(connection, owner_id, "device.revoked", device_record_id)
                return True
            return False
