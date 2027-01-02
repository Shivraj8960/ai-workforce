"""Create and verify a private, non-overwriting SQLite snapshot for systemd."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import re
import shutil
import stat
import sqlite3
import sys

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))
from database.maintenance import backup, verify


def _rotate(directory, newest, keep):
    """Delete the oldest daily snapshots. Anything with another name, such as prechange.db, stays."""
    names = sorted((path.name for path in directory.iterdir()
                    if re.fullmatch(r"nex-ai-\d{8}T\d{6}\.\d{6}Z\.db", path.name)), reverse=True)
    for name in [name for name in names if name != newest.name][keep - 1:]:
        (directory / name).unlink()
        (directory / (name + ".sha256")).unlink(missing_ok=True)


def create_backup(source, directory, *, minimum_free_mib=512, keep=0):
    source, directory = Path(source).absolute(), Path(directory).absolute()
    if type(minimum_free_mib) is not int or not 64 <= minimum_free_mib <= 1_048_576:
        raise ValueError("Backup free-space threshold is invalid")
    if type(keep) is not int or not (keep == 0 or 2 <= keep <= 3650):
        raise ValueError("Backup retention is invalid")
    if (not source.is_file() or source.is_symlink() or not source.stat().st_mode & 0o400
            or not directory.is_dir() or directory.is_symlink()
            or directory.stat().st_mode & 0o077):
        raise ValueError("Expected a readable database and private backup directory")
    with source.open("rb") as stream:
        header = stream.read(16)
    if header != b"SQLite format 3\x00":
        raise ValueError("Source is not a SQLite database")
    source_bytes = source.stat().st_size
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(source) + suffix)
        if os.path.lexists(sidecar):
            if sidecar.is_symlink() or not sidecar.is_file():
                raise ValueError("Database sidecar path is unsafe")
            source_bytes += sidecar.stat().st_size
    minimum_bytes = max(minimum_free_mib * 1024**2, source_bytes * 2)
    if shutil.disk_usage(directory).free < minimum_bytes:
        raise OSError("Insufficient free space for a verified database snapshot")

    lock_path = directory / ".nex-ai-backup.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        lock_stat = os.fstat(fd)
        if (not stat.S_ISREG(lock_stat.st_mode) or stat.S_IMODE(lock_stat.st_mode) != 0o600
                or lock_stat.st_uid != os.geteuid()):
            raise PermissionError("Backup lock permissions are unsafe")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        snapshot = directory / f"nex-ai-{stamp}.db"
        backup(source, snapshot)
        verify(snapshot)
        manifest = snapshot.with_name(snapshot.name + ".sha256")
        if (snapshot.stat().st_mode & 0o077 or manifest.stat().st_mode & 0o077
                or snapshot.stat().st_size == 0):
            raise PermissionError("Backup artifacts failed private-file checks")
        with closing(sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True)) as conn:
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Snapshot integrity check failed")
        # Only now, so that a failing backup never costs an older one.
        if keep:
            _rotate(directory, snapshot, keep)
        return snapshot
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Take an atomic, verified, non-overwriting SQLite backup")
    parser.add_argument("--source", default="/var/lib/nex-ai/workforce.db")
    parser.add_argument("--directory", default="/var/lib/nex-ai-backups")
    parser.add_argument("--minimum-free-mib", type=int, default=512)
    parser.add_argument("--keep", type=int, default=0,
                        help="Daily snapshots to keep (2 to 3650), or 0 to keep them all")
    args = parser.parse_args(argv)
    if not 64 <= args.minimum_free_mib <= 1_048_576:
        parser.error("--minimum-free-mib must be between 64 and 1048576")
    if args.keep and not 2 <= args.keep <= 3650:
        parser.error("--keep must be 0 or between 2 and 3650")
    try:
        snapshot = create_backup(
            args.source, args.directory, minimum_free_mib=args.minimum_free_mib, keep=args.keep,
        )
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        parser.exit(1, "Database backup failed; source and snapshot details suppressed.\n")
    print(f"Database backup and checksum verified: {snapshot.name}")


if __name__ == "__main__":
    main()
