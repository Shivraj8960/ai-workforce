"""Connected business apps: encrypted sign-ins, customer-set permissions and approved changes.

An employee reaches an app only when the customer switched the tool on and approved a plan
that names the app. Tools marked `read` run at once. Tools marked `approve` never run during
a task: the exact request is stored, and runs once if the customer approves that row.
"""

import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from urllib.parse import urlsplit

import work_updates
from ai_credentials import CredentialStorageError, decrypt, encrypt
from database.repositories import Conflict, NotFound
from . import app_sign_in, known_apps, mcp_client, outbound, whatsapp
from .mcp_client import AppError, Refused, SignInNeeded

log = logging.getLogger("nex.connections")


PREFIX = "app:"
MAX_CONNECTIONS = 10
MAX_REQUESTS = 10  # Changes one task may ask for.
MAX_LISTED = 30  # Tools of one app described to an employee.
LISTING_CHARS = 12000
ARGUMENT_CHARS = 20000
SECRET_CHARS = 60000
ACTION_SECONDS = 7 * 24 * 60 * 60
STUCK_SECONDS = 300
_locks = {}
_locks_guard = threading.Lock()


def enabled():
    return os.getenv("NEX_APP_CONNECTIONS", "").strip().lower() == "enabled"


def _seal(owner, scope, value):
    text = base64.urlsafe_b64encode(json.dumps(value).encode()).decode()
    return encrypt(owner, scope, text, limit=SECRET_CHARS)


