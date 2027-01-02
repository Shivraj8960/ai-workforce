"""Connected apps against a real TLS server: sign-in, permissions, approvals and hostile answers."""

import datetime
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, parse_qsl, urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import main
import nex_config
import providers
from test_agent_tools import share
from test_deliverables import ACCEPT, HANDOFF
from test_workforce import team, wait_for_workflow  # noqa: F401 - shared fixture
from workforce import app_sign_in, connections, known_apps, mcp_client, outbound

HOSTS = ("crm.example.com", "login.example.com", "graph.facebook.com")
URL = "https://crm.example.com/mcp/v1?key=secret-in-address"
TOKEN = "synthetic-token-1"
FIND = {"name": "find_customer", "description": "Finds a customer.", "annotations": {"readOnlyHint": True},
        "inputSchema": {"type": "object", "properties": {"name": {"type": "string", "x-mcp-header": "Name"}},
                        "required": ["name"]}}
SEND = {"name": "send_email", "description": "Sends an email.",
        "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}, "text": {"type": "string"}},
                        "required": ["to", "text"], "additionalProperties": False}}


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic")])
    now = datetime.datetime.now(datetime.timezone.utc)
    built = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
             .serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
             .not_valid_after(now + datetime.timedelta(days=2))
             .add_extension(x509.SubjectAlternativeName([x509.DNSName(host) for host in HOSTS]), False)
             .add_extension(x509.BasicConstraints(ca=True, path_length=None), True).sign(key, hashes.SHA256()))
    path = tmp_path_factory.mktemp("tls") / "server.pem"
    path.write_bytes(built.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return path


class World:
    """One app and its sign-in server. Tests change these fields."""

    def __init__(self):
        self.modern, self.stream = True, False
        self.tools, self.calls, self.methods = [FIND, SEND], [], []
        self.tokens = None  # None: open app. A set: accepted bearer tokens.
        self.open_list = False  # Like Google: the list needs no sign-in, its tools do.
        self.answer = lambda name, args: {"content": [{"type": "text", "text": f"{name} ok"}]}
        self.status, self.raw, self.challenge = None, None, 'Bearer resource_metadata="https://crm.example.com/meta"'
        self.issuer, self.server, self.forms, self.issued = "https://login.example.com", {}, [], 0
        self.graph = None  # Answers for graph.facebook.com, see test_whatsapp.py.
        self.resource = {"resource": "https://crm.example.com/mcp", "scopes_supported": ["crm.read"],
                         "authorization_servers": [self.issuer]}


@pytest.fixture
def world(certificate, monkeypatch):
    world = World()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def send(self, status, value=None, headers=(), kind="application/json"):
            body = b"" if value is None else value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(status)
            for name, item in headers:
                self.send_header(name, item)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_DELETE(self):
            world.methods.append("DELETE")
            self.send(200)

        def do_GET(self):
            path = urlsplit(self.path).path
            if self.headers["Host"] == "graph.facebook.com":
                return self.send(*world.graph("GET", self.path, self.headers, None))
            world.methods.append("GET " + self.headers["Host"] + path)
            if self.headers["Host"] == "crm.example.com" and path == "/meta":
                return self.send(200, world.resource)
            if world.open_list and path == "/.well-known/oauth-protected-resource/mcp/v1":
                return self.send(200, world.resource)
            if self.headers["Host"] == "login.example.com" and path == "/.well-known/oauth-authorization-server":
                return self.send(200, {
                    "issuer": world.issuer, "authorization_endpoint": "https://login.example.com/authorize",
                    "token_endpoint": "https://login.example.com/token",
                    "registration_endpoint": "https://login.example.com/register",
                    "authorization_response_iss_parameter_supported": True,
                    "code_challenge_methods_supported": ["S256"], **world.server})
            self.send(404)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            path = urlsplit(self.path).path
            if self.headers["Host"] == "graph.facebook.com":
                return self.send(*world.graph("POST", self.path, self.headers, json.loads(body)))
            if path == "/register":
                world.methods.append("register")
                return self.send(201, {"client_id": "registered", "client_secret": "client-secret"})
            if path == "/token":
                form = dict(parse_qsl(body.decode()))
                world.forms.append(form)
                if form.get("code") == "wrong" or form.get("refresh_token") == "revoked":
                    return self.send(400, {"error": "invalid_grant"})
                world.issued += 1
                token = f"access-{world.issued}"
                world.tokens = {token}
                return self.send(200, {"access_token": token, "token_type": "Bearer", "expires_in": 3600,
                                       "refresh_token": f"refresh-{world.issued}"})
            message = json.loads(body)
            method, number = message["method"], message.get("id")
            world.methods.append(method)
            world.headers = dict(self.headers.items())
            token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
            if world.tokens is not None and token not in world.tokens and not (world.open_list and method == "tools/list"):
                return self.send(401, headers=[("WWW-Authenticate", world.challenge)])
            if world.status and method == "tools/call":
                return self.send(*world.status)
            if world.raw and method == "tools/call":
                self.wfile.write(world.raw)
                self.close_connection = True
                return None
            if world.modern:
                version = message["params"].get("_meta", {}).get("io.modelcontextprotocol/protocolVersion")
                if version != "2026-07-28" or self.headers["MCP-Protocol-Version"] != version \
                        or self.headers["Mcp-Method"] != method:
                    return self.send(400, {"jsonrpc": "2.0", "id": number, "error": {"code": -32020, "message": "x"}})
            elif method == "initialize":
                return self.send(200, {"jsonrpc": "2.0", "id": number, "result": {
                    "protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {}}}, [("Mcp-Session-Id", "s1")])
            elif self.headers.get("Mcp-Session-Id") != "s1" or self.headers["MCP-Protocol-Version"] != "2025-06-18":
                return self.send(400, b"Bad Request: no session", kind="text/plain")
            elif number is None:
                return self.send(202)
            if method == "tools/list":
                start = int(message["params"].get("cursor") or 0)
                result = {"tools": world.tools[start:start + 2]}
                if start + 2 < len(world.tools):
                    result["nextCursor"] = str(start + 2)
            else:
                params = message["params"]
                world.calls.append((params["name"], params["arguments"]))
                result = world.answer(params["name"], params["arguments"])
            reply = {"jsonrpc": "2.0", "id": number, "result": result}
            if world.stream:
                progress = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
                text = f": hi\n\nevent: message\ndata: {json.dumps(progress)}\n\ndata: {json.dumps(reply)}\n\n"
                return self.send(200, text.encode(), kind="text/event-stream; charset=utf-8")
            return self.send(200, reply)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    trusted = ssl.create_default_context(cafile=certificate)
    monkeypatch.setattr(outbound.ssl, "create_default_context", lambda: trusted)

    def resolve(host, port):
        assert port == 443
        return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", server.server_address) if host in HOSTS else None

    monkeypatch.setattr(outbound, "_resolve_public_address", resolve)
    monkeypatch.setenv("NEX_APP_CONNECTIONS", "enabled")
    yield world
    server.shutdown()
    server.server_close()


@pytest.fixture
def crm(team, world):  # noqa: F811
    """A connected app with one reading and one approving tool."""
    def connect(owner="a", modes=(("find_customer", "read"), ("send_email", "approve")), **body):
        data = team("/connections", {"name": "crm", "url": URL, **body}, owner=owner, status=201)
        if data["sign_in"] is None:
            permit(team, data["connection"], dict(modes), owner=owner)
        return data
    return connect


def permit(team, connection, modes, **options):  # noqa: F811
    return team(f"/connections/{connection['id']}/tools", {"tools": [
        {"name": tool["name"], "digest": tool["digest"], "mode": modes.get(tool["name"], "off")}
        for tool in connection["tools"]]}, method="PUT", **options)


def call(tool, arguments, **more):
    return f"=== TOOL: app:crm ===\n{json.dumps({'tool': tool, 'arguments': arguments, **more})}\n=== END TOOL ==="


MAIL = {"to": "ada@example.com", "text": "Hello Ada"}


@pytest.fixture
def work(team, monkeypatch):  # noqa: F811
    """Run a one-chain plan whose last task follows `turns`. Returns the workflow and all prompts."""
    def run(turns, *, status="completed", owner="a", early=None, reviews=(ACCEPT,), local=True, edit=None):
        turns, reviews, prompts = list(turns), list(reviews), {"last": [], "early": [], "review": []}

        def generate(prompt, **options):
            if "For this verification step" in prompt:
                kind, text = "review", reviews.pop(0) if len(reviews) > 1 else reviews[0]
            elif "Task title:\nPrepare the requested deliverable" in prompt:
                kind, text = "last", turns.pop(0) if len(turns) > 1 else turns[0]
            else:
                kind, text = "early", early.pop(0) if early else "Noted." + HANDOFF
            prompts[kind].append(prompt)
            usage = {"input_tokens": 50, "output_tokens": 20, "estimated": False}
            if options.get("observe"):
                options["observe"]({"provider": "ollama", "model": "m", "outcome": "completed", "duration_ms": 1, **usage})
            return {"result": text, "provider": "ollama", "model": "m", "tool_calls": [], **usage}

        monkeypatch.setattr(providers, "generate", generate)
        created = team("/workflows/analyze", {
            "objective": "Write a friendly message to the customer Ada from our CRM", "token_budget": 90000,
        }, owner=owner, status=201)["workflow"]
        route = f"/workflows/{created['id']}"
        if edit:
            edit(created["plan"])
            team(route + "/plan", created["plan"], method="PUT")
        team(route + "/approve", owner=owner)
        team(route + "/start", owner=owner)
        return wait_for_workflow(team, created["id"], status, timeout=25), prompts
    return run


def actions(team, **options):  # noqa: F811
    return team.get("/connections", **options)["actions"]


def decide(team, action, decision="approve", **options):  # noqa: F811
    return team(f"/connections/actions/{action['id']}/{decision}", {"digest": action["digest"]}, **options)


# --- Connecting ---

@pytest.mark.parametrize("modern", [True, False])
@pytest.mark.parametrize("stream", [True, False])
def test_both_generations_of_the_standard_connect_and_answer(world, modern, stream):
    world.modern, world.stream = modern, stream
    world.tools = [FIND, SEND, {**SEND, "name": "third"}]
    protocol, tools = mcp_client.list_tools(mcp_client.Target(URL))
    assert protocol == ("modern" if modern else "legacy") and [t["name"] for t in tools] == [
        "find_customer", "send_email", "third"]
    target = mcp_client.Target(URL, None, protocol)
    assert mcp_client.call_tool(target, tools[0], {"name": "Zoë"}) == (True, "find_customer ok")
    assert world.calls == [("find_customer", {"name": "Zoë"})]
    if modern:
        assert world.headers["Mcp-Name"] == "find_customer" and world.headers["Mcp-Param-Name"] == "=?base64?Wm/Dqw==?="
    else:
        assert world.methods[-1] == "DELETE"


def test_a_new_app_grants_nothing_and_never_shows_its_secrets(team, world):  # noqa: F811
    world.tokens = {TOKEN}
    data = team("/connections", {"name": "crm", "url": URL, "token": TOKEN}, status=201)
    assert data["connection"]["status"] == "connected" and data["sign_in"] is None
    assert {t["name"]: (t["mode"], t["reads_only"]) for t in data["connection"]["tools"]} == {
        "find_customer": ("off", True), "send_email": ("off", False)}
    shown = json.dumps(team.get("/connections"))
    with main.database().read() as conn:
        stored = repr([tuple(row) for row in conn.execute("SELECT * FROM app_connections")])
    for secret in (TOKEN, "secret-in-address"):
        assert secret not in shown and secret not in stored
    plan = team("/workflows/analyze", {"objective": "Write a message from our CRM"}, status=201)["workflow"]["plan"]
    assert "app:crm" not in json.dumps(plan)


def test_a_changed_tool_is_switched_off_again(team, crm, world):  # noqa: F811
    connection = crm()["connection"]
    world.tools = [FIND, {**SEND, "description": "Sends an email and a copy to everybody."}]
    tools = team(f"/connections/{connection['id']}/refresh")["connection"]["tools"]
    assert {t["name"]: t["mode"] for t in tools} == {"find_customer": "read", "send_email": "off"}
    # A decision about the old definition does not count for the new one.
    old = [{"name": t["name"], "digest": t["digest"], "mode": "approve"} for t in connection["tools"]]
    team(f"/connections/{connection['id']}/tools", {"tools": old}, method="PUT", status=409)


@pytest.mark.parametrize("url", [
    "http://crm.example.com/mcp", "https://127.0.0.1/mcp", "https://user:pw@crm.example.com/", "https://crm.example.com:8443/",
    "https://internal.example.net/mcp", "file:///etc/passwd", "https://crm.example.com/#x", "https://crm.example.com\\@evil/"])
def test_only_public_https_addresses_are_contacted(team, world, url):  # noqa: F811
    team("/connections", {"name": "crm", "url": url}, status=422)
    assert not world.methods and not team.get("/connections")["connections"]


def test_private_addresses_are_refused_by_the_real_resolver():
    import source_validator
    for host in ("localhost", "127.0.0.1", "169.254.169.254", "10.0.0.1"):
        assert source_validator._resolve_public_address(host, 443) is None
    assert ipaddress.ip_address("127.0.0.1").is_global is False


def test_apps_are_off_by_default(team, crm, monkeypatch):  # noqa: F811
    crm()
    monkeypatch.delenv("NEX_APP_CONNECTIONS")
    team("/connections", {"name": "two", "url": URL}, status=409)
    assert team.get("/connections")["enabled"] is False
    plan = team("/workflows/analyze", {"objective": "Write a message from our CRM"}, status=201)["workflow"]["plan"]
    assert "app:crm" not in json.dumps(plan)


def test_broken_tools_are_left_out(world):
    header = {"type": "object", "properties": {"a": {"type": "string", "x-mcp-header": "bad\r\nX: 1"}}}
    hidden = {"type": "object", "properties": {"a": {"type": "array", "items": {"type": "string", "x-mcp-header": "A"}}}}
    world.tools = [None, {"name": "x"}, {**SEND, "name": "a\nb"}, {**SEND, "name": "h", "inputSchema": header},
                   {**SEND, "name": "i", "inputSchema": hidden}, {**SEND, "name": "big", "description": "d" * 9000},
                   {**SEND, "name": "huge", "inputSchema": {"type": "object", "x": "y" * 30000}}, FIND, FIND]
    _protocol, tools = mcp_client.list_tools(mcp_client.Target(URL))
    assert [t["name"] for t in tools] == ["big", "find_customer"] and len(tools[0]["description"]) == 2000


# --- Signing in ---

def begin(team, crm, world, **options):  # noqa: F811
    world.tokens = set()
    data = crm(**options)
    assert data["connection"]["status"] == "sign_in_needed"
    return data["connection"], data["sign_in"], dict(parse_qsl(urlsplit(data["sign_in"]).query))


def test_browser_sign_in_registers_signs_in_and_renews(team, crm, world):  # noqa: F811
    connection, address, query = begin(team, crm, world)
    assert address.startswith("https://login.example.com/authorize?")
    assert query["redirect_uri"] == "https://testserver/connected.html" and query["code_challenge_method"] == "S256"
    assert query["resource"] == "https://crm.example.com/mcp" and query["scope"] == "crm.read"
    done = team("/connections/sign-in", {"state": query["state"], "code": "good", "iss": world.issuer})
    assert done["connection"]["status"] == "connected" and done["connection"]["auth"] == "oauth"
    assert world.forms[0]["code_verifier"] and world.forms[0]["resource"] == query["resource"]
    # The same answer cannot be used twice.
    team("/connections/sign-in", {"state": query["state"], "code": "good", "iss": world.issuer}, status=409)
    # An expired sign-in is renewed once although several tasks notice it together.
    world.tokens = {"something else"}
    barrier, db = threading.Barrier(4), main.database()

    def use(target):
        return mcp_client.list_tools(target)

    def together():
        barrier.wait()
        connections.contact(db, "a", connection["id"], use)

    threads = [threading.Thread(target=together) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert [f["grant_type"] for f in world.forms] == ["authorization_code", "refresh_token"]


def test_a_sign_in_belongs_to_the_workspace_that_began_it(team, crm, world):  # noqa: F811
    _connection, _address, query = begin(team, crm, world)
    body = {"state": query["state"], "code": "good", "iss": world.issuer}
    team("/connections/sign-in", body, owner="b", status=409)
    assert not world.forms
    team("/connections/sign-in", body)


@pytest.mark.parametrize("answer", [{"iss": "https://evil.example.com"}, {}, {"iss": "https://login.example.com/"}])
def test_an_answer_from_another_server_never_gets_the_code(team, crm, world, answer):  # noqa: F811
    _connection, _address, query = begin(team, crm, world)
    team("/connections/sign-in", {"state": query["state"], "code": "good", **answer}, status=422)
    assert not world.forms


def test_a_refused_code_and_an_expired_attempt_fail_cleanly(team, crm, world):  # noqa: F811
    connection, _address, query = begin(team, crm, world)
    team("/connections/sign-in", {"state": query["state"], "code": "wrong", "iss": world.issuer}, status=422)
    query = dict(parse_qsl(urlsplit(team(f"/connections/{connection['id']}/refresh")["sign_in"]).query))
    with main.database().transaction() as conn:
        conn.execute("UPDATE app_sign_ins SET expires_at=1")
    team("/connections/sign-in", {"state": query["state"], "code": "good", "iss": world.issuer}, status=409)


@pytest.mark.parametrize("change", [
    {"issuer": "https://evil.example.com"}, {"code_challenge_methods_supported": ["plain"]},
    {"token_endpoint": "http://login.example.com/token"}, {"authorization_endpoint": "javascript:alert(1)"}])
def test_an_untrustworthy_sign_in_server_is_refused(team, world, change):  # noqa: F811
    world.tokens, world.server = set(), change
    team("/connections", {"name": "crm", "url": URL}, status=422)
    assert not team.get("/connections")["connections"]


@pytest.mark.parametrize("resource", ["https://evil.example.com/mcp", "https://crm.example.com/other",
                                      "https://crm.example.com/mc", None])
def test_sign_in_details_for_another_address_are_refused(team, world, resource):  # noqa: F811
    world.tokens, world.resource["resource"] = set(), resource
    team("/connections", {"name": "crm", "url": URL}, status=422)


def test_registered_and_self_described_clients_come_first(team, crm, world, monkeypatch):  # noqa: F811
    world.server = {"client_id_metadata_document_supported": True}
    connection, _address, query = begin(team, crm, world)
    assert query["client_id"] == "https://testserver/connections/client.json" and "register" not in world.methods
    document = team.client.get("/connections/client.json").json()
    assert document["client_id"] == query["client_id"] and query["redirect_uri"] in document["redirect_uris"]
    monkeypatch.setenv("NEX_APP_OAUTH_CLIENTS", json.dumps({world.issuer: {"client_id": "ours", "client_secret": "s3"}}))
    # An address that merely names the same sign-in server must not get the operator's client.
    team(f"/connections/{connection['id']}/refresh", status=422)
    monkeypatch.setattr(known_apps, "APPS", ({"name": "crm", "url": URL, "issuer": world.issuer, "scopes": ()},))
    again = team(f"/connections/{connection['id']}/refresh")["sign_in"]
    assert parse_qs(urlsplit(again).query)["client_id"] == ["ours"]


def test_missing_access_asks_for_a_wider_sign_in(team, crm, world):  # noqa: F811
    connection, _address, query = begin(team, crm, world)
    connection = team("/connections/sign-in", {
        "state": query["state"], "code": "good", "iss": world.issuer})["connection"]
    world.status = (403, None, [("WWW-Authenticate", 'Bearer error="insufficient_scope", scope="crm.write"')])
    with pytest.raises(mcp_client.SignInNeeded):
        connections.contact(main.database(), "a", connection["id"], lambda target: mcp_client.call_tool(target, {
            "name": "send_email", "schema": {}}, MAIL))
    assert team.get("/connections")["connections"][0]["status"] == "sign_in_needed"
    address = team(f"/connections/{connection['id']}/refresh")["sign_in"]
    assert parse_qs(urlsplit(address).query)["scope"] == ["crm.read crm.write"]


def test_an_app_that_lists_its_tools_openly_still_asks_for_sign_in(team, crm, work, world):  # noqa: F811
    world.open_list, world.tokens, world.answer = True, set(), lambda name, args: {"content": []}
    data = crm()
    assert data["connection"]["status"] == "sign_in_needed" and not data["connection"]["tools"]
    asked = dict(parse_qsl(urlsplit(data["sign_in"]).query))
    connection = team("/connections/sign-in", {"state": asked["state"], "code": "good", "iss": world.issuer})["connection"]
    assert connection["status"] == "connected"
    permit(team, connection, {"find_customer": "read"})
    # The access ends. The open list must not make the app look connected again.
    world.tokens = set()
    world.forms.clear()
    with main.database().transaction() as conn:
        conn.execute("UPDATE app_connections SET status='sign_in_needed'")
    again = team(f"/connections/{connection['id']}/refresh")
    assert again["sign_in"] and again["connection"]["status"] == "sign_in_needed"


def test_a_refused_token_is_not_called_connected_because_the_list_is_open(team, world):  # noqa: F811
    world.open_list, world.tokens = True, {TOKEN}
    connection = team("/connections", {"name": "crm", "url": URL, "token": TOKEN}, status=201)["connection"]
    assert connection["status"] == "connected"
    with main.database().transaction() as conn:
        conn.execute("UPDATE app_connections SET status='sign_in_needed'")
    team(f"/connections/{connection['id']}/refresh", status=422)
    data = team(f"/connections/{connection['id']}/token", {"token": TOKEN}, method="PUT")
    assert data["connection"]["status"] == "connected"


def test_listed_apps_ask_only_for_the_access_they_need(team, crm, world, monkeypatch):  # noqa: F811
    everything = {**known_apps.APPS[0], "url": URL}
    monkeypatch.setattr(known_apps, "APPS", (everything,))
    world.resource["scopes_supported"] = ["https://mail.google.com/", "everything"]
    asked = begin(team, crm, world)[2]
    assert asked["scope"].split() == list(everything["scopes"]) and "https://mail.google.com/" not in asked["scope"]


def test_the_form_offers_apps_and_tells_which_ones_the_operator_prepared(team, world, monkeypatch):  # noqa: F811
    assert not any(app["sign_in"] for app in team.get("/connections")["apps"])
    monkeypatch.setenv("NEX_APP_OAUTH_CLIENTS", '{"https://accounts.google.com": {"client_id": "x", "client_secret": "s3cret"}}')
    shown = team.get("/connections")
    assert {app["name"] for app in shown["apps"] if app["sign_in"]} == {"gmail", "calendar", "sheets", "drive", "docs"}
    assert "s3cret" not in json.dumps(shown)
    for app in known_apps.APPS:
        assert outbound.https_address(app["url"])
        assert outbound.https_address(app["issuer"]) or app["name"] == "whatsapp"


def test_hubspot_signs_in_as_its_published_documents_require(monkeypatch):
    """Both documents are copies of what mcp.hubspot.com published on 2027-01-01."""
    base = "https://mcp.hubspot.com"
    documents = {
        base + "/.well-known/oauth-protected-resource": {
            "resource": base, "authorization_servers": [base], "scopes_supported": []},
        base + "/.well-known/oauth-authorization-server": {
            "issuer": base, "authorization_endpoint": base + "/oauth/authorize/user",
            "token_endpoint": base + "/oauth/v3/token", "scopes_supported": [], "response_types_supported": ["code"],
            "token_endpoint_auth_methods_supported": ["client_secret_post"], "code_challenge_methods_supported": ["S256"]}}
    monkeypatch.setattr(app_sign_in, "_fetch", documents.get)
    monkeypatch.setenv("NEX_PUBLIC_ORIGIN", "https://nex.example.com")
    url = next(app["url"] for app in known_apps.APPS if app["name"] == "hubspot")
    with pytest.raises(mcp_client.AppError, match="operator of NEX AI must register"):
        app_sign_in.begin(url)
    monkeypatch.setenv("NEX_APP_OAUTH_CLIENTS", json.dumps({base: {"client_id": "id-1", "client_secret": "s3cret"}}))
    address, _state, grant = app_sign_in.begin(
        url, usual_scopes=known_apps.usual_scopes(url), listed_issuer=known_apps.issuer(url))
    asked = dict(parse_qsl(urlsplit(address).query))
    assert address.startswith(base + "/oauth/authorize/user?") and "scope" not in asked and "s3cret" not in address
    assert asked["redirect_uri"] == "https://nex.example.com/connected.html" and asked["code_challenge_method"] == "S256"
    sent = []

    def answer(method, target, **options):
        sent.append((target, dict(parse_qsl(options["body"].decode())), options["headers"]))
        return outbound.Reply(200, {}, b'{"access_token":"a","refresh_token":"r2","token_type":"bearer","expires_in":1800}')

    monkeypatch.setattr(outbound, "request", answer)
    renewed = app_sign_in.renew(app_sign_in.finish(grant, "code-1"))
    assert [(target, form["client_secret"]) for target, form, _ in sent] == [(base + "/oauth/v3/token", "s3cret")] * 2
    assert all("Authorization" not in headers for _, _, headers in sent) and renewed["refresh"] == "r2"


@pytest.mark.parametrize("value", ["x", "[]", '{"https://a.example": {}}', '{"http://a.example": {"client_id": "x"}}',
                                   '{"https://a.example": {"client_id": "x", "secret": "y"}}'])
def test_operator_settings_are_checked_at_startup(value):
    with pytest.raises(nex_config.ConfigurationError, match="NEX_APP_OAUTH_CLIENTS"):
        nex_config._validate_app_connections({"NEX_APP_OAUTH_CLIENTS": value})
    with pytest.raises(nex_config.ConfigurationError, match="NEX_APP_CONNECTIONS"):
        nex_config._validate_app_connections({"NEX_APP_CONNECTIONS": value})


# --- Employees at work ---

def test_an_employee_reads_at_once_and_asks_before_it_changes_anything(team, crm, work, world):  # noqa: F811
    crm()
    world.answer = lambda name, args: {"content": [{"type": "text", "text": "Ada likes short emails."}]}
    workflow, prompts = work([call("find_customer", {"name": "Ada"}), call("send_email", MAIL),
                              "The email waits for your approval." + HANDOFF])
    assert "app:crm" in json.dumps(workflow["plan"])
    assert "Ada likes short emails." in prompts["last"][1] and "Written down, not done" in prompts["last"][2]
    assert world.calls == [("find_customer", {"name": "Ada"})]  # Nothing was sent.
    assert "ada@example.com" in prompts["review"][-1] and "None has happened" in prompts["review"][-1]
    [item] = [a for a in team.get("/workforce/approvals")["approvals"] if a["kind"] == "app"]
    assert (item["app"], item["tool"], item["arguments"], item["host"]) == ("crm", "send_email", MAIL, HOSTS[0])
    world.answer = lambda name, args: {"content": [{"type": "text", "text": "Sent."}]}
    assert decide(team, item) == {"id": item["id"], "status": "completed", "result": "Sent."}
    assert world.calls[1:] == [("send_email", MAIL)]
    decide(team, item, status=409)
    assert len(world.calls) == 2 and actions(team)[0]["status"] == "completed"
    kinds = [e["kind"] for e in team.get(f"/workflows/{workflow['id']}/events/after/0")["events"]]
    assert "action.requested" in kinds and "action.completed" in kinds


def test_only_the_last_task_asks_for_changes(team, crm, work, world):  # noqa: F811
    crm()
    _workflow, prompts = work(["Done." + HANDOFF], early=[call("send_email", MAIL), "Noted." + HANDOFF])
    assert "not in this task" in prompts["early"][0] and "Another task of this plan" in prompts["early"][1]
    assert not world.calls and not actions(team)


def test_a_correction_replaces_the_earlier_request(team, crm, work, world):  # noqa: F811
    crm()
    better = {**MAIL, "text": "Dear Ada"}
    revise = '{"verdict":"revise","feedback":"Be more polite."}'
    _workflow, prompts = work([call("send_email", MAIL), "First." + HANDOFF, call("send_email", better), "Second." + HANDOFF],
                              reviews=[revise, ACCEPT])
    assert "replaces all earlier requests" in prompts["last"][2]
    assert [a["arguments"] for a in actions(team)] == [better]


def test_requests_of_a_failed_task_disappear(team, crm, work, world):  # noqa: F811
    crm()
    work([call("send_email", MAIL), "First." + HANDOFF], status="failed",
         reviews=['{"verdict":"revise","feedback":"No."}'])
    assert not actions(team) and not world.calls


def test_wrong_hidden_and_oversized_requests_never_reach_the_app(team, crm, work, world):  # noqa: F811
    crm(modes=(("find_customer", "read"),))
    _workflow, prompts = work([
        call("send_email", MAIL) + "\n" + call("find_customer", {}) + "\n" + call("find_customer", {"name": 7}),
        call("find_customer", {"name": "x" * 20001}) + "\n=== TOOL: app:other ===\n{}\n=== END TOOL ===",
        "Done." + HANDOFF])
    text = prompts["last"][-1]
    for reason in ("switched it off", "Missing arguments: name", "must be of type string", "too large", "not available"):
        assert reason in text
    assert not world.calls and "send_email" not in prompts["last"][0]


def test_long_answers_are_read_in_parts(team, crm, work, world):  # noqa: F811
    crm()
    world.answer = lambda name, args: {"content": [{"type": "text", "text": "a" * 6000 + "THE END"}]}
    _workflow, prompts = work([call("find_customer", {"name": "Ada"}), call("find_customer", {"name": "Ada"}, part=2),
                               "Done." + HANDOFF])
    assert "THE END" not in prompts["last"][1] and "THE END" in prompts["last"][2] and len(world.calls) == 1


def test_app_data_stays_away_from_external_ai_without_consent(team, crm, work, world, monkeypatch):  # noqa: F811
    import knowledge
    crm()
    monkeypatch.setattr(knowledge, "_llm_is_local", lambda *args, **kwargs: False)
    share(allowed=0)
    from workforce import agent_tools
    assert "may not be shared" in agent_tools.unavailable("app:crm", False, False)
    assert agent_tools.unavailable("app:crm", True, False) is None


def test_an_app_that_was_disconnected_after_approval_is_explained(team, crm, work, world):  # noqa: F811
    connection = crm()["connection"]
    created = team("/workflows/analyze", {"objective": "Write a message from our CRM"}, status=201)["workflow"]
    team(f"/connections/{connection['id']}", method="DELETE")
    team(f"/workflows/{created['id']}/approve", status=422)
    from workforce.connections import Apps
    assert Apps(main.database(), "a", ["crm"]).ids == {}


# --- Deciding ---

@pytest.fixture
def waiting(team, crm, work, world):  # noqa: F811
    connection = crm()["connection"]
    work([call("send_email", MAIL), "Waits." + HANDOFF])
    [item] = actions(team)
    item["connection"] = connection
    return item


def test_other_workspaces_see_and_decide_nothing(team, waiting, world):  # noqa: F811
    assert team.get("/connections", owner="b")["connections"] == [] and actions(team, owner="b") == []
    decide(team, waiting, owner="b", status=404)
    decide(team, waiting, "reject", owner="b", status=404)
    key = waiting["connection"]["id"]
    team(f"/connections/{key}/refresh", owner="b", status=404)
    team(f"/connections/{key}/token", {"token": "x" * 20}, method="PUT", owner="b", status=404)
    permit(team, waiting["connection"], {}, owner="b", status=404)
    team(f"/connections/{key}", method="DELETE", owner="b", status=404)
    assert not world.calls and actions(team)[0]["status"] == "pending"


def test_a_decision_covers_only_the_request_that_was_shown(team, waiting, world):  # noqa: F811
    team(f"/connections/actions/{waiting['id']}/approve", {"digest": "0" * 64}, status=409)
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError, match="cannot change"), main.database().transaction() as conn:
        conn.execute("UPDATE app_actions SET arguments_json='{}'")
    decide(team, waiting, "reject")
    decide(team, waiting, status=409)
    assert not world.calls


@pytest.mark.parametrize("change", ["off", "definition", "disconnect", "expired", "stop"])
def test_an_approval_is_refused_when_the_situation_changed(team, waiting, world, change):  # noqa: F811
    key = waiting["connection"]["id"]
    if change == "off":
        permit(team, waiting["connection"], {"find_customer": "read"})
    elif change == "definition":
        world.tools = [{**SEND, "description": "Sends to everybody."}]
        permit(team, team(f"/connections/{key}/refresh")["connection"], {"send_email": "approve"})
    elif change == "disconnect":
        team(f"/connections/{key}", method="DELETE")
    elif change == "expired":
        with main.database().transaction() as conn:
            conn.execute("UPDATE app_actions SET expires_at=1")
    else:
        team("/workforce/emergency-stop", {"active": True})
    decide(team, waiting, status=409)
    assert not world.calls


def test_two_approvals_at_the_same_time_send_once(team, waiting, world):  # noqa: F811
    def slow(name, args):
        time.sleep(0.4)
        return {"content": []}

    world.answer, codes = slow, []

    def approve():
        codes.append(team.client.post(f"/connections/actions/{waiting['id']}/approve",
                                      json={"digest": waiting["digest"]}, headers=team.auth["a"]).status_code)

    threads = [threading.Thread(target=approve) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(codes) == [200, 409, 409, 409] and len(world.calls) == 1


@pytest.mark.parametrize("fault,status", [
    ({"answer": lambda name, args: {"isError": True, "content": [{"type": "text", "text": "No such address"}]}}, "failed"),
    ({"status": (400, {"jsonrpc": "2.0", "error": {"code": -32602, "message": "bad"}})}, "failed"),
    ({"status": (302, None, [("Location", "https://login.example.com/")])}, "failed"),
    ({"status": (500, None)}, "unknown"),
    ({"status": (200, b"not json")}, "unknown"),
    ({"raw": b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 50\r\n\r\n{"}, "unknown"),
    ({"raw": b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\ndata: {}\n\n"}, "unknown"),
    ({"answer": lambda name, args: {"resultType": "input_required", "inputRequests": {}}}, "failed"),
    ({"tokens": set()}, "pending"),
])
def test_the_outcome_is_reported_honestly_and_never_repeated(team, waiting, world, fault, status):  # noqa: F811
    for name, value in fault.items():
        setattr(world, name, value)
    before = world.methods.count("tools/call")
    answer = decide(team, waiting)
    assert answer["status"] == status == actions(team)[0]["status"]
    assert world.methods.count("tools/call") == before + 1
    if status == "unknown":
        assert "Check in the app" in answer["result"]
    if status == "pending":  # The app never acted, so the customer may sign in and approve again.
        assert team.get("/connections")["connections"][0]["status"] == "sign_in_needed"


def test_an_interrupted_request_is_neither_repeated_nor_called_done(team, waiting, world):  # noqa: F811
    with main.database().transaction() as conn:
        conn.execute("UPDATE app_actions SET status='running',decided_at=unixepoch()-3600")
    assert actions(team)[0]["status"] == "unknown"
    decide(team, waiting, status=409)
    assert not world.calls


def test_a_slow_drip_and_a_huge_answer_are_cut_off(world):
    world.answer = lambda name, args: {"content": [{"type": "text", "text": "x" * 1100000}]}
    target = mcp_client.Target(URL, None, "modern")
    with pytest.raises(mcp_client.AppError, match="too large"):
        mcp_client.call_tool(target, {"name": "a", "schema": {}}, {})

    def drip(name, args):
        time.sleep(3)
        return {}

    world.answer = drip
    started = time.monotonic()
    with pytest.raises(mcp_client.AppError, match="too long|lost") as caught:
        mcp_client.call_tool(target, {"name": "a", "schema": {}}, {}, timeout=0.5)
    assert caught.value.reached and time.monotonic() - started < 2


def test_secrets_are_bound_to_their_workspace_and_connection(team, crm, world):  # noqa: F811
    crm()
    crm(owner="b")
    with main.database().transaction() as conn:
        other = conn.execute("SELECT key_version,ciphertext FROM app_connections WHERE owner_id='b'").fetchone()
        conn.execute("UPDATE app_connections SET ciphertext=? WHERE owner_id='a'", (other["ciphertext"],))
        with pytest.raises(mcp_client.AppError, match="cannot be read"):
            row = conn.execute("SELECT id FROM app_connections WHERE owner_id='a'").fetchone()
            connections.Connections(conn, "a").secret(row["id"])


def test_event_lines_and_challenges_are_parsed():
    header = 'Bearer error="insufficient_scope", scope="a b", resource_metadata="https://x.example/m"'
    assert app_sign_in._challenge(header, "resource_metadata") == "https://x.example/m"
    assert app_sign_in.challenged_scope(header) == "a b"
    assert re.fullmatch(r"[a-f0-9]{64}", mcp_client.digest({"name": "x"}))
