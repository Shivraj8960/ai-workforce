"""Client for the Model Context Protocol over Streamable HTTP.

Speaks revision 2026-07-28, which has no sessions, and the older revisions that open
each conversation with an `initialize` handshake. Everything a server sends, including
tool descriptions, is untrusted data.
"""

import base64
import hashlib
import json
import re
import secrets
from dataclasses import dataclass

from . import outbound


MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")
CLIENT = {"name": "NEX AI", "version": "1.0"}
# Errors that only a server of the current generation sends.
_MODERN_ERRORS = {-32020, -32021, -32022}
MAX_TOOLS = 200
MAX_PAGES = 10
MAX_SCHEMA = 20000
MAX_TEXT = 200_000
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}\Z")


class AppError(ValueError):
    """`reached` tells whether the app may have acted on the request."""

    def __init__(self, message, *, reached=False):
        super().__init__(message)
        self.reached = reached


class SignInNeeded(AppError):
    def __init__(self, message="The app asks you to sign in again.", challenge=""):
        super().__init__(message)
        self.challenge = challenge


class Refused(AppError):
    """The app answered and did not do it."""


@dataclass(frozen=True)
class Target:
    url: str
    token: str | None = None
    protocol: str | None = None  # modern, legacy, or None while unknown.


def _header(value):
    """Plain text, or the encoding the protocol defines for everything else."""
    if (re.fullmatch(r"[\x21-\x7e]|[\x21-\x7e][\x20-\x7e\t]*[\x21-\x7e]", value)
            and not (value.startswith("=?base64?") and value.endswith("?="))):
        return value
    return "=?base64?" + base64.b64encode(value.encode()).decode() + "?="


def header_fields(schema):
    """Paths of arguments that must be repeated as headers, or None when the schema breaks the rules."""
    found = {}

    def count(value):
        if isinstance(value, dict):
            return ("x-mcp-header" in value) + sum(map(count, value.values()))
        return sum(map(count, value)) if isinstance(value, list) else 0

    def walk(node, path):
        properties = node.get("properties")
        for name, field in properties.items() if isinstance(properties, dict) else ():
            if not isinstance(field, dict):
                continue
            if "x-mcp-header" in field:
                header = field["x-mcp-header"]
                if (not isinstance(header, str) or not _TOKEN.match(header)
                        or field.get("type") not in ("string", "integer", "boolean")
                        or header.lower() in found):
                    raise ValueError
                found[header.lower()] = (header, (*path, name))
            walk(field, (*path, name))

    try:
        walk(schema, ())
        return list(found.values()) if len(found) == count(schema) else None
    except (ValueError, RecursionError):
        return None


def _argument_headers(schema, arguments):
    headers = {}
    for header, path in header_fields(schema) or ():
        value = arguments
        for name in path:
            value = value.get(name) if isinstance(value, dict) else None
        if isinstance(value, bool):
            value = str(value).lower()
        elif isinstance(value, int):
            value = str(value)
        if isinstance(value, str):
            headers["Mcp-Param-" + header] = _header(value)
    return headers


class Conversation:
    def __init__(self, target, timeout=30):
        self.target, self.timeout = target, timeout
        self.session, self.version = None, None

    def post(self, method, params, *, headers=None, notify=False, limit=outbound.MAX_BYTES):
        number = None if notify else secrets.randbelow(2**31) + 1
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if number:
            body["id"] = number
        sent = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.target.token:
            sent["Authorization"] = "Bearer " + self.target.token
        if self.session:
            sent["Mcp-Session-Id"] = self.session
        if self.version:
            sent["MCP-Protocol-Version"] = self.version
        try:
            reply = outbound.request(
                "POST", self.target.url, headers={**sent, **(headers or {})}, answer_to=number,
                body=json.dumps(body, ensure_ascii=False, allow_nan=False).encode(), timeout=self.timeout, limit=limit)
        except outbound.OutboundError as exc:
            raise AppError(str(exc), reached=exc.reached) from None
        challenge = reply.headers.get("www-authenticate", "")[:4000]
        if reply.status == 401:
            raise SignInNeeded(challenge=challenge)
        if reply.status == 403:
            if "insufficient_scope" in challenge:
                raise SignInNeeded("This sign-in does not allow that. Sign in again to give more access.", challenge)
            raise Refused("The app refused access.")
        if 300 <= reply.status < 400:
            raise Refused("The app moved to another address. Connect it again with the new address.")
        if reply.status == 429:
            raise Refused("The app is receiving too many requests. Try again later.")
        if notify:
            return None, reply
        message = reply.message or reply.json()
        if message and message.get("id") not in (number, None):
            message = None
        return message, reply

    @staticmethod
    def result(message, reply):
        error = (message or {}).get("error")
        if isinstance(error, dict):
            raise Refused("The app reported an error: " + one_line(error.get("message"), 300))
        result = (message or {}).get("result")
        if reply.status >= 500:
            raise AppError("The app had an internal error.", reached=True)
        if reply.status >= 400:
            raise Refused(f"The app refused the request (HTTP {reply.status}).")
        if not isinstance(result, dict):
            raise AppError("The app sent an answer that could not be understood.", reached=True)
        if result.get("resultType", "complete") != "complete":
            raise Refused("The app asks for more input in a way that is not supported yet.")
        return result

    def modern(self, method, params, headers=None, **options):
        self.version = MODERN
        message, reply = self.post(method, {**params, "_meta": {
            "io.modelcontextprotocol/protocolVersion": MODERN,
            "io.modelcontextprotocol/clientInfo": CLIENT,
            "io.modelcontextprotocol/clientCapabilities": {},
        }}, headers={"Mcp-Method": method, **(headers or {})}, **options)
        return message, reply

    def open_legacy(self):
        self.version = self.session = None
        message, reply = self.post("initialize", {
            "protocolVersion": LEGACY[0], "capabilities": {}, "clientInfo": CLIENT})
        version = self.result(message, reply).get("protocolVersion")
        if version not in LEGACY:
            raise Refused("The app uses a version of the connection standard that is not supported.")
        session = reply.headers.get("mcp-session-id")
        if session is not None and not re.fullmatch(r"[\x21-\x7e]{1,1024}", session):
            raise Refused("The app sent an invalid session.")
        self.version, self.session = version, session
        self.post("notifications/initialized", {}, notify=True)

    def close(self):
        if self.session:
            try:
                outbound.request("DELETE", self.target.url, timeout=5, headers={
                    "Mcp-Session-Id": self.session, "MCP-Protocol-Version": self.version,
                    **({"Authorization": "Bearer " + self.target.token} if self.target.token else {})})
            except outbound.OutboundError:
                pass  # The server drops an idle session by itself.


