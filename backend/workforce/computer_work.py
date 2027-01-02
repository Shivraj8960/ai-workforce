"""Workflow tasks that the Computer Agent does in a browser on the customer's own computer.

The approved plan names the computer and the websites. It does not allow any step yet. The
employee writes a list of exact steps, the task waits, and the customer approves or refuses
that list as a whole. Approved steps run one by one. After each one the page is checked, and
the run stops at the first surprise. The employee then sees what really happened and either
answers or writes another list, which needs its own approval. A step whose outcome is unknown
ends the task, and nothing is ever repeated on its own.
"""

import asyncio
import concurrent.futures
import hashlib
import json
import threading
import time
import uuid
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import Field, StringConstraints, ValidationError, model_serializer, model_validator

import work_updates
from accounts import Input
from agent_executor import strip_handoff
from computer_agent.automation import _SENSITIVE_TEXT, CAPABILITIES, _valid_host, validate_parameters
from database.repositories import Conflict, audit
from .artifacts import unfence
from .computer_rules import MAX_RECORDED_STEPS, Rules, offers


MAX_STEPS = 12
MAX_ROUNDS = 8  # Lists of steps in one task, refused and failed ones included.
MAX_FORMAT_FAULTS = 3
STEP_SECONDS = 45  # The computer itself gets 35 seconds.
RUN_SECONDS = 25 * 60
APPROVAL_SECONDS = 600
LOOKS, LOOK_PAUSE = 5, 1.5  # A page may need a moment before the expected text appears.
PAGE_CHARS = 8000
READ_CHARS = 3000
HELD = object()
_ACTIONS = {"open": "browser_open", "click": "browser_click", "fill": "browser_fill", "select": "browser_select",
            "submit": "browser_submit", "scroll": "browser_scroll", "read": "browser_read"}
_SESSION = "0" * 32  # Stands in for the browser window until a step runs.
Host = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=3, max_length=253)]
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class Step(Input):
    do: Literal["open", "click", "fill", "select", "submit", "scroll", "read"]
    url: str | None = Field(default=None, max_length=2048)
    target: str | None = Field(default=None, max_length=510)
    value: str | None = Field(default=None, max_length=2000)
    amount: int | None = Field(default=None, ge=-2000, le=2000)
    expect: Short | None = None
    sign_in: Host | None = None  # Set by the system from the approved plan, never by the employee.

    @model_validator(mode="after")
    def fields_of_this_step(self):
        needed = {"open": {"url", "expect"}, "click": {"target", "expect"}, "submit": {"target", "expect"},
                  "fill": {"target", "value"}, "select": {"target", "value"}, "scroll": {"amount"}, "read": set()}[self.do]
        given = {name for name in ("url", "target", "value", "amount", "expect") if getattr(self, name) is not None}
        if given - {"expect"} != needed - {"expect"} or needed - given:
            raise ValueError(f"A {self.do} step has exactly: " + ", ".join(sorted(needed)) + "; expect is always allowed")
        if self.sign_in and self.do != "open":
            raise ValueError("Only an open step can use a sign-in")
        action, parameters = self.command(_SESSION)
        validate_parameters(action, parameters)
        if self.do == "fill" and _SENSITIVE_TEXT.search(self.target):
            raise ValueError("Passwords and codes are never filled in")
        return self

    def command(self, session):
        fields = {"open": {"url": self.url, **({"sign_in": self.sign_in} if self.sign_in else {})}, "click": {"selector": self.target}, "submit": {"selector": self.target},
                  "fill": {"selector": self.target, "value": self.value},
                  "select": {"selector": self.target, "value": self.value},
                  "scroll": {"delta_y": self.amount}, "read": {"mode": "structured"}}[self.do]
        return _ACTIONS[self.do], {**fields, "session_id": session}


class Grant(Input):
    """What an approved plan lets a task use."""

    device_record_id: str = Field(min_length=1, max_length=128)
    hosts: list[Host] = Field(min_length=1, max_length=10)
    # Websites where the customer signed in on that computer, and lets this task use it.
    sign_ins: list[Host] = Field(default_factory=list, max_length=10)
    # A recording that the customer runs again. It is the first list, and waits like any other.
    steps: list[Step] = Field(default_factory=list, max_length=MAX_RECORDED_STEPS)

    @model_validator(mode="after")
    def websites(self):
        for name in ("hosts", "sign_ins"):
            value = [host.rstrip(".") for host in getattr(self, name)]
            if len(set(value)) != len(value) or not all("." in host and _valid_host(host) for host in value):
                raise ValueError("Name each website once, such as example.com")
            setattr(self, name, value)
        if not all(any(inside(host, [site]) or inside(site, [host]) for host in self.hosts) for site in self.sign_ins):
            raise ValueError("A sign-in must belong to one of the websites of this job")
        if self.steps:
            if self.steps[0].do != "open" or any(step.sign_in for step in self.steps) or not all(
                    inside(_host(step.url), self.hosts) for step in self.steps if step.do == "open"):
                raise ValueError("Recorded steps begin by opening a page, and stay on the websites of this job")
            if len(json.dumps([step.model_dump(exclude_none=True) for step in self.steps], ensure_ascii=False)) > 50000:
                raise ValueError("The recorded steps are too long")
        return self

    @model_serializer(mode="wrap")
    def without_unused(self, handler):
        """Plans approved before these fields existed must keep their digest."""
        value = handler(self)
        if value.get("steps"):
            value["steps"] = [{name: item for name, item in step.items() if item is not None} for step in value["steps"]]
        return {name: item for name, item in value.items() if name not in ("sign_ins", "steps") or item}


