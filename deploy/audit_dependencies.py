"""Report every advisory; allow one time-limited CI-only exception."""
import datetime as dt
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
EXPIRES = dt.date(2027, 1, 15)
ADVISORY = {"CVE-2026-137940", "GHSA-rr9w-vmjp-9cg9"}


def permitted(name, version, vuln, today):
    identifiers = {vuln.get("id"), *vuln.get("aliases", [])}
    return (name.lower() == "pillow" and version == "13.0.0"
            and bool(identifiers & ADVISORY) and today < EXPIRES)


def scan(args):
    result = subprocess.run(
        [sys.executable, "-m", "pip_audit", "--format", "json",
         "--progress-spinner", "off", *args],
        cwd=ROOT, text=True, capture_output=True,
    )
    if result.returncode not in (0, 1):
        print(result.stderr, file=sys.stderr)
        raise RuntimeError("Dependency audit failed to run")
    try:
        dependencies = json.loads(result.stdout)["dependencies"]
    except (ValueError, KeyError, TypeError):
        print(result.stderr, file=sys.stderr)
        raise RuntimeError("Invalid dependency audit output") from None
    findings = []
    for dep in dependencies:
        if dep.get("skip_reason") or "version" not in dep:
            raise RuntimeError("Dependency could not be audited: " + dep.get("name", "unknown"))
        for vuln in dep.get("vulns", []):
            findings.append((dep["name"], dep["version"], vuln))
    if result.returncode == 1 and not findings:
        raise RuntimeError("Audit failed without a vulnerability report")
    return findings


def main():
    findings = []
    for args in (
        ["--require-hashes", "-r", "backend/requirements.lock"],
        ["-r", "backend/requirements-test.txt", "-r", "local_agent/requirements.txt"],
    ):
        findings.extend(scan(args))
    today = dt.datetime.now(dt.timezone.utc).date()
    allowed = []
    blocked = []
    for name, version, vuln in findings:
        line = f"{name} {version} {vuln['id']}"
        if permitted(name, version, vuln, today):
            allowed.append(line)
        else:
            blocked.append(line)
    for line in sorted(set(blocked)):
        print("BLOCKED:", line)
    if allowed:
        # The exception is valid only while the checked-in source guard passes.
        subprocess.run([sys.executable, "-m", "pytest", "-q",
                        "backend/test_pillow_surface.py"], cwd=ROOT, check=True)
        for line in sorted(set(allowed)):
            print(f"::warning title=Temporary CI exception::{line}; expires {EXPIRES}; release remains blocked")
    if blocked:
        return 1
    print("CI dependency policy passed; any exceptions above remain vulnerabilities.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
