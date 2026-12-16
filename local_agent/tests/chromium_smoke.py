"""Linux CI preflight: check the managed installation and start a sandboxed renderer."""

import asyncio
import os
import re
import subprocess
import tempfile
from importlib.metadata import version
from pathlib import Path

from local_agent.browser_runtime import BrowserRuntime
from local_agent.file_store import WorkspaceFiles


def check_installation(root):
    print(f"Python Playwright {version('playwright')}")
    # Playwright reports the full browser as executable_path, but headless
    # launches use the separately downloaded shell. Check both on this runner.
    for name in ("chrome", "chrome-headless-shell"):
        binaries = list(root.rglob(name))
        if len(binaries) != 1:
            raise SystemExit(f"Expected one {name} under PLAYWRIGHT_BROWSERS_PATH")
        binary = binaries[0].resolve()
        if not binary.is_relative_to(root) or not binary.is_file() or not os.access(binary, os.X_OK):
            raise SystemExit(f"Invalid or non-executable managed {name}")
        print(f"Checking $PLAYWRIGHT_BROWSERS_PATH/{binary.relative_to(root)}")
        result = subprocess.run(["ldd", binary], capture_output=True, text=True, timeout=10)
        if result.returncode or "not found" in result.stdout:
            missing = re.findall(r"^\s*([\w.+-]+) => not found", result.stdout, re.MULTILINE)
            raise SystemExit(f"Library check failed for {name}: {', '.join(missing) or 'ldd error'}")


def report_sandbox():
    print(f"Running as root: {os.geteuid() == 0}")
    for key in ("kernel.apparmor_restrict_unprivileged_userns", "kernel.unprivileged_userns_clone",
                "user.max_user_namespaces"):
        setting = Path("/proc/sys") / key.replace(".", "/")
        if setting.is_file():
            print(f"{key}={int(setting.read_text())}")
    # Policies can differ by executable; the actual Chromium launch is decisive.
    probe = subprocess.run(["unshare", "--user", "--map-root-user", "true"], capture_output=True)
    print(f"Unprivileged user namespace probe: {'allowed' if probe.returncode == 0 else 'denied'}")


async def smoke():
    root = Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]).resolve()
    check_installation(root)
    report_sandbox()
    with tempfile.TemporaryDirectory() as temp:
        runtime = BrowserRuntime(WorkspaceFiles(Path(temp) / "workspace"))
        try:
            context, _ = await runtime._new_context(set())
            page = await context.new_page()
            await page.set_content("<title>Sandbox smoke test</title>")
            if await page.title() != "Sandbox smoke test":
                raise SystemExit("Chromium renderer check failed")
            print("Sandboxed Chromium renderer ready")
        finally:
            await runtime.close()


if __name__ == "__main__":
    asyncio.run(smoke())
