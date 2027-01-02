"""Saved sign-ins: what is kept, who can use it, and the whole path with a real browser."""

import asyncio
import json
import os
import tempfile
import threading
import time
import types
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from local_agent import browser_runtime, main
from local_agent.connection import AgentConnection
from local_agent.private_files import is_private, make_private
from local_agent.security import _validate_v2_parameters
from local_agent.sign_ins import SignIns, sign_in
from local_agent.tests.test_private_files import let_everyone_read

SITE = "shop.example.com"


def cookie(name, domain):
    return {"name": name, "value": "v", "domain": domain, "path": "/", "expires": -1,
            "httpOnly": True, "secure": False, "sameSite": "Lax"}


STATE = {
    "cookies": [cookie("own", SITE), cookie("sub", ".pay.shop.example.com"), cookie("shared", ".example.com"),
                cookie("parent-only", "example.com"), cookie("other", ".login.example.org"),
                cookie("lookalike", "notshop.example.com"), cookie("sibling", "mail.example.com")],
    "origins": [{"origin": "http://shop.example.com", "localStorage": [{"name": "t", "value": "1"}]},
                {"origin": "https://login.example.org", "localStorage": [{"name": "t", "value": "2"}]}],
}


class FakeKeyring:
    def __init__(self):
        self.saved = {}

    def get_password(self, service, name):
        return self.saved.get((service, name))

    def set_password(self, service, name, value):
        self.saved[service, name] = value

    def delete_password(self, service, name):
        del self.saved[service, name]


class Folder(unittest.TestCase):
    keyring = None

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.store = SignIns(self.folder / "sign-ins" / "owner" / "device")
        changed = patch("local_agent.sign_ins._keyring", lambda: self.keyring)
        changed.start()
        self.addCleanup(changed.stop)

    def file(self, site=SITE):
        return self.store.directory / (site + ".json")


