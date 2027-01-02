"""SQLite connection, transaction and startup boundaries for NEX AI."""

import fcntl
import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path

from .schema import APP_ID, SECURITY_ID, SECURITY_VERSION, VERSION, install, verify_integrity


class _Idle:
    """Open connections of the running server that nobody uses at the moment.

    Opening one reads the whole schema, which costs more than most requests. Only the process
    that owns a database keeps connections, and it gives every one to a single user at a time.
    """
    LIMIT = 16
    PATIENCE = 10  # Seconds, as long as SQLite waits.

    def __init__(self):
        self.lock = threading.Lock()
        self.files = {}
        self.writers = {}

    @staticmethod
    def _file(path):
        try:
            info = os.stat(path)
        except OSError:
            return None  # Opening it again reports the problem.
        return info.st_dev, info.st_ino

    def start(self, path):
        with self.lock:
            self.files[path] = (self._file(path), [])
            self.writers[path] = threading.Lock()

    def stop(self, path):
        with self.lock:
            _, connections = self.files.pop(path, (None, []))
            self.writers.pop(path, None)
        for conn in connections:
            conn.close()

    @contextmanager
    def turn(self, path):
        """Wait for the turn to write.

        SQLite itself only looks again after a pause of up to 0.1 s, so with many customers
        everybody waited much longer than the others wrote. Its own lock still decides.
        """
        with self.lock:
            writer = self.writers.get(path)
        mine = writer is not None and writer.acquire(timeout=self.PATIENCE)
        try:
            yield
        finally:
            if mine:
                writer.release()

    def take(self, path):
        with self.lock:
            file, connections = self.files.get(path, (None, []))
            # A database that was removed or replaced must be noticed, as with a new connection.
            if not connections or self._file(path) != file:
                return None
            return connections.pop()

    def give(self, path, conn):
        with self.lock:
            file, connections = self.files.get(path, (None, None))
            if connections is not None and len(connections) < self.LIMIT and self._file(path) == file:
                connections.append(conn)
                return
        conn.close()


_idle = _Idle()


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
            _idle.start(self.path)
            try:
                yield
            finally:
                _idle.stop(self.path)
        finally:
            os.close(fd)

    def _open(self):
        # Never silently recreate a database that disappeared while serving.
        conn = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=10,
                               check_same_thread=False)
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
    def _connection(self):
        conn = _idle.take(self.path)
        try:
            if conn is None:
                conn = self.connect()
            elif self._identity(conn) != (self.application_id, self.version):
                raise RuntimeError("Database requires an approved offline migration")
            yield conn
            if conn.in_transaction:
                conn.rollback()
            conn.execute("PRAGMA query_only = OFF")
        except BaseException:
            # Its state is not certain, so nobody else gets it.
            if conn is not None:
                conn.close()
            raise
        _idle.give(self.path, conn)

    @contextmanager
    def read(self):
        with self._connection() as conn:
            conn.execute("PRAGMA query_only = ON")
            conn.execute("BEGIN")
            yield conn

    @contextmanager
    def transaction(self):
        with self._connection() as conn, _idle.turn(self.path), atomic(conn):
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