class Request(Grant):
    """What the customer fills in when an objective needs the computer."""

    goal: str = Field(min_length=3, max_length=4000)
    when: Literal["first", "last"] = "first"


class Reply(Input):
    """Exactly one of: steps with a goal, a final answer, a reason to give up."""

    goal: Short | None = None
    steps: list[Step] = Field(default_factory=list, max_length=MAX_STEPS)
    answer: str | None = Field(default=None, min_length=1, max_length=30000)
    stop: Short | None = None

    @model_validator(mode="after")
    def one_kind(self):
        if [bool(self.steps), self.answer is not None, self.stop is not None].count(True) != 1:
            raise ValueError("Return either goal and steps, or answer, or stop")
        if bool(self.steps) != (self.goal is not None):
            raise ValueError("Steps need a goal")
        return self


def inside(host, hosts):
    return any(host == item or host.endswith("." + item) for item in hosts)


def _host(url):
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except (ValueError, TypeError, AttributeError):
        return ""


def describe(step):
    """One plain line. The customer decides by it, so it leaves nothing out."""
    target = step.get("target") or ""
    kind, _, name = target.partition(":")
    if kind == "role":
        role, _, name = name.partition(":")
        role = {"textbox": "field", "searchbox": "search field", "combobox": "list", "listbox": "list"}.get(role, role)
        target = f"the {role} “{name}”"
    elif kind in ("testid", "css"):
        # The page may show any other words on it, so this must not read like a visible name.
        target = f"the element with the hidden {'test ID' if kind == 'testid' else 'CSS selector'} “{name}”"
    else:
        target = {"label": "the field labelled", "placeholder": "the field with the hint"}.get(
            kind, "the text") + f" “{name}”"
    return {
        "open": lambda: f"Open {step['url']}" + (
            f", signed in with your saved sign-in for {step['sign_in']}" if step.get("sign_in") else ""),
        "click": lambda: f"Click {target}",
        "submit": lambda: f"Send the form with {target}",
        "fill": lambda: f"Type “{step['value']}” into {target}",
        "select": lambda: f"Choose “{step['value']}” in {target}",
        "scroll": lambda: f"Scroll {'down' if step['amount'] >= 0 else 'up'} by {abs(step['amount'])} pixels",
        "read": lambda: "Read the page",
    }[step["do"]]()


def _digest(*parts):
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()


# --- The computer and what it may do. ---

def allowed_kinds(conn, owner, grant):
    """Kinds of steps that this computer permits now. Raises when the task could not even look at a page."""
    device = conn.execute("""
        SELECT c.capabilities_json,c.protocol_version FROM devices d LEFT JOIN device_capabilities c
          ON c.owner_id=d.owner_id AND c.device_record_id=d.id
        WHERE d.owner_id=? AND d.id=? AND d.status='active'
    """, (owner, grant["device_record_id"])).fetchone()
    if not device:
        raise HTTPException(422, "The chosen computer is not paired any more.")
    try:
        features = json.loads(device["capabilities_json"] or "{}").get("features", {})
    except ValueError:
        features = {}
    if (device["protocol_version"] or 0) < 2 or features.get("browser_automation") is not True:
        raise HTTPException(422, "This computer does not offer browser control. Check the Local Agent on it.")
    permissions = {row["capability"]: json.loads(row["scope_json"]) for row in conn.execute("""
        SELECT capability,scope_json FROM automation_permissions WHERE owner_id=? AND device_record_id=? AND enabled=1
          AND (expires_at IS NULL OR expires_at>unixepoch())
    """, (owner, grant["device_record_id"]))}
    if not {"browser.navigate", "browser.read"} <= set(permissions):
        raise HTTPException(422, "Allow “browser.navigate” and “browser.read” for this computer under Computer Agent first.")
    missing = [host for host in grant["hosts"] if not inside(host, permissions["browser.navigate"].get("hosts", []))]
    if missing:
        raise HTTPException(422, "This computer may not open " + ", ".join(missing)
                            + ". Add the website to its browser permission first.")
    saved = {item["site"] for item in saved_sign_ins(device["capabilities_json"])}
    missing = [site for site in grant.get("sign_ins", []) if site not in saved]
    if missing:
        raise HTTPException(422, "This computer has no saved sign-in for " + ", ".join(missing)
                            + ". Sign in on it again, as the Devices page explains.")
    return [kind for kind, action in _ACTIONS.items() if CAPABILITIES[action][0] in permissions]


