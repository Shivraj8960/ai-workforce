"""Typed workspace tools. No model output is ever interpreted as a command."""

import ast
import hashlib
import json
import math
import operator
import os
import re
import statistics
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import Field, FiniteFloat, ValidationError

from accounts import Input
from database.repositories import NotFound
from source_validator import _request_once, _resolve_public_address
from workspace import Upload
from . import attachments


class Numbers(Input):
    values: list[FiniteFloat] = Field(min_length=1, max_length=2000)


class Program(Input):
    code: str = Field(min_length=1, max_length=1024)


class Document(Input):
    name: str = Field(pattern=r"^[\w -]{1,120}\.(md|txt)$")
    text: str = Field(min_length=1, max_length=32000)


class File(Input):
    file_id: str = Field(min_length=1, max_length=128)


class Device(Input):
    device_record_id: str = Field(min_length=1, max_length=128)


class Page(Input):
    url: str = Field(max_length=1024)


class Integration(Input):
    endpoint: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")


@dataclass(frozen=True)
class Tool:
    inputs: type[Input]
    specialists: tuple[str, ...]
    approval: bool


REGISTRY = {
    "analyze": Tool(Numbers, ("analyst", "reviewer"), False),
    "file_read": Tool(File, (
        "researcher", "analyst", "writer", "reviewer", "designer", "executor",
        "developer", "qa", "project_manager", "marketer", "sales"), False),
    "code": Tool(Program, ("executor", "developer"), True),
    "document": Tool(Document, (
        "writer", "designer", "executor", "developer", "qa", "project_manager", "marketer", "sales"), True),
    "web_research": Tool(Page, ("researcher",), True),
    "api_get": Tool(Integration, ("executor",), True),
    "browser": Tool(Page, ("researcher", "executor"), True),
    "local_agent": Tool(Device, ("executor",), True),
}


def permissions(specialty):
    return [name for name, spec in REGISTRY.items() if specialty in spec.specialists]