def _open(owner, scope, version, ciphertext):
    return json.loads(base64.urlsafe_b64decode(decrypt(owner, scope, version, ciphertext, limit=SECRET_CHARS + 100)))


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Connections:
    """Database side. Nothing here contacts an app."""

    def __init__(self, conn, owner):
        self.conn, self.owner = conn, owner

    def _row(self, connection_id):
        row = self.conn.execute(
            "SELECT * FROM app_connections WHERE owner_id=? AND id=?", (self.owner, connection_id)).fetchone()
        if not row:
            raise NotFound("Connection not found")
        return row

    def view(self, connection_id):
        row = self._row(connection_id)
        tools = []
        for item in self.conn.execute("""
            SELECT definition_json,digest,mode FROM app_tools WHERE owner_id=? AND connection_id=? ORDER BY position,name
        """, (self.owner, connection_id)):
            tool = json.loads(item["definition_json"])
            tools.append({"name": tool["name"], "title": tool["title"], "description": tool["description"],
                          "reads_only": tool["reads_only"], "digest": item["digest"], "mode": item["mode"]})
        # Neither the full address nor any credential ever leaves the server.
        return {**{key: row[key] for key in ("id", "name", "host", "auth", "status", "updated_at")}, "tools": tools}

    def list(self):
        return [self.view(row["id"]) for row in self.conn.execute(
            "SELECT id FROM app_connections WHERE owner_id=? ORDER BY name", (self.owner,)).fetchall()]

    def add(self, name, url, token=None):
        if self.conn.execute("SELECT count(*) FROM app_connections WHERE owner_id=?",
                             (self.owner,)).fetchone()[0] >= MAX_CONNECTIONS:
            raise Conflict(f"At most {MAX_CONNECTIONS} apps can be connected")
        if self.conn.execute("SELECT 1 FROM app_connections WHERE owner_id=? AND name=?", (self.owner, name)).fetchone():
            raise Conflict("Another connected app already has this name")
        connection_id = "CON-" + uuid.uuid4().hex
        version, ciphertext = _seal(self.owner, "app/" + connection_id, {"url": url, "token": token})
        self.conn.execute("""
            INSERT INTO app_connections(id,owner_id,name,host,auth,key_version,ciphertext) VALUES (?,?,?,?,?,?,?)
        """, (connection_id, self.owner, name, urlsplit(url).hostname, "token" if token else "none", version, ciphertext))
        return connection_id

    def secret(self, connection_id):
        row = self._row(connection_id)
        try:
            return row, _open(self.owner, "app/" + connection_id, row["key_version"], row["ciphertext"])
        except (CredentialStorageError, ValueError):
            raise AppError("The stored sign-in of this app cannot be read. Remove the app and connect it again.") from None

    def store(self, connection_id, secret, auth):
        version, ciphertext = _seal(self.owner, "app/" + connection_id, secret)
        self.conn.execute("""
            UPDATE app_connections SET key_version=?,ciphertext=?,auth=?,updated_at=unixepoch() WHERE owner_id=? AND id=?
        """, (version, ciphertext, auth, self.owner, connection_id))

    def sign_in_needed(self, connection_id, scope=""):
        scopes = self._row(connection_id)["scope"].split() + scope.split()
        self.conn.execute("""
            UPDATE app_connections SET status='sign_in_needed',scope=?,updated_at=unixepoch() WHERE owner_id=? AND id=?
        """, (" ".join(dict.fromkeys(scopes))[:4000], self.owner, connection_id))

    def connected(self, connection_id, protocol, tools):
        """Replace the tool list. A new or changed tool starts switched off."""
        self.conn.execute("""
            UPDATE app_connections SET status='connected',protocol=?,updated_at=unixepoch() WHERE owner_id=? AND id=?
        """, (protocol, self.owner, connection_id))
        known = {row["name"]: row for row in self.conn.execute(
            "SELECT name,digest,mode FROM app_tools WHERE owner_id=? AND connection_id=?", (self.owner, connection_id))}
        self.conn.execute("DELETE FROM app_tools WHERE owner_id=? AND connection_id=?", (self.owner, connection_id))
        for position, tool in enumerate(tools):
            digest, old = mcp_client.digest(tool), known.get(tool["name"])
            self.conn.execute("""
                INSERT INTO app_tools(owner_id,connection_id,name,definition_json,digest,mode,position)
                VALUES (?,?,?,?,?,?,?)
            """, (self.owner, connection_id, tool["name"], json.dumps(tool, ensure_ascii=False), digest,
                  old["mode"] if old and old["digest"] == digest else "off", position))

    def permit(self, connection_id, choices):
        self._row(connection_id)
        for choice in choices:
            # The digest proves that the customer decided about this definition.
            if not self.conn.execute("""
                UPDATE app_tools SET mode=? WHERE owner_id=? AND connection_id=? AND name=? AND digest=?
            """, (choice["mode"], self.owner, connection_id, choice["name"], choice["digest"])).rowcount:
                raise Conflict("The tools of this app changed. Look at them again")
        if self.conn.execute("""
            SELECT count(*) FROM app_tools WHERE owner_id=? AND connection_id=? AND mode<>'off'
        """, (self.owner, connection_id)).fetchone()[0] > MAX_LISTED:
            raise Conflict(f"At most {MAX_LISTED} tools of one app can be switched on")

    def remove(self, connection_id):
        self._row(connection_id)
        self.conn.execute("""
            UPDATE app_actions SET status='rejected',result='The app was disconnected.',decided_at=unixepoch()
            WHERE owner_id=? AND connection_id=? AND status='pending'
        """, (self.owner, connection_id))
        self.conn.execute("DELETE FROM app_connections WHERE owner_id=? AND id=?", (self.owner, connection_id))

    def remember_sign_in(self, connection_id, state, grant):
        self.conn.execute("DELETE FROM app_sign_ins WHERE expires_at<unixepoch() OR (owner_id=? AND connection_id=?)",
                          (self.owner, connection_id))
        version, ciphertext = _seal(self.owner, "app-sign-in/" + connection_id, grant)
        self.conn.execute("""
            INSERT INTO app_sign_ins(state_sha256,owner_id,connection_id,key_version,ciphertext,expires_at)
            VALUES (?,?,?,?,?,unixepoch()+?)
        """, (_digest(state), self.owner, connection_id, version, ciphertext, app_sign_in.LIFETIME))

    def take_sign_in(self, state):
        """Each sign-in works once, and only for the workspace that began it."""
        row = self.conn.execute("""
            DELETE FROM app_sign_ins WHERE state_sha256=? AND owner_id=? AND expires_at>=unixepoch() RETURNING *
        """, (_digest(state), self.owner)).fetchone()
        if not row:
            raise Conflict("This sign-in is not valid any more. Start it again")
        return row["connection_id"], _open(
            self.owner, "app-sign-in/" + row["connection_id"], row["key_version"], row["ciphertext"])

    def usable(self):
        """Names of connected apps with at least one tool switched on."""
        return [row["name"] for row in self.conn.execute("""
            SELECT name FROM app_connections c WHERE owner_id=? AND status='connected' AND EXISTS (
                SELECT 1 FROM app_tools t WHERE t.owner_id=c.owner_id AND t.connection_id=c.id AND t.mode<>'off')
            ORDER BY name
        """, (self.owner,))] if enabled() else []

    def permitted(self, connection_id):
        """Current definition and permission of every tool that is switched on."""
        return {row["name"]: row for row in self.conn.execute("""
            SELECT t.name,t.definition_json,t.digest,t.mode FROM app_tools t JOIN app_connections c
              ON c.owner_id=t.owner_id AND c.id=t.connection_id
            WHERE t.owner_id=? AND t.connection_id=? AND t.mode<>'off' AND c.status='connected' ORDER BY t.position,t.name
        """, (self.owner, connection_id))} if enabled() else {}


