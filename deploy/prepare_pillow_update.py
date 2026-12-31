"""Prepare a hash-locked Pillow update only after the official wheel exists."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
TARGET = "13.1.0"
PILLOW_BLOCK = re.compile(r"(?im)^pillow==[^\n]+(?:\n[ \t]+[^\n]*)*")


def wheel_hashes(metadata):
    if metadata.get("info", {}).get("version") != TARGET:
        return set()
    return {
        item["digests"]["sha256"]
        for item in metadata.get("urls", [])
        if not item.get("yanked") and item.get("packagetype") == "bdist_wheel"
        and "-cp313-cp313-" in item.get("filename", "")
        and "manylinux" in item["filename"] and item["filename"].endswith("x86_64.whl")
        and re.fullmatch(r"[a-f0-9]{64}", item.get("digests", {}).get("sha256", ""))
    }


def available():
    constraints = (ROOT / "backend/constraints.txt").read_text()
    match = re.search(r"(?im)^pillow==([\d.]+)$", constraints)
    if not match:
        raise ValueError("Expected an exact Pillow constraint")
    if tuple(map(int, match[1].split("."))) >= tuple(map(int, TARGET.split("."))):
        return set()
    if match[1] != "13.0.0":
        raise ValueError("Unexpected Pillow version; review update manually")
    url = f"https://pypi.org/pypi/Pillow/{TARGET}/json"
    try:
        with urllib.request.urlopen(url, timeout=20) as response:
            metadata = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return set()
        raise
    return wheel_hashes(metadata)


def replace_once(text, before, after):
    if text.count(before) != 1:
        raise ValueError(f"Unexpected source for {before}")
    return text.replace(before, after, 1)


def without_pillow(text):
    if len(PILLOW_BLOCK.findall(text)) != 1:
        raise ValueError("Expected exactly one Pillow lock entry")
    return PILLOW_BLOCK.sub("<PILLOW>", text)


def prepare(hashes):
    if not hashes:
        raise ValueError("Official CPython 3.13 Linux wheel is not available")
    names = ("backend/constraints.txt", "backend/requirements.txt",
             "backend/requirements.lock", "local_agent/requirements.txt",
             "local_agent/constraints.txt")
    original = {name: (ROOT / name).read_text() for name in names}
    changes = dict(original)
    for name, before, after in (
        ("backend/constraints.txt", "Pillow==13.0.0", f"Pillow=={TARGET}"),
        ("backend/requirements.txt", "Pillow>=13,<14", f"Pillow>={TARGET},<14"),
        ("local_agent/requirements.txt", "Pillow>=10,<14", f"Pillow>={TARGET},<14"),
    ):
        changes[name] = replace_once(changes[name], before, after)
    if re.search(r"(?im)^pillow", changes["local_agent/constraints.txt"]):
        raise ValueError("Unexpected Local Agent Pillow constraint")
    changes["local_agent/constraints.txt"] += f"Pillow=={TARGET}\n"
    with tempfile.TemporaryDirectory(prefix="nex-pillow-") as tmp:
        root = Path(tmp)
        for name in ("backend/constraints.txt", "backend/requirements.txt", "backend/requirements.lock"):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(changes[name])
        subprocess.run([
            "uv", "--no-config", "pip", "compile", "backend/requirements.txt",
            "--constraint", "backend/constraints.txt", "--generate-hashes",
            "--python-version", "3.13", "--python-platform", "x86_64-unknown-linux-gnu",
            "--only-binary=:all:", "--no-annotate", "--no-header",
            "--index-url", "https://pypi.org/simple", "--upgrade-package", "pillow",
            "--output-file", "backend/requirements.lock",
        ], cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        compiled = (root / "backend/requirements.lock").read_text()
    old = original["backend/requirements.lock"]
    # Preserve the existing two-line header and reject unrelated lock changes.
    header, body = "\n".join(old.splitlines()[:2]) + "\n", "\n".join(old.splitlines()[2:]) + "\n"
    match = PILLOW_BLOCK.search(compiled)
    if not match or not match[0].startswith(f"pillow=={TARGET}"):
        raise ValueError("Compiled lock does not contain the target Pillow version")
    if not any("sha256:" + digest in match[0] for digest in hashes):
        raise ValueError("Lock does not include the official target wheel hash")
    if without_pillow(body) != without_pillow(compiled):
        raise ValueError("Unrelated lock changes detected; review manually")
    changes["backend/requirements.lock"] = header + compiled
    # No project files are written until all validation has succeeded.
    for name, content in changes.items():
        if content != original[name]:
            (ROOT / name).write_text(content)


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true")
    group.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    hashes = available()
    if args.check:
        print("true" if hashes else "false")
    elif hashes:
        prepare(hashes)
        print("Pillow update prepared. Run the full regression and unfiltered audit.")
    else:
        raise SystemExit("Official target wheel unavailable or already installed")


if __name__ == "__main__":
    main()
