"""Fail startup if the real service confinement cannot launch sandboxed Chromium."""

import os

from playwright.sync_api import sync_playwright

if os.geteuid() == 0:
    raise SystemExit("Chromium must run unprivileged")
with sync_playwright() as runtime:
    browser = runtime.chromium.launch(chromium_sandbox=True, timeout=15000)
    try:
        page = browser.new_page()
        page.set_content("<title>nex-isolated</title>", timeout=5000)
        if page.title() != "nex-isolated":
            raise RuntimeError("Chromium renderer preflight failed")
    finally:
        browser.close()
print("Sandboxed Chromium renderer ready")