class SignInStoreTests(Folder):
    def test_only_the_chosen_website_is_kept_in_a_private_file(self):
        self.assertEqual(self.store.save(SITE, STATE), "private_file")
        _, state = self.store.load(SITE)
        self.assertEqual([item["name"] for item in state["cookies"]], ["own", "sub", "shared"])
        self.assertEqual([item["origin"] for item in state["origins"]], ["http://shop.example.com"])
        self.assertNotIn("login.example.org", self.file().read_text())
        self.assertTrue(is_private(self.file()))
        self.assertTrue(is_private(self.store.directory))
        self.assertEqual([path.name for path in self.store.directory.iterdir()], [SITE + ".json"])

    def test_with_a_keyring_the_file_is_encrypted_and_useless_without_its_key(self):
        self.keyring = FakeKeyring()
        self.assertEqual(self.store.save(SITE, STATE), "os_keyring")
        self.assertNotIn("cookies", self.file().read_text())
        record, state = self.store.load(SITE)
        self.assertEqual(len(state["cookies"]), 3)
        self.store.save(SITE, STATE, replaces=record)
        self.assertEqual(len(self.keyring.saved), 1)
        self.assertEqual(self.store.load(SITE)[0], record)
        self.store.save(SITE, STATE)
        self.assertEqual(len(self.keyring.saved), 1, "the key of the replaced sign-in is gone")
        kept, self.keyring = self.keyring, None
        with self.assertRaisesRegex(LookupError, "cannot be opened"):
            self.store.load(SITE)
        self.keyring = kept
        self.assertTrue(self.store.forget(SITE))
        self.assertEqual(kept.saved, {})

    def test_old_damaged_and_shared_files_are_not_used(self):
        self.store.save(SITE, STATE)
        self.assertEqual([item["site"] for item in self.store.list()], [SITE])
        self.assertGreater(self.store.list()[0]["expires_at"], time.time() + 29 * 86400)
        let_everyone_read(self.file())
        self.assertEqual(self.store.list(), [])
        with self.assertRaises(PermissionError):
            self.store.load(SITE)
        make_private(self.file())
        with patch("local_agent.sign_ins.time.time", return_value=time.time() + 31 * 86400):
            with self.assertRaisesRegex(LookupError, "too old"):
                self.store.load(SITE)
        self.assertFalse(self.file().exists())
        self.store.save(SITE, STATE)
        self.file().write_text("{}")
        self.assertEqual(self.store.list(), [])

    def test_a_removed_or_renewed_sign_in_does_not_come_back(self):
        self.store.save(SITE, STATE)
        record, state = self.store.load(SITE)
        self.store.save(SITE, STATE)
        with self.assertRaisesRegex(LookupError, "replaced"):
            self.store.save(SITE, state, replaces=record)
        self.store.forget(SITE)
        with self.assertRaises(FileNotFoundError):
            self.store.save(SITE, state, replaces=record)
        self.assertEqual(self.store.list(), [])

    def test_using_a_sign_in_does_not_make_it_last_longer(self):
        self.store.save(SITE, STATE)
        before = self.store.list()
        record, state = self.store.load(SITE)
        with patch("local_agent.sign_ins.time.time", return_value=time.time() + 86400):
            self.store.save(SITE, state, replaces=record)
        self.assertEqual(self.store.list(), before)

    def test_names_cannot_leave_the_folder(self):
        for name in ("../x.com", "com", "localhost", "127.0.0.1", "a/b.com", "", None, "example.com/", "EXAMPLE.com"):
            with self.assertRaises(ValueError):
                self.store.load(name)

    def test_empty_sign_ins_and_too_many_are_refused(self):
        with self.assertRaisesRegex(ValueError, "nothing"):
            self.store.save("other.test", STATE)
        with patch("local_agent.sign_ins.MAX_SAVED", 1):
            self.store.save(SITE, STATE)
            self.store.save(SITE, STATE)
            with self.assertRaisesRegex(ValueError, "At most 1"):
                self.store.save("example.com", STATE)

    def test_each_customer_and_device_has_its_own_folder(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.folder)}):
            one, two = (SignIns.for_workspace(Path("/w") / owner / "device") for owner in ("a", "b"))
        one.save(SITE, STATE)
        self.assertEqual(two.list(), [])


class CommandTests(unittest.TestCase):
    def test_only_opening_a_page_of_that_website_can_name_a_sign_in(self):
        window = {"session_id": "a" * 32}
        _validate_v2_parameters("browser_open", {**window, "url": "https://shop.example.com/", "sign_in": "example.com"})
        _validate_v2_parameters("browser_open", {**window, "url": "https://shop.example.com/"})
        for action, values in (
            ("browser_open", {"url": "https://example.com/", "sign_in": "shop.example.com"}),
            ("browser_open", {"url": "https://example.org/", "sign_in": "example.com"}),
            ("browser_open", {"url": "https://notexample.com/", "sign_in": "example.com"}),
            ("browser_open", {"url": "https://example.com/", "sign_in": "../example.com"}),
            ("browser_open", {"url": "https://example.com/", "sign_in": None}),
            ("browser_new_tab", {"url": "https://example.com/", "sign_in": "example.com"}),
            ("browser_read", {"mode": "text", "sign_in": "example.com"}),
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                _validate_v2_parameters(action, {**window, **values})


class AgentTests(Folder, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        changed = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.folder)})
        changed.start()
        self.addCleanup(changed.stop)
        self.workspace = self.folder / "w" / "owner" / str(uuid.uuid4())
        self.store = SignIns.for_workspace(self.workspace)
        self.agent = AgentConnection(types.SimpleNamespace(
            websocket_url="ws://localhost/computer/agent/ws", device_token="t" * 40, execution_enabled=True,
            reconnect_max_seconds=1, workspace_directory=self.workspace))

    async def test_removing_the_computer_deletes_its_sign_ins(self):
        from websockets.exceptions import ConnectionClosedError
        from websockets.frames import Close
        self.store.save(SITE, STATE)
        self.agent._connect_once = AsyncMock(side_effect=ConnectionClosedError(Close(4410, ""), None))
        await self.agent.run()
        self.assertTrue(self.agent.revoked)
        self.assertFalse(self.file().exists())

    async def test_a_new_sign_in_is_reported_when_no_window_is_open(self):
        browser = types.SimpleNamespace(in_use=True)
        self.agent.executor = types.SimpleNamespace(browser=browser)
        websocket, rest = MagicMock(close=AsyncMock()), asyncio.sleep
        with patch("local_agent.connection.asyncio.sleep", lambda _seconds: rest(0.01)):
            watch = asyncio.create_task(self.agent._report_new_sign_ins(websocket, []))
            await rest(0.05)
            websocket.close.assert_not_awaited()
            self.store.save(SITE, STATE)
            await rest(0.05)
            websocket.close.assert_not_awaited()
            browser.in_use = False
            await asyncio.wait_for(watch, 1)
        websocket.close.assert_awaited_once()
        self.assertTrue(self.agent._refresh)


