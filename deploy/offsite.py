"""Opt-in encrypted restic snapshots. Never upload the live SQLite/WAL files."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from backup_database import create_backup
from operations import private_json
from database import Database
from database.maintenance import restore, verify
from database.schema import verify_integrity


TAG = "nex-ai-sqlite"
HOST = "nex-ai"
RESTIC = "/usr/bin/restic"


def configuration(path):
    settings = private_json(path)
    repo = settings["repository"]
    if (not re.fullmatch(r"s3:https://[A-Za-z0-9.-]+(?::[0-9]+)?/[a-z0-9.-]+/[\w/-]+", repo)
            or ".." in repo or repo.endswith("/") or settings.get("enabled") is not True):
        raise ValueError("Dedicated HTTPS S3 repository and explicit opt-in required")
    keep = settings.get("keep_last", 0)
    if type(keep) is not int or not (keep == 0 or 2 <= keep <= 3650):
        raise ValueError("Invalid retention")
    for field in ("password", "access_key", "secret_key"):
        value = settings[field]
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise ValueError("Missing storage credentials")
    if len(settings["password"]) < 32:
        raise ValueError("Repository password too short")
    return {
        "RESTIC_REPOSITORY": repo,
        "RESTIC_PASSWORD": settings["password"],
        "AWS_ACCESS_KEY_ID": settings["access_key"],
        "AWS_SECRET_ACCESS_KEY": settings["secret_key"],
    }, keep


def restic(env, *args, cwd=None, output=subprocess.PIPE):
    # No inherited cloud credentials, proxy, shell, credential arguments or remote diagnostics.
    return subprocess.run(
        [RESTIC, "--no-cache", *args], cwd=cwd, env={**env, "PATH": "/usr/bin:/bin"},
        stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
        check=True, timeout=1800,
    ).stdout


def recover(env, snapshot_id, destination, expected=None):
    if not re.fullmatch(r"[a-f0-9]{8,64}", snapshot_id):
        raise ValueError("Explicit snapshot ID required")
    # Only read the two fixed files, never extract arbitrary repository paths.
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        snapshot = Path(tmp) / "snapshot.db"
        for name in ("snapshot.db", "snapshot.db.sha256"):
            with (Path(tmp) / name).open("xb") as out:
                restic(env, "dump", snapshot_id, "/" + name, output=out)
        verify(snapshot)
        if expected is not None:
            with snapshot.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError("Remote snapshot did not match source")
        with closing(Database(snapshot).connect()) as conn:
            verify_integrity(conn)
        # Existing recovery semantics revoke stale sessions, devices and approvals.
        restore(snapshot, destination)
        with closing(Database(destination).connect()) as conn:
            verify_integrity(conn)


def publish(env, source, directory, keep, keep_local=0):
    snapshot = create_backup(source, directory, keep=keep_local)
    checksum = Path(str(snapshot) + ".sha256")
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        work = Path(tmp)
        os.link(snapshot, work / "snapshot.db")
        os.link(checksum, work / "snapshot.db.sha256")
        output = restic(env, "backup", "--json", "--host", HOST, "--tag", TAG,
                        "snapshot.db", "snapshot.db.sha256", cwd=work)
        summary = json.loads(output.splitlines()[-1])
        if summary["message_type"] != "summary":
            raise ValueError("Backup unavailable")
        snapshot_id = summary["snapshot_id"]
        recover(env, snapshot_id, work / "rehearsal.db", checksum.read_text().strip())
    # Retention is scoped to a dedicated repository and only runs after a real restore.
    if keep:
        restic(env, "forget", "--host", HOST, "--tag", TAG, "--group-by", "host,tags",
               "--keep-last", str(keep), "--prune")
    return snapshot_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("init")
    backup = commands.add_parser("backup")
    backup.add_argument("--source", type=Path, required=True)
    backup.add_argument("--directory", type=Path, required=True)
    backup.add_argument("--keep", type=int, default=0, help="Local snapshots to keep, 0 for all")
    recovery = commands.add_parser("recover")
    recovery.add_argument("snapshot_id")
    recovery.add_argument("destination", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        env, keep = configuration(args.config)
        if args.operation == "init":
            restic(env, "init")
        elif args.operation == "backup":
            snapshot_id = publish(env, args.source, args.directory, keep, args.keep)
            print(f"Encrypted snapshot verified by restore: {snapshot_id}")
        else:
            if args.destination.parent.stat().st_mode & 0o077:
                raise PermissionError("Recovery requires a private directory")
            recover(env, args.snapshot_id, args.destination)
            print("Recovery verified; no service paths changed.")
    except Exception:
        parser.exit(1, "Off-host backup operation failed; private details suppressed.\n")


if __name__ == "__main__":
    main()
