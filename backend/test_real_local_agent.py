"""The Local Agent as its own program, connected to the real server. Only the website is local."""

import json
import os
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import main
from database.repositories import Customers
from test_browser_auth import browser_origin  # noqa: F401 - shared fixture
from test_computer_work_browser import SHOP, Shop
from workforce.computer_work import computers

ROOT = Path(__file__).resolve().parent.parent
# Runs the shipped program. Its browser finds shop.example.com on this machine, and nothing else changes.
PROGRAM = """
import sys
from playwright.async_api import BrowserType
from local_agent import browser_runtime
from local_agent.main import main

async def public(host):
    return True

launch = BrowserType.launch
async def local_shop(self, *, args, **options):
    return await launch(self, args=[*args, "--no-proxy-server",
        "--host-resolver-rules=MAP shop.example.com:80 127.0.0.1:" + sys.argv[1]], **options)

browser_runtime._host_is_public = public
BrowserType.launch = local_shop
main(["run", "--enable-execution"])
"""


def until(check, what, seconds=30):
    deadline = time.monotonic() + seconds
    while not (found := check()):
        assert time.monotonic() < deadline, what
        time.sleep(0.1)
    return found


@pytest.fixture
def agent(browser_origin, tmp_path):  # noqa: F811
    with main.database().transaction() as conn:
        Customers(conn).create("agent-user", "agent@test.invalid", "unused")
        conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id='agent-user'")
    registry = main.get_device_registry()
    environment = {
        **{name: value for name, value in os.environ.items() if not name.startswith("NEX_")},
        "XDG_STATE_HOME": str(tmp_path / "state"), "PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1",
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }
    # Pairing itself accepts only the usual ports, so the exchange happens here.
    paired = subprocess.run([sys.executable, "-c", "from local_agent.identity import get_device_id; print(get_device_id())"],
                            env=environment, capture_output=True, text=True, check=True, timeout=30)
    device = registry.exchange_pairing_code(
        registry.create_pairing_code("agent-user")["pairing_code"], paired.stdout.strip(), "Real agent")
    subprocess.run([sys.executable, "-c", "import json,sys; from local_agent.credentials import save_credentials; "
                    "save_credentials(**json.load(sys.stdin))"], env=environment, check=True, timeout=30, text=True,
                   input=json.dumps({
                       "device_id": device["device_id"], "device_record_id": device["device_record_id"],
                       "customer_id": device["customer_id"], "device_token": device["device_token"],
                       "api_base_url": browser_origin}))
    Shop.orders = []
    shop = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
    threading.Thread(target=shop.serve_forever, daemon=True).start()
    log = tmp_path / "agent.log"
    with log.open("wb") as output:
        process = subprocess.Popen([sys.executable, "-c", PROGRAM, str(shop.server_address[1])],
                                   env=environment, stdout=output, stderr=output)
        try:
            record = device["device_record_id"]
            until(lambda: process.poll() is not None or main._agent_connections.connected(record), "no connection")
            assert process.poll() is None, log.read_text()
            yield record, log
        finally:
            process.terminate()
            process.wait(timeout=20)
            shop.shutdown()
            shop.server_close()


def test_the_real_program_offers_and_does_what_an_approved_list_needs(agent):
    device, log = agent
    for name in ("browser.navigate", "browser.read", "browser.interact", "file.write", "file.read"):
        main.get_automation_store().grant(
            "agent-user", device, name, {"hosts": ["example.com"]} if name == "browser.navigate" else {},
            name not in ("browser.read", "file.read"))

    def problem():
        with main.database().read() as conn:
            [computer] = computers(conn, "agent-user", main._agent_connections.connected)
        return computer["problem"]

    until(lambda: problem() is None, "browser control was not offered")

    def do(action, **parameters):
        result = main._workflow_worker.link.perform(
            "agent-user", device, action, parameters, workflow_id=None, task_id=None)
        assert result["state"] == "completed", (action, result["last_error"], log.read_text())
        return result["result"]

    window = "a" * 32
    assert "Welcome to Asha Books" in do("browser_open", url=SHOP, session_id=window)["text"]
    assert "Order form" in do("browser_click", session_id=window, selector="role:link:Order")["text"]
    do("file_write", path="note.txt", content="किताब")
    assert do("file_read", path="note.txt")["content"] == "किताब"
    refused = main._workflow_worker.link.perform(
        "agent-user", device, "browser_open", {"url": "http://other.test/", "session_id": "b" * 32},
        workflow_id=None, task_id=None)
    assert refused["state"] == "refused"