def grant_of(conn, owner, task_id):
    """What the approved plan lets this task use, or None."""
    row = conn.execute("""
        SELECT t.idempotency_key,w.plan_json FROM tasks t JOIN workflows w ON w.owner_id=t.owner_id AND w.id=t.workflow_id
        WHERE t.owner_id=? AND t.id=?
    """, (owner, task_id)).fetchone()
    return row and next((item.get("computer") for item in json.loads(row["plan_json"])["tasks"]
                         if item["key"] == row["idempotency_key"]), None)


def saved_sign_ins(capabilities_json):
    """Names and expiry dates that the computer reported. What is saved never leaves the computer."""
    try:
        value = json.loads(capabilities_json or "{}")
    except ValueError:
        return []
    if (value.get("features") or {}).get("browser_sign_ins") is not True or not isinstance(value.get("sign_ins"), list):
        return []
    return [{"site": item["site"], "expires_at": item["expires_at"]} for item in value["sign_ins"][:20]
            if isinstance(item, dict) and _valid_host(item.get("site")) and type(item.get("expires_at")) is int
            and item["expires_at"] > time.time()]


def computers(conn, owner, connected):
    """Paired computers for the objective form, with the websites they may open."""
    found = []
    for row in conn.execute("""
        SELECT d.id,d.device_name,p.scope_json,c.capabilities_json FROM devices d
        LEFT JOIN device_capabilities c ON c.owner_id=d.owner_id AND c.device_record_id=d.id
        LEFT JOIN automation_permissions p
          ON p.owner_id=d.owner_id AND p.device_record_id=d.id AND p.capability='browser.navigate' AND p.enabled=1
            AND (p.expires_at IS NULL OR p.expires_at>unixepoch())
        WHERE d.owner_id=? AND d.status='active' ORDER BY d.device_name,d.id
    """, (owner,)):
        hosts = json.loads(row["scope_json"] or "{}").get("hosts", [])
        problem = "No website is allowed for this computer yet."
        if hosts:
            try:
                allowed_kinds(conn, owner, {"device_record_id": row["id"], "hosts": hosts})
                problem = None
            except HTTPException as exc:
                problem = exc.detail
        found.append({"id": row["id"], "name": row["device_name"], "connected": connected(row["id"]),
                      "hosts": hosts, "problem": problem, "sign_ins": saved_sign_ins(row["capabilities_json"])})
    return found


class Link:
    """Lets a worker thread use the one event loop that talks to the computers."""

    def __init__(self, loop, dispatcher):
        self.loop, self.dispatcher = loop, dispatcher

    def connected(self, device_id):
        return self.dispatcher.connections.connected(device_id)

    def perform(self, owner, device_id, action, parameters, *, workflow_id, task_id, stopped=lambda: False):
        work = self.dispatcher.perform(
            owner, device_id, action, parameters, workflow_id=workflow_id, task_id=task_id)
        try:
            future = asyncio.run_coroutine_threadsafe(work, self.loop)
        except RuntimeError:  # The server is shutting down.
            work.close()
            return {"state": "refused", "result": None, "last_error": "The server is stopping"}
        cancelled = False
        while True:
            try:
                return future.result(timeout=0.25)
            except concurrent.futures.TimeoutError:
                if self.loop.is_closed():
                    return {"state": "uncertain", "result": None, "last_error": "The server stopped"}
                if stopped() and not cancelled:
                    cancelled = True
                    asyncio.run_coroutine_threadsafe(self.dispatcher.cancel_task(owner, task_id), self.loop)


# --- Proposed steps. ---