# --- Contacting an app. Always outside a transaction. ---

def _list_tools(target):
    return (whatsapp if whatsapp.handles(target.url) else mcp_client).list_tools(target)


def _call_tool(target, tool, arguments):
    return (whatsapp if whatsapp.handles(target.url) else mcp_client).call_tool(target, tool, arguments)



def _target(row, secret):
    oauth = secret.get("oauth")
    return mcp_client.Target(secret["url"], oauth["access"] if oauth else secret.get("token"), row["protocol"])


def _renewed(db, owner, connection_id, used):
    """Renew a sign-in once, although several tasks may find it expired together."""
    with _locks_guard:
        lock = _locks.setdefault(connection_id, threading.Lock())
    with lock:
        with db.read() as conn:
            row, secret = Connections(conn, owner).secret(connection_id)
        if secret["oauth"]["access"] == used:
            secret["oauth"] = app_sign_in.renew(secret["oauth"])
            with db.transaction() as conn:
                Connections(conn, owner).store(connection_id, secret, "oauth")
        return row, secret


def contact(db, owner, connection_id, action):
    """Run `action(target)` with a valid sign-in. Only an unaccepted request is repeated."""
    with db.read() as conn:
        row, secret = Connections(conn, owner).secret(connection_id)
    try:
        oauth = secret.get("oauth")
        if oauth and oauth["expires_at"] and oauth["expires_at"] < time.time() + 60:
            row, secret = _renewed(db, owner, connection_id, oauth["access"])
        try:
            return action(_target(row, secret))
        except SignInNeeded as exc:
            # A 401 means that the app did nothing, so asking again is safe.
            if not secret.get("oauth") or "insufficient_scope" in exc.challenge:
                raise
            row, secret = _renewed(db, owner, connection_id, secret["oauth"]["access"])
            return action(_target(row, secret))
    except SignInNeeded as exc:
        with db.transaction() as conn:
            Connections(conn, owner).sign_in_needed(connection_id, app_sign_in.challenged_scope(exc.challenge))
        raise


