"""Small, private replay journal for at-most-once Local Agent commands."""

import os
import sqlite3
import stat
import time
from pathlib import Path

from .identity import state_directory


class ReplayJournal:
    def __init__(self, path: Path | None = None):
        self.path = path or state_directory() / "commands.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path.parent, 0o700)
        if self.path.exists() and (
            self.path.is_symlink() or not self.path.is_file()
            or stat.S_IMODE(self.path.stat().st_mode) & 0o077
        ):
            raise PermissionError("Local Agent replay journal permissions are unsafe")
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS executed_commands (
                    command_id TEXT PRIMARY KEY NOT NULL,
                    payload_sha256 TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('executing','completed','failed','cancelled')),
                    expires_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
            """)
        finally:
            conn.close()
        os.chmod(self.path, 0o600)

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.execute("PRAGMA trusted_schema=OFF")
        return connection

    def start(self, command_id: str, payload_sha256: str, expires_at: int) -> bool:
        now = int(time.time())
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM executed_commands WHERE expires_at < ?",
                (now - 86400,),
            )
            try:
                conn.execute("""
                    INSERT INTO executed_commands(command_id,payload_sha256,state,expires_at,updated_at)
                    VALUES(?,?,'executing',?,?)
                """, (command_id, payload_sha256, expires_at, now))
            except sqlite3.IntegrityError:
                conn.commit()
                return False
            conn.commit()
            return True
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def finish(self, command_id: str, state: str):
        if state not in {"completed", "failed", "cancelled"}:
            raise ValueError("Invalid replay journal state")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""
                UPDATE executed_commands SET state=?,updated_at=?
                WHERE command_id=? AND state='executing'
            """, (state, int(time.time()), command_id))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()
