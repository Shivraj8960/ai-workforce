#!/usr/bin/env python3
"""Stage versioned container contexts and a Local Agent source bundle from Git."""
import argparse
import hashlib
import io
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from deploy import release

AGENT_FILES = {
    "__init__.py", "__main__.py", "apps.py", "browser_runtime.py", "capabilities.py",
    "config.py", "connection.py", "credentials.py", "desktop_runtime.py",
    "executor.py", "file_store.py", "folders.py", "identity.py", "main.py", "pairing.py",
    "private_files.py", "security.py", "sign_ins.py", "state_store.py", "wayland_portal.py",
    "windows_desktop.py", "windows_fields.py", "README.md", "requirements.txt", "constraints.txt",
}
TOOLS = {
    "release_tools/containers/backend.Dockerfile": "backend-context/Dockerfile",
    "release_tools/containers/frontend.Dockerfile": "frontend-context/Dockerfile",
    "release_tools/containers/nginx.conf": "frontend-context/nginx.conf",
    "release_tools/compose.yaml": "compose.yaml",
    "release_tools/smoke.sh": "smoke.sh",
}


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def read_blob(commit, name):
    if (not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", name)
            or any(part in {".", ".."} for part in name.split("/"))):
        raise ValueError(f"Invalid tracked path: {name}")
    entry = git("ls-tree", "-z", commit, "--", name)
    if not entry or entry.count(b"\0") != 1:
        raise ValueError(f"Missing or ambiguous tracked file: {name}")
    meta, actual = entry[:-1].split(b"\t", 1)
    mode, kind, oid = meta.split()
    if actual.decode() != name or mode not in (b"100644", b"100755") or kind != b"blob":
        raise ValueError(f"Not a regular tracked file: {name}")
    return git("cat-file", "blob", oid.decode())


def sums(files):
    return "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                   for name, data in sorted(files.items())).encode()


def agent_zip(commit):
    files = {f"local_agent/{name}": read_blob(commit, f"local_agent/{name}")
             for name in sorted(AGENT_FILES)}
    files["SHA256SUMS"] = sums(files)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(files.items()):
            item = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            item.external_attr = 0o100444 << 16
            item.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(item, data)
    return out.getvalue()


def stage(ref, output):
    commit = release.version(git("rev-parse", "--verify", "--end-of-options",
                                 ref + "^{commit}").decode().strip())
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    try:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            archive = release.build(Path(tmp), commit)
            _, files = release.unpack(archive, release.digest(archive))
            shutil.copyfile(archive, output / archive.name)
            shutil.copyfile(str(archive) + ".sha256", output / (archive.name + ".sha256"))
        for name, data in files.items():
            if name.startswith("backend/"):
                dest = output / "backend-context" / name
            elif name.startswith("frontend/"):
                dest = output / "frontend-context" / name
            else:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        for source, target in TOOLS.items():
            dest = output / target
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(read_blob(commit, source))
        agent_name = f"nex-ai-local-agent-{commit}.zip"
        (output / agent_name).write_bytes(agent_zip(commit))
        (output / "VERSION").write_text(commit + "\n")
        (output / (agent_name + ".sha256")).write_bytes(
            sums({agent_name: (output / agent_name).read_bytes()}))
        inventory = {p.relative_to(output).as_posix(): p.read_bytes()
                     for p in output.rglob("*") if p.is_file()}
        (output / "SHA256SUMS").write_bytes(sums(inventory))
        print(f"Staged {commit} in {output}")
    except BaseException:
        shutil.rmtree(output)
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    stage(args.ref, args.output)


if __name__ == "__main__":
    main()