def refresh(db, owner, connection_id, *, signed_in=False):
    """Read the tool list again. Returns the browser address when the customer must sign in."""
    with db.read() as conn:
        row, secret = Connections(conn, owner).secret(connection_id)
    try:
        if row["protocol"] and row["status"] == "sign_in_needed" and not signed_in:
            # The app refused this sign-in before. It may still answer the list, which proves
            # nothing. Asked without a sign-in, the app may tell where to get one.
            if row["auth"] != "token":
                mcp_client.list_tools(mcp_client.Target(secret["url"], None, row["protocol"]))
            raise SignInNeeded
        protocol, tools = contact(db, owner, connection_id, _list_tools)
        if row["auth"] == "none" and app_sign_in.published(secret["url"]):
            # Some apps, such as Google's, list their tools to everybody and refuse every use.
            raise SignInNeeded
    except SignInNeeded as exc:
        if row["auth"] == "token":
            raise SignInNeeded("The app did not accept the access token.") from None
        address, state, grant = app_sign_in.begin(
            secret["url"], exc.challenge, row["scope"], known_apps.usual_scopes(secret["url"]),
            known_apps.issuer(secret["url"]))
        with db.transaction() as conn:
            Connections(conn, owner).remember_sign_in(connection_id, state, grant)
        return address
    with db.transaction() as conn:
        Connections(conn, owner).connected(connection_id, protocol, tools)
    return None


def finish_sign_in(db, owner, connection_id, grant, code, issuer):
    oauth = app_sign_in.finish(grant, code, issuer)
    with db.transaction() as conn:
        connections = Connections(conn, owner)
        _row, secret = connections.secret(connection_id)
        connections.store(connection_id, {"url": secret["url"], "oauth": oauth}, "oauth")
    return refresh(db, owner, connection_id, signed_in=True)


# --- What an employee sees during one task. ---

_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool, "array": list, "object": dict}


def _check(schema, arguments):
    """Catch plain mistakes early. The app itself checks the rest."""
    fields = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    missing = [name for name in required if isinstance(name, str) and name not in arguments]
    if missing:
        raise AppError("Missing arguments: " + ", ".join(missing)[:300])
    if schema.get("additionalProperties") is False and set(arguments) - set(fields):
        raise AppError("Unknown arguments: " + ", ".join(sorted(set(arguments) - set(fields)))[:300])
    for name, value in arguments.items():
        kind = fields[name].get("type") if isinstance(fields.get(name), dict) else None
        expected = _TYPES.get(kind) if isinstance(kind, str) else None
        if expected and (not isinstance(value, expected) or isinstance(value, bool) and kind != "boolean"):
            raise AppError(f"The argument {name[:100]} must be of type {kind}.")


def _shape(schema):
    """A short form of an input schema for the prompt."""
    fields = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    shape = {}
    for name, field in list(fields.items())[:30]:
        field = field if isinstance(field, dict) else {}
        text = str(field.get("type", "any"))[:40]
        if isinstance(field.get("enum"), list):
            text = "one of " + json.dumps(field["enum"], ensure_ascii=False)[:200]
        elif field.get("type") in ("array", "object"):
            text = json.dumps({key: value for key, value in field.items() if key != "description"}, ensure_ascii=False)[:400]
        detail = " ".join(str(field.get("description", "")).split())[:150]
        shape[name] = text + (", required" if name in required else "") + (": " + detail if detail else "")
    return shape


