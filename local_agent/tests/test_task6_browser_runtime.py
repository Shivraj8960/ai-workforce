import asyncio
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path

from local_agent.browser_runtime import BrowserOperationError, BrowserRuntime
from local_agent.file_store import WorkspaceFiles


class FakeLocator:
    async def inner_text(self, **_kwargs):
        return "Synthetic isolated page"


class FakePage:
    def __init__(self):
        self.url = "about:blank"
        self.closed = False

    def is_closed(self):
        return self.closed

    async def goto(self, url, **_kwargs):
        self.url = url

    async def title(self):
        return "Synthetic title"

    def locator(self, _selector):
        return FakeLocator()


class BrokenInspectionPage:
    def locator(self, _selector):
        raise RuntimeError("synthetic page inspection failure")


class FakeContext:
    def __init__(self):
        self.route_handler = None
        self.options = None
        self.closed = False
        self.page = FakePage()

    async def route(self, _pattern, handler):
        self.route_handler = handler

    async def new_page(self):
        return self.page

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self):
        self.context = FakeContext()
        self.context_options = None
        self.closed = False

    async def new_context(self, **options):
        self.context_options = options
        return self.context

    async def close(self):
        self.closed = True


class FakeChromium:
    def __init__(self):
        self.launch_options = None
        self.browser = FakeBrowser()

    async def launch(self, **options):
        self.launch_options = options
        return self.browser


class FakePlaywright:
    def __init__(self):
        self.chromium = FakeChromium()
        self.stopped = False

    async def stop(self):
        self.stopped = True


class FakePlaywrightManager:
    def __init__(self, runtime):
        self.runtime = runtime
        self.stopped = False

    async def start(self):
        return self.runtime

    async def stop(self):
        self.stopped = True


class RouteRequest:
    def __init__(self, url, method="GET", resource_type="document"):
        self.url = url
        self.method = method
        self.resource_type = resource_type


class FakeRoute:
    def __init__(self, url):
        self.request = RouteRequest(url)
        self.aborted = False
        self.continued = False

    async def abort(self):
        self.aborted = True

    async def continue_(self):
        self.continued = True


class IsolatedBrowserRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_driver_start_releases_manager_and_redacts_error(self):
        browser = BrowserRuntime(None)
        with patch("playwright.async_api.async_playwright") as factory:
            manager = factory.return_value
            manager.start = AsyncMock(side_effect=PermissionError("private-driver-path"))
            with self.assertLogs("local_agent.browser_runtime", "WARNING") as logs:
                with self.assertRaises(BrowserOperationError) as caught:
                    await browser._ensure_browser()
            manager.__aexit__.assert_awaited_once()

        self.assertIn("Playwright driver startup failed: permission denied", logs.output[0])
        self.assertNotIn("private-driver-path", str(caught.exception) + str(logs.output))

    async def test_failed_launch_stops_driver_and_allows_sandboxed_retry(self):
        browser = BrowserRuntime(None)
        failed, retry = FakePlaywright(), FakePlaywright()
        failed.stop = AsyncMock()
        failed.chromium.launch = AsyncMock(side_effect=RuntimeError(
            "Chromium sandboxing failed!\n--user-data-dir=/private-profile-path"
        ))
        with patch("playwright.async_api.async_playwright") as factory:
            factory.return_value.start = AsyncMock(side_effect=[failed, retry])
            with self.assertLogs("local_agent.browser_runtime", "WARNING") as logs:
                with self.assertRaises(BrowserOperationError) as caught:
                    await browser._ensure_browser()
            self.assertIn("Chromium launch failed: no usable Chromium sandbox", logs.output[0])
            self.assertNotIn("private-profile-path", str(caught.exception) + str(logs.output))
            failed.stop.assert_awaited_once()
            self.assertTrue(failed.chromium.launch.await_args.kwargs["chromium_sandbox"])
            await browser._ensure_browser()
            self.assertTrue(retry.chromium.launch_options["chromium_sandbox"])
            await browser.close()
            self.assertTrue(retry.stopped)
            failed.stop.assert_awaited_once()

    async def test_cancelled_launch_stops_driver_and_propagates_cancellation(self):
        browser = BrowserRuntime(None)
        driver = FakePlaywright()
        driver.chromium.launch = AsyncMock(side_effect=asyncio.CancelledError)
        with patch("playwright.async_api.async_playwright") as factory:
            factory.return_value.start = AsyncMock(return_value=driver)
            with self.assertRaises(asyncio.CancelledError):
                await browser._ensure_browser()
        self.assertTrue(driver.stopped)

    async def test_cancelled_driver_handshake_stops_the_new_child(self):
        browser = BrowserRuntime(None)
        driver = FakePlaywright()
        spawned = asyncio.Event()
        ready = asyncio.Event()

        async def start():
            spawned.set()
            await ready.wait()
            return driver

        with patch("playwright.async_api.async_playwright") as factory:
            factory.return_value.start = start
            task = asyncio.create_task(browser._ensure_browser())
            await asyncio.wait_for(spawned.wait(), timeout=5)
            task.cancel()
            ready.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(driver.stopped)
        self.assertIsNone(driver.chromium.launch_options)

    async def test_challenge_detection_fails_closed_when_inspection_fails(self):
        self.assertTrue(await BrowserRuntime._challenge_detected(BrokenInspectionPage()))

    async def test_nonstandard_ports_are_rejected(self):
        with self.assertRaises(BrowserOperationError):
            from local_agent.browser_runtime import _url_host
            _url_host("https://example.com:8443/")

    async def test_uses_fresh_ephemeral_context_and_blocks_unapproved_hosts(self):
        with tempfile.TemporaryDirectory() as root:
            runtime_driver = FakePlaywright()
            manager = FakePlaywrightManager(runtime_driver)
            api_module = types.ModuleType("playwright.async_api")
            api_module.async_playwright = lambda: manager
            workspace = WorkspaceFiles(Path(root) / "workspace")
            browser = BrowserRuntime(workspace)

            with patch.dict(sys.modules, {"playwright.async_api": api_module}), \
                    patch(
                        "local_agent.browser_runtime._host_is_public",
                        new_callable=AsyncMock,
                        return_value=True,
                    ):
                result = await browser.execute(
                    "browser_open",
                    {
                        "url": "https://example.com",
                        "session_id": "a" * 32,
                    },
                    ["browser.host:example.com", "browser.navigate"],
                )
                self.assertEqual(result["title"], "Synthetic title")
                self.assertTrue(runtime_driver.chromium.launch_options["headless"])
                self.assertTrue(runtime_driver.chromium.launch_options["chromium_sandbox"])
                self.assertNotIn("user_data_dir", runtime_driver.chromium.launch_options)
                self.assertEqual(
                    runtime_driver.chromium.browser.context_options["service_workers"],
                    "block",
                )
                self.assertTrue(
                    runtime_driver.chromium.browser.context_options["accept_downloads"]
                )

                denied = FakeRoute("http://127.0.0.1/private")
                await runtime_driver.chromium.browser.context.route_handler(denied)
                self.assertTrue(denied.aborted)
                allowed = FakeRoute("https://example.com/image.png")
                await runtime_driver.chromium.browser.context.route_handler(allowed)
                self.assertTrue(allowed.continued)

                await browser.close()
                self.assertTrue(runtime_driver.chromium.browser.context.closed)
                self.assertTrue(runtime_driver.chromium.browser.closed)
                self.assertTrue(runtime_driver.stopped)

    async def test_browser_cannot_navigate_outside_initial_allowlist(self):
        with tempfile.TemporaryDirectory() as root:
            browser = BrowserRuntime(
                WorkspaceFiles(Path(root) / "workspace")
            )
            with self.assertRaises(BrowserOperationError):
                await browser.execute(
                    "browser_open",
                    {
                        "url": "https://not-allowed.example",
                        "session_id": "b" * 32,
                    },
                    ["browser.host:example.com", "browser.navigate"],
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
