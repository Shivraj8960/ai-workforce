"""Backup and healthcheck tooling is exercised only on synthetic local state."""

import asyncio
import base64
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import subprocess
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


def test_idle_service_supports_readonly_wal_backup_without_pinning_reads(tmp_path, monkeypatch):
    import main

    state = tmp_path / "state"
    backups = tmp_path / "backups"
    state.mkdir(mode=0o700)
    backups.mkdir(mode=0o700)
    source = state / "synthetic.db"
    monkeypatch.setattr(main, "DATABASE", str(source))
    monkeypatch.setenv("NEX_ENV", "testing")
    monkeypatch.setenv("NEX_JWT_SECRET", "testing-only-idle-wal-healthcheck-000000")
    # No worker polling or request connection to keep the WAL open by accident.
    monkeypatch.setattr(main.WorkflowWorker, "start", lambda self: None)

    async def idle():
        async with main.lifespan(main.app):
            with main.database().transaction() as conn:
                conn.execute("INSERT INTO customers(id,email,password_hash) VALUES('1','x@test.invalid','x')")
            assert Path(str(source) + "-wal").stat().st_size > 0
            state.chmod(0o500)
            try:
                for file in state.iterdir():
                    file.chmod(0o400)
                # A separate process must see the committed, uncheckpointed row.
                subprocess.run([
                    sys.executable, "-I", "-B", ROOT / "deploy/backup_database.py",
                    "--source", source, "--directory", backups, "--minimum-free-mib", "64",
                ], check=True, timeout=15)
                with closing(sqlite3.connect(next(backups.glob("*.db")))) as copy:
                    assert copy.execute("SELECT id FROM customers").fetchall() == [("1",)]
            finally:
                state.chmod(0o700)
                for file in state.iterdir():
                    file.chmod(0o600)
            with closing(main.database().connect()) as conn:
                assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0

    asyncio.run(idle())
    assert not Path(str(source) + "-shm").exists()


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


def test_only_the_newest_daily_backups_stay_and_a_failed_one_costs_nothing(tmp_path, monkeypatch):
    source = tmp_path / "synthetic.db"
    Database(source).initialize()
    directory = tmp_path / "backups"
    directory.mkdir(mode=0o700)
    others = ["prechange.db", "nex-ai-notes.db", "nex-ai-20200101T000000.000000Z.db.old"]
    for name in others:
        (directory / name).touch()
    taken = [create_backup(source, directory, minimum_free_mib=64, keep=2) for _ in range(4)]
    kept = {path.name for path in directory.glob("nex-ai-2*Z.db")}
    assert kept == {taken[2].name, taken[3].name}
    assert {path.name for path in directory.glob("*.sha256")} == {name + ".sha256" for name in kept}
    assert all((directory / name).exists() for name in others)

    monkeypatch.setattr("deploy.backup_database.verify", lambda path: (_ for _ in ()).throw(ValueError("broken")))
    with pytest.raises(ValueError, match="broken"):
        create_backup(source, directory, minimum_free_mib=64, keep=2)
    assert kept <= {path.name for path in directory.iterdir()}
    for wrong in (1, -1, True, 3651):
        with pytest.raises(ValueError, match="retention"):
            create_backup(source, directory, minimum_free_mib=64, keep=wrong)


def test_the_example_settings_pass_the_preflight_once_the_secrets_are_filled_in():
    settings = {}
    for line in (ROOT / "deploy/nex-ai.env.example").read_text().splitlines():
        if line and not line.startswith("#"):
            name, value = line.split("=", 1)
            settings[name] = value.replace("example.com", "test.invalid").replace("example.net", "test.invalid")
    for name in ("NEX_JWT_SECRET", "NEX_API_KEY", "NEX_RATE_LIMIT_SECRET", "OPENAI_API_KEY"):
        settings[name] = secrets.token_hex(32)
    settings["NEX_AI_CREDENTIAL_ENCRYPTION_KEY"] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    settings |= {"NEX_DATABASE_PATH": "/var/lib/nex-ai/workforce.db", "PYTHON_DOTENV_DISABLED": "1"}
    result = subprocess.run([sys.executable, "-I", "-B", ROOT / "deploy/cloud/preflight.py"],
                            env=settings, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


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
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 27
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
