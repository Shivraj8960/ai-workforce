"""Build from a Git object, install once, then atomically select a complete release."""

import argparse
import fcntl
import gzip
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid


PROJECT = Path(__file__).resolve().parents[1]
PRODUCTION = Path("/opt/nex-ai")
LOCK = "backend/requirements.lock"
# Playwright 1.65.2 downloads Chromium and headless shell 1255 and FFmpeg
# 1013 outside pip. Pin their unpacked Linux x86_64 files independently.
BROWSERS = "backend/venv/lib/python3.13/site-packages/playwright/driver/package/.local-browsers/"
BROWSER_SHA256 = "55c77d1b8892ab9927bb6bee8fd392767fc9cd6b158eb4cbb00db5683a6e7060"
REQUIRED = {"backend/main.py", LOCK, "frontend/index.html", "frontend/app.js",
            "deploy/nginx/nex-ai.conf", "deploy/systemd/nex-ai.service"}


def version(value):
    if not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("Expected a full Git commit ID")
    return value


def allowed(name):
    # Never archive the working tree, a venv, operational data or test fixtures.
    path = Path(name)
    if not re.fullmatch(r"[\w.-]+(?:/[\w.@-]+)+", name, re.ASCII) or any(
        part.startswith(".") for part in name.split("/")
    ):
        return False
    if path.name.startswith("test_") or path.name in {
        "conftest.py", "reset_test_password.py", "patch_research.py", "payment_sandbox.py",
    }:
        return False
    if path.parent == Path("frontend"):
        return path.suffix in {".html", ".css", ".js"}
    if path.parts[0] == "backend":
        return (name in {LOCK, "backend/constraints.txt", "backend/requirements.txt"}
                or (path.suffix in {".py", ".sql"} and path.parent.as_posix() in {
                    "backend", "backend/computer_agent", "backend/computer_agent/runtime",
                    "backend/workforce", "backend/database",
                }))
    return (path.parent == Path("deploy") and path.suffix == ".py"
            or path.parent == Path("deploy/systemd") and path.suffix in {".timer", ".service"}
            or name == "deploy/nginx/nex-ai.conf"
            or path.parent == Path("deploy/code_runner") and (path.suffix in {".py", ".service"} or path.name == "Dockerfile")
            or path.parent == Path("deploy/legal") and path.suffix == ".md"
            or path.parent == Path("deploy/cloud") and path.suffix in {".sh", ".conf", ".py"})


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def manifest(files):
    return "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                   for name, data in sorted(files.items())).encode()


def build(output, ref):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=PROJECT)

    commit = version(git("rev-parse", "--verify", "--end-of-options",
                         ref + "^{commit}").decode().strip())
    files = {"VERSION": (commit + "\n").encode()}
    for entry in git("ls-tree", "-rz", commit, "--", "backend", "frontend", "deploy").split(b"\0"):
        if not entry:
            continue
        meta, raw_name = entry.split(b"\t", 1)
        name = raw_name.decode()
        if allowed(name):
            mode, kind, oid = meta.split()
            if kind != b"blob" or mode not in (b"100644", b"100755"):
                raise ValueError("Release inputs must be regular Git blobs")
            files[name] = git("cat-file", "blob", oid.decode())
    if not REQUIRED <= files.keys():
        raise ValueError("Commit lacks required release inputs (including the runtime lock)")
    files["SHA256SUMS"] = manifest(files)
    output.mkdir(parents=True, exist_ok=True)
    archive = output / f"nex-ai-{commit}.tar.gz"
    with tempfile.TemporaryDirectory(dir=output) as work:
        temp = Path(work) / "archive"
        with temp.open("wb") as raw, gzip.GzipFile(
            fileobj=raw, mode="wb", filename="", mtime=0
        ) as compressed, tarfile.open(fileobj=compressed, mode="w") as tar:
            for name, data in sorted(files.items()):
                info = tarfile.TarInfo(name)
                info.mode, info.size = 0o444, len(data)
                tar.addfile(info, io.BytesIO(data))
        checksum = Path(work) / "checksum"
        checksum.write_text(f"{digest(temp)}  {archive.name}\n")
        for path in (temp, checksum):
            path.chmod(0o444)
        os.link(temp, archive)
        os.link(checksum, str(archive) + ".sha256")
        print(checksum.read_text(), end="")
    return archive