class CommandLineTests(Folder):
    def call(self, *arguments, **mocks):
        config = types.SimpleNamespace(workspace_directory=self.folder / "w" / "owner" / "device")
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.folder / "state")}), \
                patch("local_agent.main.AgentConfig.from_environment", return_value=config), \
                patch("local_agent.sign_ins.sign_in", AsyncMock(return_value="private_file", **mocks)) as used, \
                patch("builtins.print") as said:
            try:
                main.main(["sign-in", *arguments])
            finally:
                self.used = used
        return "\n".join(str(call.args[0]) for call in said.call_args_list)

    def test_address_site_and_messages(self):
        text = self.call("www.example.com/login")
        self.assertIn("NEX AI does not see what you type", text)
        self.assertIn("not encrypted", text)
        self.assertEqual(self.used.await_args.args[1:], ("https://www.example.com/login", "example.com"))
        self.call("https://accounts.example.com", "--site", "example.com")
        self.assertEqual(self.used.await_args.args[2], "example.com")
        self.assertIn("No sign-in is saved", self.call("--list"))
        self.assertIn("Nothing is saved", self.call("--remove", "example.com"))
        for bad in ("http://example.com", "https://user:x@example.com", "https://localhost", "https://192.168.1.4"):
            with self.subTest(bad), self.assertRaisesRegex(SystemExit, "not saved"):
                self.call(bad)
            self.used.assert_not_awaited()

    def test_giving_up_saves_nothing(self):
        with self.assertRaisesRegex(SystemExit, "Nothing was saved"):
            self.call("example.com", side_effect=EOFError)


class Shop(BaseHTTPRequestHandler):
    """Signs people in with a cookie that changes at every visit, like many real websites."""

    current = None

    def reply(self, text, *headers):
        body = ("<!doctype html><meta charset=utf-8>" + text).encode()
        self.send_response(200)
        for name, value in (("Content-Type", "text/html"), ("Content-Length", str(len(body))), *headers):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/login":
            return self.reply("""<title>Login</title><form method=post><input name=password type=password>
                <button>Sign in</button></form>""")
        if Shop.current and f"visit={Shop.current}" in (self.headers["Cookie"] or ""):
            return self.welcome()
        return self.reply("<title>Shop</title><p>Please sign in</p>")

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.welcome()

    def welcome(self):
        Shop.current = uuid.uuid4().hex
        self.reply("""<title>Shop</title><p>Hello Asha</p><p id=kept></p><script>
            const open = indexedDB.open("app", 1);
            open.onupgradeneeded = () => open.result.createObjectStore("s");
            open.onsuccess = () => {
                const store = open.result.transaction("s", "readwrite").objectStore("s"), old = store.get("k");
                old.onsuccess = () => {
                    document.querySelector("#kept").textContent = `local ${localStorage.k} database ${old.result}`;
                    localStorage.k = "yes"; store.put("yes", "k");
                };
            };</script>""", ("Set-Cookie", f"visit={Shop.current}; Path=/; HttpOnly"))

    def log_message(self, *_arguments):
        return