class Apps:
    """The apps granted to one task run, and the changes it asks for."""

    def __init__(self, db, owner, names=(), *, may_change=True):
        self.may_change = may_change
        self.db, self.owner, self.ids, self.hosts, self.cycle = db, owner, {}, {}, 0
        self.requests, self.answers = [], {}
        with db.read() as conn:
            usable = Connections(conn, owner).usable()
            for name in names:
                if name in usable:
                    self.ids[name], self.hosts[name] = conn.execute(
                        "SELECT id,host FROM app_connections WHERE owner_id=? AND name=?", (owner, name)).fetchone()

    def describe(self, name):
        with self.db.read() as conn:
            tools = Connections(conn, self.owner).permitted(self.ids[name])
        lines = []
        for row in tools.values():
            tool = json.loads(row["definition_json"])
            lines.append(json.dumps({
                "tool": tool["name"], "about": (tool["description"] or tool["title"])[:400], "arguments": _shape(tool["schema"]),
                "runs": "at once" if row["mode"] == "read" else (
                    "only after the customer approves it later" if self.may_change else "not in this task"),
            }, ensure_ascii=False))
            if sum(map(len, lines)) > LISTING_CHARS:
                lines.pop()
                lines.append(json.dumps({"more_tools": list(tools)[len(lines):]}, ensure_ascii=False)[:1000])
                break
        return "\n".join(lines)

    def use(self, name, tool_name, arguments):
        with self.db.read() as conn:
            # Read again on every call, because the customer may have changed it meanwhile.
            row = Connections(conn, self.owner).permitted(self.ids.get(name, "")).get(tool_name)
        if not row:
            raise AppError("This app has no such tool, or the customer switched it off.")
        try:
            text = json.dumps(arguments, ensure_ascii=False, sort_keys=True, allow_nan=False)
            text.encode()
        except (ValueError, RecursionError):
            raise AppError("The arguments are not valid JSON.") from None
        if len(text) > ARGUMENT_CHARS:
            raise AppError("The arguments are too large.")
        tool = json.loads(row["definition_json"])
        _check(tool["schema"], arguments)
        if row["mode"] == "read":
            worked, answer = contact(self.db, self.owner, self.ids[name],
                                     lambda target: _call_tool(target, tool, arguments))
            if not worked:
                raise AppError("The app reported a problem: " + answer[:1500])
            return answer
        if not self.may_change:
            raise AppError("Another task of this plan finishes the work and asks for changes. Describe what it needs.")
        if self.hosts[name] == whatsapp.HOST:
            # The employee can still correct a mistake now. After the approval nobody can.
            contact(self.db, self.owner, self.ids[name], lambda target: whatsapp.check(target, tool, arguments))
        request = {"app": name, "tool": tool_name, "arguments": json.loads(text), "tool_digest": row["digest"],
                   "cycle": self.cycle}
        # A corrected draft replaces what earlier drafts asked of the same tool.
        kept = [item for item in self.requests if item["cycle"] == self.cycle
                or (item["app"], item["tool"]) != (name, tool_name)]
        if request not in kept:
            if len(kept) >= MAX_REQUESTS:
                raise AppError(f"One task can ask for at most {MAX_REQUESTS} changes.")
            kept.append(request)
        self.requests = kept
        return ("Written down, not done. The customer sees exactly this request after your task is finished and may "
                "approve or refuse it. Say in your answer that it waits for approval. Never say that it happened.")

    def waiting(self):
        """What a reviewer must see, and an author may still replace."""
        return [{key: item[key] for key in ("app", "tool", "arguments")} for item in self.requests]

    def publish(self, conn, workflow_id, task_id, agent):
        """Store the requests of an accepted task for the customer's decision."""
        stored = []
        for item in self.requests:
            row = conn.execute("SELECT host FROM app_connections WHERE owner_id=? AND id=?",
                               (self.owner, self.ids[item["app"]])).fetchone()
            if not row:
                continue
            action_id = "ACT-" + uuid.uuid4().hex
            arguments = json.dumps(item["arguments"], ensure_ascii=False, sort_keys=True)
            conn.execute("""
                INSERT INTO app_actions(id,owner_id,connection_id,app,host,workflow_id,task_id,agent,tool,tool_digest,
                    arguments_json,digest,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,unixepoch()+?)
            """, (action_id, self.owner, self.ids[item["app"]], item["app"], row["host"], workflow_id, task_id, agent,
                  item["tool"], item["tool_digest"], arguments,
                  _digest("\n".join((action_id, self.ids[item["app"]], item["tool"], item["tool_digest"], arguments))),
                  ACTION_SECONDS))
            stored.append({"id": action_id, "app": item["app"], "tool": item["tool"]})
        if stored:
            work_updates.add(conn, self.owner, "workflow", workflow_id, delay=work_updates.PATIENCE)
        return stored


# --- The customer's decision. ---