def arithmetic(code, *, validate_only=False):
    """A small numeric language: assignments and one final expression.

    No Python bytecode, calls, attributes, containers, imports, loops or I/O.
    """
    operations = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
                  ast.Div: operator.truediv, ast.Mod: operator.mod, ast.FloorDiv: operator.floordiv}
    tree = ast.parse(code)
    if not tree.body or len(list(ast.walk(tree))) > 128 or not isinstance(tree.body[-1], ast.Expr):
        raise ValueError
    variables = {}

    def number(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            value = node.value
        elif isinstance(node, ast.Name) and node.id in variables:
            value = variables[node.id]
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            operand = number(node.operand)
            value = 0 if validate_only else -operand
        elif isinstance(node, ast.BinOp) and type(node.op) in operations:
            left, right = number(node.left), number(node.right)
            value = 0 if validate_only else operations[type(node.op)](left, right)
        else:
            raise ValueError
        if abs(value) > 10**15 or not math.isfinite(value):
            raise ValueError
        return value

    for line in tree.body[:-1]:
        if not isinstance(line, ast.Assign) or len(line.targets) != 1 or not isinstance(line.targets[0], ast.Name):
            raise ValueError
        variables[line.targets[0].id] = number(line.value)
    return str(number(tree.body[-1].value))


def describe(values):
    return json.dumps({"count": len(values), "min": min(values), "max": max(values),
                       "mean": statistics.mean(values), "median": statistics.median(values)})


def target_url(name, args):
    if name == "api_get":
        configured = json.loads(os.getenv("NEX_API_INTEGRATIONS", "{}"))
        url = configured[args["endpoint"]]
    else:
        url = args["url"]
    if not isinstance(url, str) or len(url) > 1024 or not url.isascii() or not url.isprintable():
        raise ValueError
    target = urlsplit(url)
    if (target.scheme != "https" or not target.hostname or target.netloc != target.hostname
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", target.hostname)
            or target.fragment or target.query or "\\" in url or " " in url):
        raise ValueError
    if name != "api_get" and target.hostname not in {
        host.strip().lower() for host in os.getenv("NEX_RESEARCH_HOSTS", "").split(",")
    }:
        raise ValueError
    return target


def prepare(conn, owner, specialty, name, arguments, *, replay=False):
    """Validate both at assignment and immediately before consuming approval."""
    spec = REGISTRY.get(name)
    if not spec or specialty not in spec.specialists:
        raise HTTPException(403, "This agent cannot use that tool")
    supplied = dict(arguments)
    expected = supplied.pop("target_digest", None) if replay else None
    try:
        args = spec.inputs.model_validate(supplied).model_dump()
        if name == "code":
            arithmetic(args["code"], validate_only=True)
        elif name == "analyze":
            if max(map(abs, args["values"])) > 10**15:
                raise ValueError
        elif name == "document":
            Upload.safe_name(args["name"])
        elif name in {"web_research", "browser", "api_get"}:
            target = target_url(name, args)
            digest = hashlib.sha256(target.geturl().encode()).hexdigest()
            if replay and expected != digest:
                raise HTTPException(409, "Tool destination changed; create a new request")
            args["target_digest"] = digest
            if name == "browser" and os.getenv("NEX_BROWSER_ENABLED") != "true":
                raise HTTPException(503, "Browser integration is disabled")
        elif name == "file_read":
            if not conn.execute("SELECT 1 FROM customer_files WHERE owner_id=? AND id=?",
                                (owner, args["file_id"])).fetchone():
                raise NotFound("File not found")
        elif name == "local_agent":
            if not conn.execute("SELECT 1 FROM devices WHERE owner_id=? AND id=? AND status='active'",
                                (owner, args["device_record_id"])).fetchone():
                raise NotFound("Device not found")
        return args
    except (ValidationError, ValueError, TypeError, KeyError, SyntaxError, ArithmeticError, RecursionError):
        raise HTTPException(422, "Invalid tool arguments or unapproved destination") from None


class PageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = False

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.skip = True

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.skip = False

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def browser_snapshot(html):
    """Inspect the approved response offline. No navigation, scripts or subresources."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(chromium_sandbox=True, timeout=5000)
        try:
            page = browser.new_page(java_script_enabled=False, offline=True, service_workers="block")
            page.route("**/*", lambda route: route.abort())
            page.set_content(html, timeout=5000)
            return page.locator("body").inner_text(timeout=3000)[:32000]
        finally:
            browser.close()


def execute(db, owner, claim, arguments, authorize, connected):
    """Tool dispatch requires a live, owner-bound claim, never just a tool name."""
    task = claim.task
    name = task.tool
    with db.read() as conn:
        row = conn.execute("""
            SELECT t.tool,t.arguments,t.approval_status,t.approval_consumed_at,a.specialty
            FROM tasks t JOIN agents a ON a.owner_id=t.owner_id AND a.name=t.assigned_to
            JOIN customers c ON c.id=t.owner_id
            WHERE t.owner_id=? AND t.id=? AND t.run_id=? AND t.status='running' AND c.is_active=1
        """, (owner, task.id, claim.run_id)).fetchone()
        if (not row or name != row["tool"] or name not in permissions(row["specialty"])
                or arguments != json.loads(row["arguments"])
                or (REGISTRY[name].approval and
                    (row["approval_status"] != "approved" or row["approval_consumed_at"] is None))):
            raise PermissionError
        if name == "file_read":
            file = conn.execute("SELECT name,content FROM customer_files WHERE owner_id=? AND id=?",
                                (owner, arguments["file_id"])).fetchone()
            if not file:
                raise PermissionError
        if name == "local_agent":
            device = conn.execute("""
                SELECT device_name,status,last_seen FROM devices WHERE owner_id=? AND id=? AND status='active'
            """, (owner, arguments["device_record_id"])).fetchone()
            if not device:
                raise PermissionError
            return json.dumps(dict(device, connected=connected(arguments["device_record_id"])))
    if name == "file_read":
        text = attachments.text_of(file["name"], file["content"])
        return text[:32000] + ("\n[The file continues.]" if len(text) > 32000 else "")
    if name == "code":
        return arithmetic(arguments["code"])
    if name == "analyze":
        return describe(arguments["values"])
    if name == "document":
        # The actual file insert is committed atomically with task completion.
        return "Generated " + arguments["name"]
    target = target_url(name, arguments)
    if hashlib.sha256(target.geturl().encode()).hexdigest() != arguments["target_digest"]:
        raise PermissionError
    address = _resolve_public_address(target.hostname, 443)
    if not address:
        raise PermissionError
    authorize()
    body = _request_once(target, address, 443, read_body=True)
    if name == "api_get":
        result = json.dumps(json.loads(body), allow_nan=False)
        if len(result) > 32000:
            raise ValueError
        return result
    if name == "browser":
        return browser_snapshot(body)
    parser = PageText()
    parser.feed(body)
    return f"Source: {target.geturl()}\nAccessible; claims unverified.\n" + " ".join(parser.parts)[:32000]