class RealBrowserTests(Folder, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        Shop.current = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def launch(self, playwright):
        return playwright.chromium.launch(headless=True, chromium_sandbox=True, args=[
            "--no-proxy-server", f"--host-resolver-rules=MAP *.example.com:80 127.0.0.1:{self.server.server_port}"])

    async def sign_in_by_hand(self):
        pages = []

        async def launch(playwright):
            browser = await self.launch(playwright)
            new_context = browser.new_context

            async def context(**options):
                made = await new_context(**options)
                made.on("page", lambda page: pages.append(page))
                return made
            browser.new_context = context
            return browser

        async def person():
            await pages[0].fill("input", "only the person types this")
            await pages[0].click("button")
            await pages[0].get_by_text("local undefined database undefined").wait_for()

        return await sign_in(self.store, f"http://{SITE}/login", SITE, done=person, launch=launch)

    async def test_signed_in_once_and_used_by_separate_windows(self):
        from playwright.async_api import async_playwright
        await self.sign_in_by_hand()
        self.assertNotIn("only the person types this", self.file().read_text())
        runtime = browser_runtime.BrowserRuntime(None, self.store)
        runtime._playwright = await async_playwright().start()
        runtime._browser = await self.launch(runtime._playwright)

        async def text(**options):
            window = uuid.uuid4().hex
            opened = await runtime.execute(
                "browser_open", {"url": f"http://{SITE}/", "session_id": window, **options}, ["browser.host:example.com"])
            await runtime._sessions[window].pages[0].wait_for_timeout(200)
            seen = await runtime.execute("browser_read", {"session_id": window, "mode": "text"}, [])
            await runtime.execute("browser_close_tab", {"session_id": window, "index": 0}, [])
            return json.dumps([opened, seen])

        try:
            with patch.object(browser_runtime, "_host_is_public", AsyncMock(return_value=True)):
                self.assertIn("Please sign in", await text())
                for _ in range(3):  # Works again only when the renewed cookie was kept.
                    seen = await text(sign_in=SITE)
                    self.assertIn("Hello Asha", seen)
                    self.assertIn("local yes database yes", seen)
                    self.assertNotIn(Shop.current, seen)
                self.assertIn("Please sign in", await text(), "a window without the sign-in stays empty")
                self.assertFalse(runtime.in_use)
                with self.assertRaisesRegex(browser_runtime.BrowserOperationError, "no saved sign-in"):
                    await text(sign_in="example.com")
                with self.assertRaisesRegex(browser_runtime.BrowserOperationError, "does not belong"):
                    await text(sign_in="example.org")
                # A page outside the allowed websites cannot be used any more, but its window can be closed.
                await runtime.execute("browser_open", {"url": f"http://{SITE}/", "session_id": "c" * 32},
                                      ["browser.host:example.com"])
                await runtime._sessions["c" * 32].pages[0].goto("about:blank")
                with self.assertRaises(browser_runtime.BrowserOperationError):
                    await runtime.execute("browser_read", {"session_id": "c" * 32, "mode": "text"}, [])
                await runtime.execute("browser_close_tab", {"session_id": "c" * 32, "index": 0}, [])
                self.assertFalse(runtime.in_use)
                # Ending everything at once, as after a lost connection, keeps the newest cookies too.
                await runtime.execute("browser_open", {"url": f"http://{SITE}/", "session_id": "b" * 32, "sign_in": SITE},
                                      ["browser.host:example.com"])
        finally:
            await runtime.close()
        self.assertIn(Shop.current, self.file().read_text())


if __name__ == "__main__":
    unittest.main()