def unpack(archive, expected):
    # The digest must come from the approved build, not the upload directory.
    data = archive.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Archive digest mismatch")
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for item in tar:
            if (not item.isreg() or item.name in files or
                    item.name not in {"SHA256SUMS", "VERSION"} and not allowed(item.name)):
                raise ValueError("Unexpected release entry")
            files[item.name] = tar.extractfile(item).read()
    if files.pop("SHA256SUMS", None) != manifest(files) or not REQUIRED <= files.keys():
        raise ValueError("Invalid release manifest")
    return version(files["VERSION"].decode().strip()), files


def check_runtime():
    if (sys.version_info[:2] != (3, 13) or platform.python_implementation() != "CPython"
            or platform.machine() != "x86_64" or not sys.platform.startswith("linux")):
        raise RuntimeError("This lock requires CPython 3.13 on x86_64 Linux")
    if sqlite3.sqlite_version_info < (3, 38):
        raise RuntimeError("SQLite >=3.38 required")
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("SELECT unixepoch(), json_valid('{}')").fetchone()
    finally:
        conn.close()


def inventory(directory):
    # Cover the installed interpreter links and dependencies as well as source.
    result = {}
    for path in directory.rglob("*"):
        name = path.relative_to(directory).as_posix()
        if path.is_symlink():
            result[name] = "link:" + os.readlink(path)
        elif path.is_file() and name != ".installed.json":
            result[name] = digest(path)
    return result


def browser_digest(files):
    # Only the installer registration in .links depends on the absolute
    # release path. It is still checked by the per-installation inventory.
    tree = {name.removeprefix(BROWSERS): value for name, value in files.items()
            if name.startswith(BROWSERS) and not name.startswith(BROWSERS + ".links/")}
    return hashlib.sha256(json.dumps(tree, sort_keys=True).encode()).hexdigest()


def install(root, archive, expected, wheels, chromium):
    check_runtime()
    commit, files = unpack(archive, expected)
    releases = root / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    directory = releases / commit
    # Virtualenv scripts contain absolute paths. Build in the final private
    # directory; it is selectable only after successful installation and seal.
    directory.mkdir(mode=0o700)
    try:
        for name, data in {**files, "SHA256SUMS": manifest(files)}.items():
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o444)
        venv = directory / "backend/venv"
        env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PIP_CONFIG_FILE": os.devnull,
               "PLAYWRIGHT_BROWSERS_PATH": "0", "PYTHONDONTWRITEBYTECODE": "1"}
        subprocess.run([sys.executable, "-I", "-B", "-m", "venv", venv], env=env, check=True)
        python = [venv / "bin/python", "-I", "-B", "-m"]
        pip = [*python, "pip", "--isolated", "--disable-pip-version-check", "--no-input"]
        source = ["--no-index", "--find-links", wheels.resolve()] if wheels else []
        subprocess.run([*pip, "install", "--only-binary=:all:", "--require-hashes", "--no-compile",
                        *source, "-r", directory / LOCK], check=True, env=env)
        subprocess.run([*pip, "check"], check=True, env=env)
        if chromium:
            subprocess.run([*python, "playwright", "install", "chromium"], check=True, env=env)
        installed = inventory(directory)
        if chromium and browser_digest(installed) != BROWSER_SHA256:
            raise ValueError("Playwright browser download checksum mismatch")
        receipt = directory / ".installed.json"
        receipt.write_text(json.dumps({"archive": expected, "files": installed},
                                      sort_keys=True))
        receipt.chmod(0o444)
        directory.chmod(0o755)
    except BaseException:
        shutil.rmtree(directory)
        raise
    print(f"Installed {commit}")


