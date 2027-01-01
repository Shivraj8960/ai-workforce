"""The whole path with real browsers: web pages, approval, and the Local Agent's own browser on a local website."""

import asyncio
import json
import os
import secrets
import sys
import threading
import types
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock

import bcrypt
import pytest
from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main
import providers
from database.repositories import Customers
from local_agent import browser_runtime
from local_agent.executor import CommandExecutor
from test_browser_auth import _launch_chromium, browser_origin  # noqa: F401 - shared fixture
from test_computer_work import Model, answer, steps

SHOP = "http://shop.example.com/"
HOME = """<html><head><title>Asha Books</title></head><body><h1>Welcome to Asha Books</h1><p>%s</p>
<a href="/order">Order</a> <a href="/more">More</a> <a href="/more">More</a></body></html>""" % ("किताबें " * 4000)
ORDER = """<html><head><title>Order</title></head><body><h1>Order form</h1>
<form method="post" action="http://shop.example.com/send"><label>Name <input name="who" value="private draft"></label>
<label>Size <select name="size"><option>Small</option><option>Large</option></select></label>
<button type="submit">Send: now</button></form></body></html>"""


class Shop(BaseHTTPRequestHandler):
    orders = []

    def page(self, text):
        body = ('<!doctype html><meta charset="utf-8">' + text).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.page({"/": HOME, "/order": ORDER}.get(self.path, "<title>None</title>Nothing here"))

    def do_POST(self):
        self.orders.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
        self.page("<title>Thanks</title><h1>Order received</h1>")

    def log_message(self, *_args):
        return


@pytest.fixture
def shop(monkeypatch, tmp_path):
    """A Local Agent whose browser finds shop.example.com on this machine."""
    Shop.orders = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(browser_runtime, "_host_is_public", AsyncMock(return_value=True))

    class Runtime(browser_runtime.BrowserRuntime):
        async def _ensure_browser(self):
            if self._browser:
                return
            from playwright.async_api import async_playwright
            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(headless=True, chromium_sandbox=True, args=[
                "--disable-background-networking", "--no-proxy-server",
                f"--host-resolver-rules=MAP shop.example.com:80 127.0.0.1:{server.server_address[1]}"])

    agent = CommandExecutor(types.SimpleNamespace(execution_enabled=True, workspace_directory=tmp_path / "files"),
                            browser=Runtime(None))
    yield agent
    server.shutdown()
    server.server_close()


def test_the_agents_browser_reads_controls_and_long_pages_in_any_script(shop):
    async def visit():
        async def do(action, permissions=("browser.read",), **values):
            return await shop.execute({"command_id": "c", "action": action, "required_permissions": list(permissions),
                                       "parameters": {"session_id": "a" * 32, **values}})
        try:
            assert (await do("browser_open", ("browser.navigate", "browser.host:example.com"), url=SHOP))["success"]
            home = await do("browser_read", mode="structured")
            plain = [await do("browser_read", mode=mode) for mode in ("text", "dom")]
            assert (await do("browser_click", selector="role:link:Order"))["success"]
            return home, plain, await do("browser_read", mode="structured")
        finally:
            await shop.close()

    home, plain, order = asyncio.run(visit())
    # Hindi text needs three bytes for each letter. It used to go over the limit, and the step counted as failed.
    assert home["success"] and all(item["success"] for item in plain), (home["error"], [i["error"] for i in plain])
    assert "किताबें" in home["result"]["text"] and len(json.dumps(home, ensure_ascii=False).encode()) < 48 * 1024
    assert [item["target"] for item in home["result"]["controls"]] == ["role:link:Order"], "two equal names fit no selector"
    assert order["result"]["controls"] == [
        {"target": "role:textbox:Name"}, {"target": "role:combobox:Size", "options": ["Small", "Large"]},
        {"target": "role:button:Send: now"}]
    assert "private draft" not in json.dumps(order["result"])