class Actions:
    def __init__(self, conn, owner):
        self.conn, self.owner = conn, owner

    def tidy(self):
        self.conn.execute("""
            UPDATE app_actions SET status='expired',finished_at=unixepoch()
            WHERE owner_id=? AND status='pending' AND expires_at<unixepoch()
        """, (self.owner,))
        # The server stopped while the app was working. Nobody may assume either outcome.
        self.conn.execute("""
            UPDATE app_actions SET status='unknown',finished_at=unixepoch(),
                result='NEX AI was interrupted. Check in the app whether this happened.'
            WHERE owner_id=? AND status='running' AND decided_at<unixepoch()-?
        """, (self.owner, STUCK_SECONDS))

    def list(self, *, waiting=False, limit=50):
        rows = self.conn.execute(f"""
            SELECT id,app,host,workflow_id,task_id,agent,tool,arguments_json,digest,status,result,created_at,expires_at,
                finished_at FROM app_actions WHERE owner_id=? {"AND status='pending' AND expires_at>=unixepoch()" if waiting else ""}
            ORDER BY created_at DESC,id LIMIT ?
        """, (self.owner, limit))
        return [{("arguments" if key == "arguments_json" else key): json.loads(row[key]) if key == "arguments_json"
                 else row[key] for key in row.keys()} for row in rows]

    def _waiting(self, action_id, digest):
        row = self.conn.execute("SELECT * FROM app_actions WHERE owner_id=? AND id=?", (self.owner, action_id)).fetchone()
        if not row:
            raise NotFound("Request not found")
        if row["status"] != "pending" or row["expires_at"] < time.time():
            raise Conflict("This request is not waiting for a decision any more")
        if row["digest"] != digest:
            raise Conflict("This is not the request that was shown")
        return row

    def reject(self, action_id, digest):
        self._waiting(action_id, digest)
        self.conn.execute("UPDATE app_actions SET status='rejected',decided_at=unixepoch() WHERE owner_id=? AND id=?",
                          (self.owner, action_id))

    def start(self, action_id, digest):
        """Claim a request. Whoever claims it is the only one that runs it."""
        row = self._waiting(action_id, digest)
        if self.conn.execute("SELECT 1 FROM account_controls WHERE owner_id=? AND emergency_stop=1",
                             (self.owner,)).fetchone():
            raise Conflict("The emergency stop is active")
        tool = Connections(self.conn, self.owner).permitted(row["connection_id"]).get(row["tool"])
        if not tool:
            raise Conflict("The app is not connected, or this tool is switched off")
        if tool["digest"] != row["tool_digest"]:
            raise Conflict("The app changed this tool after the request was written. Ask for it again")
        self.conn.execute("""
            UPDATE app_actions SET status='running',decided_at=unixepoch(),result=NULL WHERE owner_id=? AND id=?
        """, (self.owner, action_id))
        return row, json.loads(tool["definition_json"])

    def finish(self, action_id, status, result):
        return self.conn.execute("""
            UPDATE app_actions SET status=?,result=?,finished_at=CASE WHEN ?='pending' THEN NULL ELSE unixepoch() END
            WHERE owner_id=? AND id=? AND status='running'
        """, (status, result[:6000], status, self.owner, action_id)).rowcount == 1


def perform(db, owner, row, tool):
    """Send an approved request once and record what is known about the outcome."""
    try:
        worked, text = contact(db, owner, row["connection_id"], lambda target: _call_tool(
            target, tool, json.loads(row["arguments_json"])))
        status = "completed" if worked else "failed"
    except Refused as exc:
        status, text = "failed", str(exc)
    except AppError as exc:
        status, text = ("unknown", f"{exc} Check in the app whether this happened.") if exc.reached else ("pending", str(exc))
    except Exception:
        log.exception("A request to a connected app failed inside the server")
        status, text = "unknown", "An internal error interrupted this. Check in the app whether it happened."
    with db.transaction() as conn:
        Actions(conn, owner).finish(row["id"], status, text)
    return status, text


def grant(name):
    """The app that a plan grant names, or None."""
    found = re.fullmatch(re.escape(PREFIX) + r"([a-z0-9][a-z0-9-]{1,29})", name) if isinstance(name, str) else None
    return found[1] if found else None


def address(value):
    """An app address as the customer typed it, or None."""
    value = value.strip() if isinstance(value, str) else value
    return outbound.https_address(value)