def verify(root, commit):
    directory = root / "releases" / version(commit)
    if (directory.is_symlink() or directory.stat().st_mode & 0o777 != 0o755
            or (directory / "VERSION").read_text().strip() != commit):
        raise ValueError("Invalid or incomplete release")
    receipt = json.loads((directory / ".installed.json").read_text())
    if inventory(directory) != receipt["files"]:
        raise ValueError("Installed release checksum mismatch")
    return receipt["archive"]


class Systemd:
    @staticmethod
    def stop():
        subprocess.run(["systemctl", "stop", "nex-ai.service"], check=True)

    @staticmethod
    def start():
        subprocess.run(["systemctl", "start", "nex-ai.service"], check=True)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=2)
            try:
                conn.request("GET", "/health")
                response = conn.getresponse()
                if response.status == 200 and json.loads(response.read(1024)) == {"status": "healthy"}:
                    subprocess.run(["systemctl", "is-active", "--quiet", "nex-ai.service"], check=True)
                    subprocess.run(["systemctl", "start", "nex-ai-healthcheck.service"], check=True)
                    return
            except (OSError, http.client.HTTPException):
                pass
            finally:
                conn.close()
            time.sleep(0.5)
        raise RuntimeError("New service failed readiness")


def select(root, target, expected, service=None):
    current = root / "current"

    def point(commit):
        if commit == "none":
            current.unlink()
        else:
            temp = root / f".current-{uuid.uuid4().hex}"
            temp.symlink_to("releases/" + version(commit))
            try:
                os.replace(temp, current)
            finally:
                temp.unlink(missing_ok=True)

    with (root / ".switch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = os.readlink(current) if os.path.lexists(current) else None
        if old != (None if expected == "none" else "releases/" + version(expected)):
            raise ValueError("Active release differs from --expect")
        if target == expected:
            raise ValueError("Release already active")
        verify(root, target)
        if old:
            verify(root, expected)
        if service:
            service.stop()
        try:
            point(target)
            if service:
                service.start()
        except BaseException:
            if service:
                service.stop()
            if current.is_symlink() and os.readlink(current) == "releases/" + target:
                point(expected)
            if service and old:
                service.start()
            raise
        print(f"Release switched: {expected} -> {target}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=PRODUCTION)
    commands = parser.add_subparsers(dest="action", required=True)
    builder = commands.add_parser("build")
    builder.add_argument("--ref", default="HEAD")
    builder.add_argument("--output", type=Path, required=True)
    installer = commands.add_parser("install")
    installer.add_argument("archive", type=Path)
    installer.add_argument("--sha256", required=True)
    installer.add_argument("--wheels", type=Path)
    installer.add_argument("--chromium", action="store_true")
    commands.add_parser("verify").add_argument("version", type=version)
    for operation in ("activate", "rollback"):
        switch = commands.add_parser(operation)
        switch.add_argument("version", type=version)
        switch.add_argument("--expect", required=True)
        switch.add_argument("--systemd", action="store_true")
    args = parser.parse_args()
    os.umask(0o022)
    if args.action == "build":
        build(args.output, args.ref)
        return
    root = args.root.resolve()
    if root == PRODUCTION and (os.geteuid() or root.stat().st_uid or root.stat().st_mode & 0o022):
        parser.error("Production root must be root-owned, protected and managed by root")
    if args.action == "install":
        if root == PRODUCTION and not args.chromium:
            parser.error("Production requires --chromium")
        install(root, args.archive, args.sha256, args.wheels, args.chromium)
    elif args.action == "verify":
        print("Verified archive SHA-256:", verify(root, args.version))
    else:
        if args.systemd != (root == PRODUCTION):
            parser.error("Use --systemd only and always for /opt/nex-ai")
        if args.action == "rollback" and args.expect == "none":
            parser.error("Rollback requires an active version")
        select(root, args.version, args.expect, Systemd if args.systemd else None)


if __name__ == "__main__":
    main()
