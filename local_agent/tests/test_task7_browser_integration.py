import asyncio
import threading
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import AsyncMock, patch

try:
    from playwright.async_api import async_playwright
except ImportError:
    async_playwright = None

from local_agent.browser_runtime import BrowserRuntime
from local_agent.file_store import WorkspaceFiles


def _chromium_available():
    if async_playwright is None:
        return False
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as runtime:
            return Path(runtime.chromium.executable_path).is_file()
    except Exception:
        return False


class SyntheticSiteHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"""<!doctype html>
            <html><head><title>NEX synthetic browser check</title></head>
            <body><h1>Local synthetic website</h1>
            <label>Workspace name<input aria-label="Workspace name"></label>
            <button type="button" onclick="document.querySelector('output').textContent='Saved locally: '+document.querySelector('input').value">
                Save synthetic goal
            </button><output>Waiting for input</output></body></html>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


@unittest.skipUnless(_chromium_available(), "Isolated Playwright Chromium is not installed")
class SyntheticBrowserIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_chromium_automates_only_the_synthetic_local_website(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), SyntheticSiteHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        url = f"http://127.0.0.1:{port}/synthetic"

        original_url_host = __import__("local_agent.browser_runtime", fromlist=["_url_host"])._url_host

        def permit_only_test_site(value):
            parsed = urlsplit(value)
            if parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port == port:
                return "127.0.0.1"
            return original_url_host(value)

        temp_root = tempfile.TemporaryDirectory(prefix="nex-task7-browser-", dir="/tmp/opencode")
        workspace = WorkspaceFiles(Path(temp_root.name) / "workspace")
        browser = BrowserRuntime(workspace)
        try:
            with patch("local_agent.browser_runtime._url_host", side_effect=permit_only_test_site), \
                    patch(
                        "local_agent.browser_runtime._host_is_public",
                        new_callable=lambda: AsyncMock(return_value=True),
                    ):
                opened = await browser.execute("browser_open", {
                    "url": url, "session_id": "e" * 32,
                }, ["browser.host:127.0.0.1", "browser.navigate"])
                self.assertEqual(opened["title"], "NEX synthetic browser check")
                self.assertIn("Local synthetic website", opened["text"])

                await browser.execute("browser_fill", {
                    "session_id": "e" * 32,
                    "selector": "label:Workspace name",
                    "value": "Synthetic project",
                }, ["browser.interact"])
                await browser.execute("browser_click", {
                    "session_id": "e" * 32,
                    "selector": "role:button:Save synthetic goal",
                }, ["browser.interact"])
                observed = await browser.execute("browser_read", {
                    "session_id": "e" * 32, "mode": "text",
                }, ["browser.read"])
                self.assertIn("Saved locally", observed["text"])
                self.assertIn("Synthetic project", observed["text"])
        finally:
            await browser.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            temp_root.cleanup()


if __name__ == "__main__":
    unittest.main()