def test_customer_sends_an_objective_approves_steps_and_sees_the_result(browser_origin, shop, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
    monkeypatch.setenv("NEX_AI_FALLBACKS", "")
    opening = {"do": "open", "url": SHOP, "expect": "Welcome to Asha Books"}
    monkeypatch.setattr(providers, "generate", Model(
        steps(opening, {"do": "click", "target": "role:link:Order", "expect": "Order form"}, goal="Find the order form"),
        steps({"do": "fill", "target": "role:textbox:Name", "value": "<b>Asha</b>"},
              {"do": "select", "target": "role:combobox:Size", "value": "Large"},
              {"do": "submit", "target": "role:button:Send: now", "expect": "Order received"}, goal="Send the order"),
        answer("The order was received.")))
    password = secrets.token_urlsafe(18)
    with main.database().transaction() as conn:
        digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
        Customers(conn).create("steps-user", "steps@test.invalid", digest)
        conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id='steps-user'")
    registry = main.get_device_registry()
    device = registry.exchange_pairing_code(
        registry.create_pairing_code("steps-user")["pairing_code"], str(uuid.uuid4()), "Asha's <laptop>")["device_record_id"]
    registry.store_capabilities(
        "steps-user", device, {"os": "Linux", "features": {"browser_automation": True}}, protocol_version=2)

    async def send(device_id, envelope, timeout_seconds=35):
        assert device_id == device
        return await shop.execute(envelope)

    monkeypatch.setattr(main._agent_connections, "connected", lambda device_id: device_id == device)
    monkeypatch.setattr(main._agent_connections, "send_command", send)
    shots = Path(os.environ.get("NEX_TEST_ARTIFACT_DIR", str(tmp_path))) / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        browser = _launch_chromium(playwright)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.set_default_timeout(10_000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(browser_origin)
        page.locator("#loginEmail").fill("steps@test.invalid")
        page.locator("#loginPassword").fill(password)
        page.locator("#loginButton").click()
        option = page.locator("#ccComputer")
        option.locator("summary").click()
        expect(option).to_contain_text("Asha's <laptop>: No website is allowed for this computer yet.")
        expect(option.locator("[data-computer-id]")).to_be_hidden()
        for name in ("browser.navigate", "browser.read", "browser.interact", "browser.submit"):
            main.get_automation_store().grant(
                "steps-user", device, name, {"hosts": ["example.com"]} if name == "browser.navigate" else {},
                name != "browser.read")
        page.reload()
        page.locator("#loginEmail").fill("steps@test.invalid")
        page.locator("#loginPassword").fill(password)
        page.locator("#loginButton").click()
        option.locator("summary").click()
        option.locator("[data-computer-id]").select_option(device)
        expect(option.locator("[data-computer-hosts]")).to_have_value("example.com")
        page.locator("#ccObjective").fill("Order a book and write a short report as markdown")
        page.locator("#ccSubmit").click()
        expect(page.locator("#commandMessage")).to_contain_text("Describe what the Computer Agent should do")
        option.locator("[data-computer-hosts]").fill("shop.example.com")
        option.locator("[data-computer-goal]").fill("Order the large book for Asha")
        page.screenshot(path=shots / "steps-objective.png", full_page=True)
        page.locator("#ccSubmit").click()

        detail = page.locator("#wfAutonomousDetail")
        expect(detail).to_contain_text("Works in a browser on your computer, only on: shop.example.com.")
        detail.locator('[data-wf-workflow-action="approve"]').click()
        detail.locator('[data-wf-workflow-action="start"]').click()
        first = detail.locator("[data-steps]").first
        expect(first).to_contain_text("Waits for you")
        expect(first).to_contain_text("The page must then show “Order form”.")
        page.screenshot(path=shots / "steps-waiting.png", full_page=True)
        first.get_by_text("Approve these 2 steps").click()
        expect(page.locator("#wfObjectiveMessage")).to_contain_text("Approved. The steps are starting")
        expect(first).to_contain_text("Send the order", timeout=20_000)
        assert Shop.orders == []

        page.get_by_text("Approvals", exact=True).click()
        request = page.locator("#approvalWorkspace [data-steps]")
        expect(request).to_contain_text("Type “<b>Asha</b>” into the field “Name”")
        expect(request).to_contain_text("Already done for this task (2)")
        assert request.locator("ol b").count() == 0
        page.screenshot(path=shots / "steps-approval-center.png", full_page=True)
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.set_viewport_size({"width": 1280, "height": 900})
        request.get_by_text("Approve these 3 steps").click()
        expect(page.locator("#approvalMessage")).to_contain_text("Approved.")

        page.get_by_text("Workforce", exact=True).click()
        expect(detail).to_contain_text("Plan review · completed", timeout=20_000)
        expect(detail.locator("[data-steps]")).to_have_count(2)
        expect(detail.locator(".computer-steps .done")).to_have_count(5)
        page.screenshot(path=shots / "steps-done.png", full_page=True)
        assert Shop.orders == ["who=%3Cb%3EAsha%3C%2Fb%3E&size=Large"]
        assert not errors
        browser.close()
