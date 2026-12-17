"""Backup and healthcheck tooling is exercised only on synthetic local state."""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading
import sqlite3

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from database import Database
from database.maintenance import verify
from deploy.backup_database import create_backup
from deploy.healthcheck import check


def test_verified_backup_uses_private_unique_artifacts_and_refuses_unsafe_paths(tmp_path):
    source = tmp_path / "synthetic.db"
    Database(source).initialize()
    directory = tmp_path / "backups"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)

    first = create_backup(source, directory, minimum_free_mib=64)
    second = create_backup(source, directory, minimum_free_mib=64)
    assert first != second and first.is_file() and second.is_file()
    for snapshot in (first, second):
        verify(snapshot)
        assert snapshot.stat().st_mode & 0o077 == 0
        assert Path(str(snapshot) + ".sha256").stat().st_mode & 0o077 == 0

    with pytest.raises(OSError, match="free space"):
        create_backup(source, directory, minimum_free_mib=1_048_576)

    public_dir = tmp_path / "public"
    public_dir.mkdir(mode=0o755)
    public_dir.chmod(0o755)
    with pytest.raises(ValueError, match="private"):
        create_backup(source, public_dir)

    symlink = tmp_path / "linked.db"
    symlink.symlink_to(source)
    with pytest.raises(ValueError, match="private"):
        create_backup(symlink, directory)

    journal_link = Path(str(source) + "-journal")
    journal_link.symlink_to(source)
    with pytest.raises(ValueError, match="sidecar"):
        create_backup(source, directory)


def test_local_healthcheck_is_loopback_only_and_read_only(tmp_path):
    database = tmp_path / "health.db"
    db = Database(database)
    db.initialize()
    requests = []

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"healthy"}')

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        check(f"http://127.0.0.1:{server.server_port}/health", database, minimum_free_mib=64)
        assert requests == ["/health"]
        with closing(db.connect()) as conn:
            assert conn.execute("SELECT count(*) FROM customers").fetchone()[0] == 0
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 11
        for url in (
            f"https://127.0.0.1:{server.server_port}/health",
            "http://127.0.0.1:0/health",
            f"http://example.invalid:{server.server_port}/health",
            f"http://127.0.0.1:{server.server_port}/other",
        ):
            with pytest.raises(ValueError):
                check(url, database, minimum_free_mib=64)
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()


def test_backup_and_healthcheck_reject_corrupt_or_wrong_revision_databases(tmp_path):
    directory = tmp_path / "backups"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    wrong = tmp_path / "not-sqlite.db"
    wrong.write_bytes(b"not a database")
    with pytest.raises(ValueError, match="SQLite"):
        create_backup(wrong, directory)

    database = tmp_path / "wrong-revision.db"
    Database(database).initialize()
    # A temporary, synthetic database is changed only to assert fail-closed behavior.
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("PRAGMA user_version=10")

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"healthy"}')

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with pytest.raises(RuntimeError, match="identity"):
            check(
                f"http://127.0.0.1:{server.server_port}/health",
                database,
                minimum_free_mib=64,
            )
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()