class Proposals:
    def __init__(self, conn, owner):
        self.conn, self.owner = conn, owner

    def of_task(self, task_id):
        return [self._view(row) for row in self.conn.execute(
            "SELECT * FROM computer_proposals WHERE owner_id=? AND task_id=? ORDER BY round", (self.owner, task_id))]

    @staticmethod
    def _view(row):
        value = dict(row)
        for key in ("steps", "results", "page"):
            value[key] = json.loads(value.pop(key + "_json") or "null")
        return value

    def add(self, workflow_id, task_id, device_id, goal, steps):
        number = self.conn.execute("SELECT coalesce(max(round),0)+1 FROM computer_proposals WHERE task_id=?",
                                   (task_id,)).fetchone()[0]
        proposal_id = "CMP-" + uuid.uuid4().hex
        text = json.dumps(steps, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.conn.execute("""
            INSERT INTO computer_proposals(id,owner_id,workflow_id,task_id,device_record_id,round,goal,steps_json,digest)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (proposal_id, self.owner, workflow_id, task_id, device_id, number, goal, text,
              _digest(proposal_id, self.owner, workflow_id, task_id, device_id, goal, text)))
        return proposal_id

    def decide(self, task_id, digest, approve):
        """Called inside the decision about the task, so both change together or not at all."""
        row = self.conn.execute("""
            SELECT id,digest FROM computer_proposals WHERE owner_id=? AND task_id=? AND status='waiting'
        """, (self.owner, task_id)).fetchone()
        if approve and (not row or row["digest"] != digest):
            raise Conflict("Look at the exact steps in the approval center before you approve them")
        if row:
            self.conn.execute("UPDATE computer_proposals SET status=?,decided_at=unixepoch() WHERE id=?",
                              ("approved" if approve else "rejected", row["id"]))

    def move(self, proposal_id, status, reason=None):
        self.conn.execute("""
            UPDATE computer_proposals SET status=?,reason=?,
                finished_at=CASE WHEN ? IN ('completed','stopped','uncertain') THEN unixepoch() END
            WHERE owner_id=? AND id=?
        """, (status, reason and reason[:500], status, self.owner, proposal_id))

    def record(self, proposal_id, results, page):
        self.conn.execute("""
            UPDATE computer_proposals SET results_json=?,page_json=? WHERE owner_id=? AND id=?
        """, (json.dumps(results, ensure_ascii=False), json.dumps(page, ensure_ascii=False) if page else None,
              self.owner, proposal_id))

    def withdraw(self, workflow_id):
        """A plan under review again must not leave an older list of steps open for approval."""
        self.conn.execute("""
            UPDATE computer_proposals SET status='withdrawn',finished_at=unixepoch()
            WHERE owner_id=? AND workflow_id=? AND status IN ('waiting','approved')
        """, (self.owner, workflow_id))

    def released(self, task_id, run_id):
        """An approval covers one run of one list. After it, only looking and writing is allowed again."""
        self.conn.execute("""
            UPDATE tasks SET approval_status='not_required',approval_consumed_at=NULL
            WHERE owner_id=? AND id=? AND tool IS NULL
              AND (status='running' AND approval_status='approved' AND run_id=?
                   OR status='pending' AND approval_status='awaiting_approval')
              AND NOT EXISTS (SELECT 1 FROM computer_proposals p WHERE p.task_id=tasks.id AND p.status='waiting')
        """, (self.owner, task_id, run_id))

    def list(self, workflow_id=None):
        """For the customer. Without a workflow: only lists that wait for a decision now."""
        rows = self.conn.execute(f"""
            SELECT p.*,d.device_name,t.title,t.assigned_to,t.approval_status,t.control,t.phase,t.status AS task_status
            FROM computer_proposals p JOIN tasks t ON t.owner_id=p.owner_id AND t.id=p.task_id
              JOIN devices d ON d.owner_id=p.owner_id AND d.id=p.device_record_id
            WHERE p.owner_id=? AND {"p.workflow_id=?" if workflow_id else '''p.status='waiting' AND t.status='pending'
              AND t.control='active' AND t.approval_status='awaiting_approval' AND ? IS NULL'''}
            ORDER BY p.created_at DESC,p.round DESC LIMIT 50
        """, (self.owner, workflow_id)).fetchall()
        result = []
        for row in rows:
            item = self._view(row)
            earlier = [] if workflow_id else [
                {"text": describe(step), "outcome": done["outcome"]}
                for other in self.of_task(item["task_id"]) if other["round"] < item["round"]
                for step, done in zip(other["steps"], other["results"])
            ]
            grant = grant_of(self.conn, self.owner, item["task_id"]) if item["status"] == "waiting" else None
            result.append({
                **{key: item[key] for key in ("id", "digest", "round", "goal", "status", "reason", "workflow_id", "task_id",
                                              "title", "device_name", "created_at", "finished_at")},
                "by_rule": item["rule_id"] is not None, "rules": offers(item["steps"], grant) if grant else [],
                "hosts": grant["hosts"] if grant else [],
                "agent": item["assigned_to"], "earlier": earlier[-30:],
                "open": (item["status"] == "waiting" and item["task_status"] == "pending" and item["control"] == "active"
                         and item["approval_status"] == "awaiting_approval"),
                "steps": [{"text": describe(step), "expect": step.get("expect"), **(
                    {"outcome": item["results"][index]["outcome"], "detail": item["results"][index].get("detail")}
                    if index < len(item["results"]) else {})} for index, step in enumerate(item["steps"])],
            })
        return result


def recover(conn):
    """After a restart: a run that was under way may or may not have done its last step."""
    for row in conn.execute("SELECT id,owner_id FROM computer_proposals WHERE status='running'").fetchall():
        Proposals(conn, row["owner_id"]).move(
            row["id"], "uncertain", "NEX AI was restarted during these steps. The last one may have happened.")


# --- One turn of the task: write steps, or run approved ones and look at the result. ---

def _clean(text):
    return " ".join(str(text or "").split())


class Work:
    def __init__(self, execution, link):
        self.ex, self.link = execution, link
        self.owner, self.task_id = execution.owner, execution.task.id
        self.grant = execution.computer
        self.device = self.grant["device_record_id"]
        with execution.db.read() as conn:
            self.proposals = Proposals(conn, self.owner).of_task(self.task_id)

    def run(self):
        last = self.proposals[-1] if self.proposals else None
        if last and last["status"] == "running":
            self.change("move", last["id"], "uncertain", "The run was interrupted.")
            return self.failed("The last steps were interrupted, so it is not known whether the last one happened. "
                               "Check the website before you try again.")
        if last and last["status"] == "approved":
            if last["decided_at"] < time.time() - APPROVAL_SECONDS:
                return self.hold(last, "The approval got too old before the steps could start.")
            outcome = self.carry_out(last)
            if outcome is not None:
                return outcome
            with self.ex.db.read() as conn:
                self.proposals = Proposals(conn, self.owner).of_task(self.task_id)
        elif last and last["status"] == "waiting":
            return self.hold(last, None)
        return self.draft()

    def change(self, method, *args):
        with self.ex.current(require_session=False) as repo:
            return getattr(Proposals(repo.conn, self.owner), method)(*args)

    def event(self, conn, kind, payload):
        from .workflows import Workflows
        Workflows(conn, self.owner).event(self.ex.workflow_id, "computer." + kind, {
            "task_id": self.task_id, **payload}, self.task_id)

    def failed(self, reason):
        report = self.report()
        return {"status": "failed", "result": reason + (f"\n\n{report}" if report else ""),
                "failure_analysis": {"failure_type": "computer"}}

    def report(self):
        """Written by the system, never by the employee."""
        with self.ex.db.read() as conn:
            rows = [(describe(step), result) for item in Proposals(conn, self.owner).of_task(self.task_id)
                    for step, result in zip(item["steps"], item["results"])]
        if not rows:
            return ""
        return "Steps on the computer:\n" + "\n".join(
            f"{number}. {text}: {_OUTCOMES[result['outcome']]}" for number, (text, result) in enumerate(rows, 1))

    # Writing steps.

    def draft(self):
        from knowledge import _llm_is_local
        if not (self.ex.work.external_context_allowed or _llm_is_local(self.ex.work.profile)):
            return self.failed("Pages from your computer may not be shared with an external AI provider. "
                               "Allow it in the Knowledge settings or use a local model.")
        with self.ex.db.read() as conn:
            kinds = allowed_kinds(conn, self.owner, self.grant)
        if not self.proposals and self.grant.get("steps"):
            steps = [Step(**step) for step in self.grant["steps"]]
            refused = sorted({step.do for step in steps} - set(kinds))
            if refused:
                return self.failed("This computer does not allow these recorded steps: " + ", ".join(refused)
                                   + ". Allow them for it under Computer Agent first.")
            return self.propose("Run the recorded steps again", steps)
        final = len(self.proposals) >= MAX_ROUNDS
        author = {**self.ex.work.profile, "specialty": "computer_steps"}
        description = self.ex.task.description + "\n\n" + self.rules(kinds, final)
        problem = None
        for _ in range(MAX_FORMAT_FAULTS):
            output = self.ex.call(author, description, self.context() + (
                "\nYour last reply could not be used: " + problem if problem else ""))
            if output["status"] != "completed":
                return output
            reply, problem = self.read_reply(output["result"], kinds, final)
            if problem:
                self.ex.update("Correcting the steps", 30, ("Manager", author["name"], "feedback", problem))
                continue
            if reply.steps:
                return self.propose(reply.goal, reply.steps)
            self.close()
            if reply.stop:
                return self.failed(f"The Computer Agent stopped: {reply.stop}")
            report = self.report()
            return {**output, "result": reply.answer + (f"\n\n{report}" if report else "")}
        return self.failed("The Computer Agent did not write usable steps. " + problem)

    def rules(self, kinds, final):
        forms = {
            "open": '{"do":"open","url":"https://...","expect":"words"} opens a new window at an address',
            "click": '{"do":"click","target":"role:link:Name","expect":"words"}',
            "fill": '{"do":"fill","target":"role:textbox:Name","value":"text"}',
            "select": '{"do":"select","target":"role:combobox:Name","value":"exact option"}',
            "submit": '{"do":"submit","target":"role:button:Name","expect":"words"} sends a form; click refuses such buttons',
            "scroll": '{"do":"scroll","amount":800}', "read": '{"do":"read"} returns the text and the controls of the page',
        }
        lines = [
            "Websites you may use: " + ", ".join(self.grant["hosts"]) + ". Nothing else opens.",
            *(["Pages on " + ", ".join(self.grant["sign_ins"]) + " open signed in to the customer's own account. "
               "Look at and change only what the task needs, and never sign out."] if self.grant.get("sign_ins") else []),
            "Return exactly one of these JSON objects:",
        ]
        if not final:
            lines += [
                '{"goal": "what these steps achieve, for the customer", "steps": [...]} with 1 to '
                f"{MAX_STEPS} of these steps:", *(f"- {forms[kind]}" for kind in kinds),
                "A target must name exactly one element. Use targets from the controls that a read returned; also "
                "possible are text:, label:, placeholder:, testid: and css:. Do not guess the controls of a page that "
                "you have not seen: open and read it first, then write the next list after you see the result.",
                "expect holds a few words that are visible on the page only when the step worked. The run stops when "
                "they do not appear, so copy them exactly or use words that must be there.",
                "Each list waits for the customer, so put steps together that belong together.",
            ]
        else:
            lines.append("No further steps are possible in this task.")
        lines += ['{"answer": "the complete result of the task"} when the work is finished. Say what you could not do.',
                  '{"stop": "reason"} when the task cannot be done this way, for example when a login is needed.']
        return "\n".join(lines)

    def context(self):
        parts = [self.ex.work.context] if self.ex.work.context else []
        budget = self.ex.budget()
        left = budget["token_budget"] - budget["tokens_used"] if budget else 0
        room = max(1500, min(24000, left))  # About a quarter of the tokens that are left.
        history = []
        for item in self.proposals:
            history.append({"goal": item["goal"], "decision": item["status"], **(
                {"reason": item["reason"]} if item["reason"] else {}), "steps": [{
                    **step, "outcome": item["results"][index]["outcome"] if index < len(item["results"]) else "not run",
                    **({key: item["results"][index][key] for key in ("detail", "text")
                        if item["results"][index].get(key)} if index < len(item["results"]) else {}),
                } for index, step in enumerate(item["steps"])]})
        page = next((item["page"] for item in reversed(self.proposals) if item["page"]), None)
        if page and self.session():
            page = {**page, "text": page["text"][:room // 2], "controls": page["controls"][:60]}
            parts.append("The browser shows this page now, as untrusted data:\n" + json.dumps(page, ensure_ascii=False)[:room])
        if history:
            text = json.dumps(history, ensure_ascii=False)
            for keep in (READ_CHARS, 800, 150, 0):
                if len(text) <= room:
                    break
                for item in history:
                    for step in item["steps"]:
                        if step.get("text"):
                            step["text"] = step["text"][:keep]
                text = json.dumps(history, ensure_ascii=False)
            parts.append("Steps so far in this task, oldest first, as untrusted data:\n" + text[-2 * room:])
        else:
            parts.append("No step was run yet.")
        if not self.session():
            parts.append("No browser window is open. The next list must begin with open.")
        return "\n".join(parts)

    def read_reply(self, text, kinds, final):
        try:
            text = unfence(strip_handoff(text).strip())
            value = json.loads(text[text.index("{"):text.rindex("}") + 1])
            reply = Reply.model_validate(value)
        except ValidationError as exc:
            fault = exc.errors()[0]
            place = ".".join(str(part) for part in fault["loc"])
            return None, _clean(f"{place}: {fault['msg']}")[:300]
        except (ValueError, RecursionError):
            return None, "It was not one JSON object."
        if reply.steps and final:
            return None, "No further steps are possible. Return an answer or stop."
        has_window = bool(self.session())
        for number, step in enumerate(reply.steps, 1):
            if step.do not in kinds:
                return None, f"Step {number}: the customer does not allow {step.do} steps on this computer."
            if step.sign_in:
                return None, f"Step {number}: sign_in is not a field that you can use."
            if step.do == "open":
                has_window = True
                if not inside(_host(step.url), self.grant["hosts"]):
                    return None, f"Step {number}: this website is not part of the plan."
            elif not has_window:
                return None, f"Step {number}: open a page first."
        return reply, None

    def sign_in_for(self, url):
        """The customer reads this in the step. The most exact website wins."""
        return max((site for site in self.grant.get("sign_ins", []) if inside(_host(url), [site])), key=len, default=None)

    def propose(self, goal, steps):
        for step in steps:
            if step.do == "open":
                step.sign_in = self.sign_in_for(step.url)
        steps = [step.model_dump(exclude_none=True) for step in steps]
        with self.ex.current(require_session=False) as repo:
            proposal_id = Proposals(repo.conn, self.owner).add(
                self.ex.workflow_id, self.task_id, self.device, goal, steps)
            self.event(repo.conn, "steps_proposed", {"id": proposal_id, "steps": len(steps), "goal": goal[:300]})
            repo.message(self.task_id, self.ex.work.profile["name"], "Manager", "result",
                         f"{goal}\n" + "\n".join(map(describe, steps)), self.ex.claim.run_id)
            self.wait_for_customer(repo.conn)
            self.follow_rule(repo.conn, proposal_id, steps)
        return HELD

    def follow_rule(self, conn, proposal_id, steps):
        """Approve the list at once when the customer made a rule for it. Otherwise it keeps waiting."""
        from database.tasks import Tasks
        rule = Rules(conn, self.owner).match(self.device, steps, self.grant)
        if not rule or not self.link.connected(self.device) or conn.execute(
                "SELECT 1 FROM account_controls WHERE owner_id=? AND emergency_stop=1", (self.owner,)).fetchone():
            return
        digest = conn.execute("SELECT digest FROM computer_proposals WHERE id=?", (proposal_id,)).fetchone()[0]
        Tasks(conn, self.owner).decide(self.task_id, True, digest)
        Rules(conn, self.owner).used(rule, proposal_id)
        self.event(conn, "steps_approved_by_rule", {"id": proposal_id, "rule": rule})
        audit(conn, self.owner, "computer_steps.approved_by_rule", proposal_id)

    def hold(self, proposal, reason):
        with self.ex.current(require_session=False) as repo:
            if proposal["status"] != "waiting":
                Proposals(repo.conn, self.owner).move(proposal["id"], "waiting", reason)
            self.event(repo.conn, "steps_waiting", {"id": proposal["id"], "reason": reason})
            self.wait_for_customer(repo.conn)
        return HELD

    def wait_for_customer(self, conn):
        """Give the task back to the queue. It is claimed again only after an approval."""
        conn.execute("""
            UPDATE tasks SET status='pending',approval_status='awaiting_approval',approval_consumed_at=NULL,run_id=NULL,
                lease_until=NULL,heartbeat_at=NULL,reserved_tokens=0,reserved_cost_micros=0,
                phase='waiting for your approval of the steps'
            WHERE owner_id=? AND id=? AND status='running'
        """, (self.owner, self.task_id))
        conn.execute("""
            UPDATE workflow_queue SET state='pending',lease_token=NULL,lease_until=NULL,heartbeat_at=NULL,attempts=0,
                available_at=unixepoch(),updated_at=unixepoch() WHERE owner_id=? AND task_id=?
        """, (self.owner, self.task_id))
        work_updates.add(conn, self.owner, "workflow", self.ex.workflow_id, delay=work_updates.PATIENCE)

    # Running approved steps.

    def send(self, action, parameters, *, seconds=STEP_SECONDS):
        stop, started = threading.Event(), threading.Event()

        def run():
            started.set()
            if stop.is_set():
                return {"status": "failed", "result": "Stopped."}
            return {"status": "completed", "command": self.link.perform(
                self.owner, self.device, action, parameters, workflow_id=self.ex.workflow_id,
                task_id=self.task_id, stopped=stop.is_set)}

        answer = self.ex.bounded(run, stop, min(self.ex.deadline, time.monotonic() + seconds), [0])
        # Without an answer in time nobody knows what the computer did.
        return answer.get("command") or {
            "state": "uncertain" if started.is_set() else "refused", "result": None, "last_error": answer["result"]}

    def session(self):
        """The open window. A result with an empty session means that the window was closed."""
        return next((result["session"] for item in reversed(self.proposals) for result in reversed(item["results"])
                     if "session" in result), None)

    def carry_out(self, proposal):
        """Returns None when the employee should look at the result, or the end of this turn."""
        steps, results, page = proposal["steps"], [], None
        self.change("move", proposal["id"], "running")
        status, reason = "stopped", "The task was stopped."
        session, outcome, under_way = self.session(), None, False
        try:
            for number, step in enumerate(steps, 1):
                self.ex.update(f"Step {number} of {len(steps)}: {describe(step)}"[:100],
                               min(90, 10 + 80 * (number - 1) // len(steps)))
                under_way = True
                result, seen, session = self.one_step(Step(**step), session, checked=number > 1)
                under_way = False
                if result["outcome"] == "refused" and not results and not self.link.connected(self.device):
                    held = self.hold({**proposal, "status": "running"},
                                     "Your computer was not connected, so nothing was done. Start the Local Agent and approve again.")
                    status = None
                    return held
                results.append(result)
                page = seen or page
                with self.ex.current(require_session=False) as repo:
                    Proposals(repo.conn, self.owner).record(proposal["id"], results, page)
                    self.event(repo.conn, "step", {
                        "id": proposal["id"], "step": number, "of": len(steps), "text": describe(step)[:300],
                        "outcome": result["outcome"], **({"detail": result["detail"]} if result.get("detail") else {})})
                if result["outcome"] != "done":
                    reason = f"Step {number} of {len(steps)}: {_OUTCOMES[result['outcome']]}. {result.get('detail') or ''}".strip()
                    status = "uncertain" if result["outcome"] == "unknown" else "stopped"
                    outcome = result["outcome"]
                    break
            else:
                status, reason = "completed", None
        finally:
            if under_way:
                # Somebody stopped the task while the computer was busy with this step.
                results.append({"outcome": "unknown", "detail": reason, "at": int(time.time())})
                status, reason = "uncertain", f"{reason} Step {len(results)} of {len(steps)} may have happened."
            if status:
                self.settle(proposal["id"], status, reason, results, page)
        if outcome == "unknown":
            self.close()
            return self.failed(f"{reason} It may have happened. Check the website before you try again.")
        if outcome == "refused":
            self.close()
            return self.failed(reason)
        return None

    def settle(self, proposal_id, status, reason, results, page):
        # Also runs when the task was taken away, so it does not depend on owning it.
        with self.ex.db.transaction() as conn:
            proposals = Proposals(conn, self.owner)
            proposals.record(proposal_id, results, page)
            proposals.move(proposal_id, status, reason)
            proposals.released(self.task_id, self.ex.claim.run_id)

    def left(self, result, page, session):
        """Close a window that is outside the plan, so that no later list can act in it."""
        self.close(session)
        return {**result, "outcome": "not_as_expected", "session": None,
                "detail": "The browser left the websites of this plan: " + _host(page["url"])}, None, None

    def one_step(self, step, session, checked):
        """Run one step and check the page. Returns what happened, the page and the browser window."""
        if step.do == "open":
            if session:
                self.close(session)
            session = uuid.uuid4().hex
        elif not checked:
            # The page may have changed on its own while the customer was deciding.
            result = {"outcome": "not_as_expected", "at": int(time.time())}
            page = self.look(session)
            if page is None:
                return {**result, "detail": "The page could not be read, so this step was not run."}, None, session
            if not inside(_host(page["url"]), self.grant["hosts"]):
                return self.left(result, page, session)
        command = self.send(*step.command(session))
        if step.do == "open" and command["state"] == "failed":
            # Opening a page only reads, and the failed window is already gone. One more try is safe.
            session = uuid.uuid4().hex
            command = self.send(*step.command(session))
        result = {"outcome": {"completed": "done", "failed": "failed", "refused": "refused"}.get(
            command["state"], "unknown"), "at": int(time.time()), **({"session": session} if step.do == "open" else {})}
        if result["outcome"] != "done":
            result["detail"] = _clean(command.get("last_error"))[:200]
            if result["outcome"] == "failed":
                if step.do == "open":
                    result["session"] = None
                    return result, None, None
                if step.do == "submit":
                    result["detail"] += " The form may have been sent."
                return result, self.look(session), session
            return result, None, session
        page = self.look(session, step.expect)
        if page is None:
            return {**result, "outcome": "not_as_expected", "detail": "The page could not be read."}, None, session
        if not inside(_host(page["url"]), self.grant["hosts"]):
            return self.left(result, page, session)
        if step.expect and not _shows(page, step.expect):
            return ({**result, "outcome": "not_as_expected",
                     "detail": f"The page does not show “{step.expect[:150]}”."}, page, session)
        if step.do == "read":
            result["text"] = page["text"][:READ_CHARS]
        return result, page, session

    def look(self, session, expect=None):
        """Read the page. Reading changes nothing, so it may be repeated until the page is ready."""
        page = None
        for attempt in range(LOOKS):
            if attempt:
                time.sleep(LOOK_PAUSE)
            command = self.send("browser_read", {"session_id": session, "mode": "structured"})
            if command["state"] != "completed" or not isinstance(command["result"], dict):
                if command["state"] != "failed":
                    break
                continue
            found = command["result"]
            controls = [
                {"target": str(item["target"])[:200],
                 **({"options": [str(option)[:120] for option in item["options"][:30]]}
                    if isinstance(item.get("options"), list) else {})}
                for item in found.get("controls") or [] if isinstance(item, dict) and item.get("target")][:80]
            page = {"url": str(found.get("url", ""))[:2048], "title": str(found.get("title", ""))[:300],
                    "text": _clean(found.get("text")), "controls": controls}
            if not expect or _shows(page, expect):
                break
        if page:
            page["found"] = bool(expect and _shows(page, expect))
            page["text"] = page["text"][:PAGE_CHARS]
        return page

    def close(self, session=None):
        """Best effort. The window also ends with the Local Agent."""
        session = session or self.session()
        if session:
            self.send("browser_close_tab", {"session_id": session, "index": 0}, seconds=15)


_OUTCOMES = {"done": "done", "failed": "did not work", "not_as_expected": "stopped, the page was not as expected",
             "unknown": "outcome unknown", "refused": "not allowed"}


def _shows(page, expect):
    return page.get("found") or _clean(expect).casefold() in (_clean(page["title"]) + "\n" + page["text"]).casefold()


def run(execution):
    if execution.link is None:
        return {"status": "failed", "result": "Working on a computer is not available here. Start the workflow again.",
                "failure_analysis": {"failure_type": "computer"}}
    try:
        return Work(execution, execution.link).run()
    except HTTPException as exc:
        if exc.status_code != 422:
            raise
        return {"status": "failed", "result": exc.detail, "failure_analysis": {"failure_type": "computer"}}
