"""SQLite connection, transaction and startup boundaries for NEX AI."""

import fcntl
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .schema import APP_ID, SECURITY_ID, SECURITY_VERSION, VERSION, install, verify_integrity


class Database:
    def __init__(self, path, *, standalone=False):
        self.path = Path(path).expanduser().absolute()
        self.standalone = standalone
        self.application_id = SECURITY_ID if standalone else APP_ID
        self.version = SECURITY_VERSION if standalone else VERSION

    @contextmanager
    def exclusive(self):
        """One recovery owner per local database, for the entire ASGI lifespan."""
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("Another worker already owns this database") from None
            yield
        finally:
            os.close(fd)

    def _open(self):
        # Never silently recreate a database that disappeared while serving.
        conn = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=10)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA synchronous = FULL")
            # Overwrite deleted customer data instead of only marking its place as free.
            conn.execute("PRAGMA secure_delete = ON")
            return conn
        except BaseException:
            conn.close()
            raise

    def connect(self):
        conn = self._open()
        try:
            if self._identity(conn) != (self.application_id, self.version):
                raise RuntimeError("Database requires an approved offline migration")
            return conn
        except BaseException:
            conn.close()
            raise

    @staticmethod
    def _identity(conn):
        return (
            conn.execute("PRAGMA application_id").fetchone()[0],
            conn.execute("PRAGMA user_version").fetchone()[0],
        )

    def initialize(self):
        """Bootstrap only an empty file. Existing databases must already match."""
        if not self.path.exists():
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        if self.path.is_symlink() or not self.path.is_file():
            raise PermissionError("Expected a regular database file")
        with closing(self._open()) as conn:
            identity = self._identity(conn)
            empty = identity == (0, 0) and not conn.execute(
                "SELECT 1 FROM sqlite_schema LIMIT 1"
            ).fetchone()
            if not empty and identity != (self.application_id, self.version):
                raise RuntimeError("Database requires an approved offline migration")
            if self.path.stat().st_mode & 0o077:
                raise PermissionError("Database permissions must restrict access to the owner")
            if conn.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
                raise RuntimeError("SQLite WAL is required")
            if empty:
                with atomic(conn):
                    install(conn, standalone=self.standalone)
                    verify_integrity(conn)

    @contextmanager
    def read(self):
        with closing(self.connect()) as conn:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")
            yield conn

    @contextmanager
    def transaction(self):
        with closing(self.connect()) as conn, atomic(conn):
            yield conn

    def require_active(self, conn, owner_id):
        # Standalone device/approval libraries receive identities from their
        # caller. The FastAPI store only accepts real, active customer rows.
        if self.standalone:
            conn.execute("INSERT OR IGNORE INTO customers(id) VALUES (?)", (owner_id,))
        if not conn.execute(
            "SELECT 1 FROM customers WHERE id = ? AND is_active = 1", (owner_id,)
        ).fetchone():
            raise ValueError("Inactive or unknown owner")


@contextmanager
def atomic(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
