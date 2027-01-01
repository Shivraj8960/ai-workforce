"""Entry point inside the sandbox image. Reads one JSON job from stdin and runs it.

Nothing here is trusted to protect the host: the container has no network, no
host files and hard limits. Exit status 90 means there was nothing to run.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

NOTHING = 90
WORK = Path("/work")


def run(*command):
    status = subprocess.run(
        command, cwd=WORK, stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT, check=False,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8",
             "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "PYTHONPATH": "/work", "NO_COLOR": "1"},
    ).returncode
    if status < 0:
        print("\nStopped by the sandbox, probably at its memory limit.", flush=True)
    return status


def tests(names):
    python = [name for name in names if re.fullmatch(r"(?:.*/)?(?:test_[^/]*|[^/]*_test)\.py", name)]
    node = [name for name in names if re.fullmatch(r"(?:.*/)?[^/]*\.test\.(?:js|mjs|cjs)", name)
            and "node_modules/" not in name]
    statuses = []
    if python:
        status = run("python", "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider", "--", *python)
        statuses.append(NOTHING if status == 5 else status)
    if node:
        statuses.append(run("node", "--test", "--test-reporter=spec", *node))
    ran = [status for status in statuses if status != NOTHING]
    return next((status for status in ran if status), 0) if ran else NOTHING


def main():
    job = json.load(sys.stdin)
    for name, text in job["files"].items():
        path = WORK / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    sys.stdout.flush()
    if job["mode"] == "tests":
        status = tests(sorted(job["files"]))
        sys.exit(status if status in (0, NOTHING) else 1)
    sys.exit(1 if run(job["mode"], next(iter(job["files"]))) else 0)


if __name__ == "__main__":
    os.chdir("/work")
    main()