def one_line(value, limit):
    return " ".join("".join(c if c.isprintable() else " " for c in value).split())[:limit] if isinstance(value, str) else ""


def _tool(item):
    """A usable tool definition, or None. One broken tool must not hide the others."""
    if not isinstance(item, dict):
        return None
    name, schema = item.get("name"), item.get("inputSchema")
    if (not isinstance(name, str) or not 1 <= len(name) <= 128 or not name.isprintable() or name != name.strip()
            or not isinstance(schema, dict) or schema.get("type") != "object" or header_fields(schema) is None):
        return None
    try:
        if len(json.dumps(schema, ensure_ascii=False, allow_nan=False).encode()) > MAX_SCHEMA:
            return None
    except (ValueError, RecursionError):
        return None
    hints = item.get("annotations") if isinstance(item.get("annotations"), dict) else {}
    return {"name": name, "title": one_line(item.get("title") or hints.get("title"), 200),
            "description": one_line(item.get("description"), 2000), "schema": schema,
            # A hint only. It pre-selects a choice for the customer and never grants anything.
            "reads_only": hints.get("readOnlyHint") is True}


def digest(tool):
    return hashlib.sha256(json.dumps(tool, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def list_tools(target):
    """Return the protocol generation and the tools of an app."""
    talk = Conversation(target)
    protocol = target.protocol or "modern"
    try:
        if protocol == "modern":
            message, reply = talk.modern("tools/list", {})
            error = (message or {}).get("error")
            code = error.get("code") if isinstance(error, dict) else None
            supported = error.get("data") if code == -32022 else None
            supported = supported.get("supported") if isinstance(supported, dict) else None
            if (code is not None or reply.status in (400, 404, 405, 406, 415, 422)) and (
                    code not in _MODERN_ERRORS
                    or isinstance(supported, list) and any(version in LEGACY for version in supported)):
                protocol = "legacy"
        if protocol == "legacy":
            talk.open_legacy()
            message, reply = talk.post("tools/list", {})
        tools, cursors = {}, set()
        for _ in range(MAX_PAGES):
            result = talk.result(message, reply)
            for item in result.get("tools") if isinstance(result.get("tools"), list) else []:
                tool = _tool(item)
                if tool and len(tools) < MAX_TOOLS:
                    tools.setdefault(tool["name"], tool)
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or cursor in cursors or len(cursor) > 4000:
                break
            cursors.add(cursor)
            message, reply = (talk.modern if protocol == "modern" else talk.post)("tools/list", {"cursor": cursor})
        return protocol, list(tools.values())
    finally:
        talk.close()


def call_tool(target, tool, arguments, *, timeout=45):
    """Run one tool once and return (worked, text). It is never sent a second time."""
    talk = Conversation(target, timeout)
    params = {"name": tool["name"], "arguments": arguments}
    try:
        if target.protocol == "legacy":
            try:
                talk.open_legacy()
            except AppError as exc:
                exc.reached = False  # Only the greeting was sent, not the request itself.
                raise
            message, reply = talk.post("tools/call", params)
        else:
            message, reply = talk.modern("tools/call", params, {
                "Mcp-Name": _header(tool["name"]), **_argument_headers(tool["schema"], arguments)})
        result = talk.result(message, reply)
    finally:
        talk.close()
    return result.get("isError") is not True, _text(result)


def _text(result):
    parts = []
    for item in result.get("content") if isinstance(result.get("content"), list) else []:
        if not isinstance(item, dict):
            continue
        resource = item.get("resource") if isinstance(item.get("resource"), dict) else {}
        if isinstance(item.get("text"), str) and item.get("type") == "text":
            parts.append(item["text"])
        elif isinstance(resource.get("text"), str):
            parts.append(resource["text"])
        elif item.get("type") == "resource_link":
            parts.append(f"[link: {one_line(item.get('name'), 200)} {one_line(item.get('uri'), 500)}]")
        else:
            parts.append(f"[{one_line(item.get('type'), 30) or 'content'} left out]")
    text = "\n".join(parts).strip()
    if not text and result.get("structuredContent") is not None:
        text = json.dumps(result["structuredContent"], ensure_ascii=False)
    return text.replace("\0", "")[:MAX_TEXT] or "The app returned no text."
