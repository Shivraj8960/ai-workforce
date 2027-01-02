"""Repeat a finished workflow on a schedule, or when another system calls.

An automation stores the exact plan of a workflow that the customer saw complete. In mode
`ask` every run waits for approval like any new plan. In mode `run` the customer approved
that plan for every run. Each run is still a normal workflow with its own budgets, and
requests that need an exact approval still wait for one.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException

import work_updates
from billing import consume_entitlement
from database.repositories import Conflict, NotFound, Owned
from workspace import store_file
from . import planning, tools
from .store import Workforce
from .workflow_api import add_attachment_tasks
from .workflows import Workflows


log = logging.getLogger("nex.automations")
MAX_AUTOMATIONS = 20
MAX_EVENT_BYTES = 64 * 1024
MAX_OPEN_EVENTS = 5  # Runs of one webhook that may be unfinished together.
KEPT_RUNS = 200
KEPT_EVENTS = 20  # Event files of older, finished runs are deleted.
LATE_SECONDS = 6 * 60 * 60  # After a longer outage a missed run is skipped, not caught up.
FAILURES_TO_PAUSE = 3
# The customer may still use the service. Execution checks the full account state again.
_ACTIVE = "c.is_active=1 AND (c.verification_required=0 OR c.email_verified_at IS NOT NULL)"
OPEN = ("draft", "needs_clarification", "approved", "queued", "running", "paused")


def zone(name):
    """A time zone by its IANA name, or None."""
    if name == "UTC":
        return timezone.utc
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_+-]{1,30}(/[A-Za-z0-9_+-]{1,30}){0,2}", name):
        return None
    try:
        return ZoneInfo(name)
    except (OSError, ValueError, KeyError):
        return None


def _day_of_month(year, month, day):
    last = (datetime(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)).day
    return min(day, last)


def next_time(schedule, after):
    """First moment after `after` (epoch seconds) that fits, by the customer's own clock."""
    hour, minute = map(int, schedule["time"].split(":"))
    clock = zone(schedule["timezone"])
    if clock is None:
        raise ValueError("Unknown time zone")
    if schedule["every"] == "hour":
        local = datetime.fromtimestamp(after, clock)
        wait = (minute - local.minute) % 60 * 60 - local.second
        return int(after) + (wait if wait > 0 else wait + 3600)
    day = datetime.fromtimestamp(after, clock).date() - timedelta(days=1)
    for _ in range(70):
        day += timedelta(days=1)
        fits = {
            "day": True, "weekday": day.weekday() < 5, "week": day.weekday() == schedule.get("weekday"),
            "month": day.day == _day_of_month(day.year, day.month, schedule.get("day") or 1),
        }[schedule["every"]]
        # An hour that a clock change skips runs right after the change; a repeated one runs once.
        moment = int(datetime(day.year, day.month, day.day, hour, minute, tzinfo=clock).timestamp())
        if fits and moment > after:
            return moment
    raise ValueError("Schedule never fits")


def _digest(*parts):
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _approved(row):
    return _digest(row["owner_id"], row["id"], row["kind"], row["mode"], row["project_id"] or "", row["objective"],
                   row["analysis_json"], row["plan_json"], row["settings_json"], row["schedule_json"] or "")


class Automations(Owned):
    def _row(self, automation_id):
        row = self.conn.execute("SELECT * FROM automations WHERE owner_id=? AND id=?",
                                (self.owner_id, automation_id)).fetchone()
        if not row:
            raise NotFound("Automation not found")
        return row

    def view(self, automation_id):
        row = self._row(automation_id)
        plan = json.loads(row["plan_json"])
        runs = self.conn.execute("""
            SELECT r.id,r.status,r.reason,r.workflow_id,r.created_at,w.status workflow_status
            FROM automation_runs r LEFT JOIN workflows w ON w.owner_id=r.owner_id AND w.id=r.workflow_id
            WHERE r.owner_id=? AND r.automation_id=? ORDER BY r.id DESC LIMIT 10
        """, (self.owner_id, automation_id))
        return {
            **{key: row[key] for key in ("id", "name", "kind", "mode", "objective", "paused_reason", "next_at", "created_at")},
            "enabled": bool(row["enabled"]), "schedule": json.loads(row["schedule_json"]) if row["schedule_json"] else None,
            "url": address(automation_id) if row["kind"] == "webhook" else None,
            "steps": [{"title": task["title"], "assigned_to": task["assigned_to"]} for task in plan["tasks"]],
            "token_budget": json.loads(row["settings_json"])["token_budget"], "runs": [dict(run) for run in runs],
        }

    def list(self):
        return [self.view(row["id"]) for row in self.conn.execute(
            "SELECT id FROM automations WHERE owner_id=? ORDER BY name", (self.owner_id,)).fetchall()]

    def create(self, workflow_id, name, mode, schedule=None):
        """Returns the new id, and the key when another system starts it."""
        source = Workflows(self.conn, self.owner_id).get(workflow_id)
        if source["status"] != "completed":
            raise Conflict("Only a completed workflow can be repeated, so you know what it does")
        if source["analysis"].get("automation"):
            raise Conflict("This workflow was started by an automation. Use the original workflow")
        if self.conn.execute("SELECT count(*) FROM automations WHERE owner_id=?",
                             (self.owner_id,)).fetchone()[0] >= MAX_AUTOMATIONS:
            raise Conflict(f"At most {MAX_AUTOMATIONS} automations can exist")
        if self.conn.execute("SELECT 1 FROM automations WHERE owner_id=? AND name=?", (self.owner_id, name)).fetchone():
            raise Conflict("Another automation already has this name")
        key = None if schedule else "nexhook_" + secrets.token_urlsafe(32)
        row = {
            "id": "AUT-" + uuid.uuid4().hex, "owner_id": self.owner_id, "name": name, "mode": mode,
            "kind": "schedule" if schedule else "webhook", "project_id": source["project_id"],
            "objective": source["objective"],
            "analysis_json": json.dumps(source["analysis"], ensure_ascii=False, separators=(",", ":")),
            "plan_json": planning.plan_json(source["plan"]),
            "settings_json": json.dumps({
                **{key: source[key] for key in ("parallelism", "token_budget", "cost_budget_micros",
                                                "tool_budget", "max_replans")},
                "deadline_seconds": max(60, source["deadline_at"] - source["created_at"])}),
            "schedule_json": json.dumps(schedule, sort_keys=True) if schedule else None,
            "key_sha256": _digest(key) if key else None,
            "next_at": next_time(schedule, time.time()) if schedule else None,
        }
        row["digest"] = _approved(row)
        self.conn.execute(f"INSERT INTO automations({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                          tuple(row.values()))
        return row["id"], key

    def new_key(self, automation_id):
        """The old key stops working at once."""
        if self._row(automation_id)["kind"] != "webhook":
            raise Conflict("Only an automation that another system starts has a key")
        key = "nexhook_" + secrets.token_urlsafe(32)
        self.conn.execute("UPDATE automations SET key_sha256=? WHERE owner_id=? AND id=?",
                          (_digest(key), self.owner_id, automation_id))
        return key

    def pause(self, automation_id, reason=None):
        self._row(automation_id)
        self.conn.execute("UPDATE automations SET enabled=0,next_at=NULL,paused_reason=? WHERE owner_id=? AND id=?",
                          (reason, self.owner_id, automation_id))
        if reason:
            work_updates.add(self.conn, self.owner_id, "automation", automation_id)

    def resume(self, automation_id):
        row = self._row(automation_id)
        self.conn.execute("""
            UPDATE automations SET enabled=1,paused_reason=NULL,next_at=?,resumed_at=unixepoch() WHERE owner_id=? AND id=?
        """, (next_time(json.loads(row["schedule_json"]), time.time()) if row["schedule_json"] else None,
              self.owner_id, automation_id))

    def remove(self, automation_id):
        self._row(automation_id)
        self.conn.execute("DELETE FROM automations WHERE owner_id=? AND id=?", (self.owner_id, automation_id))

    def _open_runs(self, automation_id):
        return self.conn.execute(f"""
            SELECT count(*) FROM automation_runs r LEFT JOIN workflows w ON w.owner_id=r.owner_id AND w.id=r.workflow_id
            WHERE r.owner_id=? AND r.automation_id=? AND (r.status='starting' OR w.status IN ({','.join('?' * len(OPEN))}))
        """, (self.owner_id, automation_id, *OPEN)).fetchone()[0]

    def _keeps_failing(self, row):
        recent = self.conn.execute("""
            SELECT r.status,w.status workflow_status FROM automation_runs r
            LEFT JOIN workflows w ON w.owner_id=r.owner_id AND w.id=r.workflow_id
            WHERE r.owner_id=? AND r.automation_id=? AND r.status<>'skipped' AND r.created_at>=?
            ORDER BY r.id DESC LIMIT ?
        """, (self.owner_id, row["id"], row["resumed_at"], FAILURES_TO_PAUSE)).fetchall()
        return len(recent) == FAILURES_TO_PAUSE and all(
            "failed" in (run["status"], run["workflow_status"]) for run in recent)

    def request(self, automation_id, *, by_hand=False, late=False, event=None, event_key=None):
        """Record one run, to be started next. Returns its id, or None when it is skipped."""
        row = self._row(automation_id)
        if event_key:
            known = self.conn.execute("SELECT id FROM automation_runs WHERE automation_id=? AND event_key=?",
                                      (automation_id, event_key)).fetchone()
            if known:
                return known["id"]
        if not by_hand and self._keeps_failing(row):
            self.pause(automation_id, f"Paused because {FAILURES_TO_PAUSE} runs in a row failed.")
            return None
        reason = None
        if late:
            reason = "NEX AI was not running at this time."
        elif row["kind"] == "schedule" and not by_hand and self._open_runs(automation_id):
            reason = "The previous run is not finished or still waits for your approval."
        file_id = None
        if event is not None:
            file_id = store_file(self.conn, self.owner_id, f"event-{uuid.uuid4().hex[:12]}.json", event)
        run_id = self.conn.execute("""
            INSERT INTO automation_runs(owner_id,automation_id,status,reason,event_key,file_id) VALUES (?,?,?,?,?,?)
        """, (self.owner_id, automation_id, "skipped" if reason else "starting", reason, event_key, file_id)).lastrowid
        self._tidy(automation_id)
        return None if reason else run_id

    def _tidy(self, automation_id):
        finished = f"""SELECT r.id FROM automation_runs r LEFT JOIN workflows w
              ON w.owner_id=r.owner_id AND w.id=r.workflow_id
            WHERE r.automation_id=? AND r.status<>'starting' AND (w.status IS NULL OR w.status NOT IN ({','.join('?' * len(OPEN))}))
            ORDER BY r.id DESC LIMIT -1 OFFSET ?"""
        self.conn.execute(f"""
            DELETE FROM customer_files WHERE owner_id=? AND id IN (
                SELECT file_id FROM automation_runs WHERE file_id IS NOT NULL AND id IN ({finished}))
              AND NOT EXISTS (SELECT 1 FROM knowledge_document_versions v
                              WHERE v.owner_id=customer_files.owner_id AND v.file_id=customer_files.id)
        """, (self.owner_id, automation_id, *OPEN, KEPT_EVENTS))
        self.conn.execute(f"DELETE FROM automation_runs WHERE id IN ({finished})", (automation_id, *OPEN, KEPT_RUNS))

    def start(self, run_id):
        """Turn a recorded run into a workflow. The caller's transaction makes this happen once."""
        run = self.conn.execute("SELECT * FROM automation_runs WHERE owner_id=? AND id=? AND status='starting'",
                                (self.owner_id, run_id)).fetchone()
        if not run:
            return
        row = self._row(run["automation_id"])
        if row["digest"] != _approved(row):
            raise Conflict("This automation does not match what was approved. Create it again")
        if self.conn.execute("SELECT emergency_stop FROM account_controls WHERE owner_id=?",
                             (self.owner_id,)).fetchone()[0]:
            raise Conflict("Execution is stopped by an emergency control")
        settings, analysis = json.loads(row["settings_json"]), json.loads(row["analysis_json"])
        plan = planning.Plan.model_validate(json.loads(row["plan_json"]))
        if run["file_id"]:
            file = self.conn.execute("SELECT id,name FROM customer_files WHERE owner_id=? AND id=?",
                                     (self.owner_id, run["file_id"])).fetchone()
            readers = [agent["name"] for agent in self.conn.execute(
                "SELECT name,specialty FROM agents WHERE owner_id=? ORDER BY name", (self.owner_id,))
                if "file_read" in tools.permissions(agent["specialty"])]
            if not file or not readers:
                raise Conflict("The data of this event is not available any more")
            plan = add_attachment_tasks(plan, [dict(file)], readers, prefix="event")
            analysis["attachments"] = [*analysis.get("attachments", []), dict(file)]
            settings["token_budget"] = min(planning.MAX_WORKFLOW_TOKENS, settings["token_budget"] + 1)
        analysis["automation"] = {"id": row["id"], "name": row["name"]}
        workflows = Workflows(self.conn, self.owner_id)
        plan = planning.validate_plan(self.conn, self.owner_id, {"objective": row["objective"], **settings}, plan)
        workflow_id = workflows.create(row["objective"], analysis, plan, project_id=row["project_id"], **settings)["id"]
        consume_entitlement(self.conn, self.owner_id, "workflows.month", idempotency_key=f"workflow:{workflow_id}")
        if row["mode"] == "run":
            workflows.approve(workflow_id)
            workflows.start(workflow_id)
        else:
            work_updates.add(self.conn, self.owner_id, "workflow", workflow_id)
        self.conn.execute("UPDATE automation_runs SET status='started',workflow_id=? WHERE id=?", (workflow_id, run_id))
        Workforce(self.conn, self.owner_id).record("automation.started", row["id"])


def address(automation_id):
    return os.getenv("NEX_PUBLIC_ORIGIN", "").strip().rstrip("/") + "/hooks/" + automation_id


def launch(db, owner, run_id):
    """Start one recorded run. A refusal is kept as the reason, and nothing half-made remains."""
    try:
        with db.transaction() as conn:
            Automations(conn, owner).start(run_id)
        return
    except HTTPException as exc:
        reason = exc.detail if isinstance(exc.detail, str) else "The plan cannot be used any more."
    except (Conflict, NotFound) as exc:
        reason = str(exc.args[0])
    except sqlite3.OperationalError:
        raise  # The database is busy. The recorded run is started by the next tick.
    except Exception:
        log.exception("Automation run could not start")
        reason = "An internal error prevented this run."
    with db.transaction() as conn:
        conn.execute("UPDATE automation_runs SET status='failed',reason=? WHERE owner_id=? AND id=? AND status='starting'",
                     (reason[:300], owner, run_id))


def tick(db):
    """Record every scheduled run that is due, then start all recorded runs."""
    now = int(time.time())
    with db.read() as conn:
        due = conn.execute(f"""
            SELECT a.id,a.owner_id,a.next_at,a.schedule_json FROM automations a JOIN customers c ON c.id=a.owner_id
            WHERE a.enabled=1 AND a.next_at<=? AND {_ACTIVE} ORDER BY a.next_at LIMIT 50
        """, (now,)).fetchall()
    for row in due:
        try:
            with db.transaction() as conn:
                # The next time is set together with the record of this run, so neither is lost or doubled.
                if conn.execute("UPDATE automations SET next_at=? WHERE id=? AND enabled=1 AND next_at=?", (
                        next_time(json.loads(row["schedule_json"]), now), row["id"], row["next_at"])).rowcount:
                    Automations(conn, row["owner_id"]).request(
                        row["id"], late=now - row["next_at"] > LATE_SECONDS)
        except ValueError:
            with db.transaction() as conn:
                Automations(conn, row["owner_id"]).pause(row["id"], "Paused because its time zone is not available.")
    with db.read() as conn:
        waiting = conn.execute(f"""
            SELECT r.id,r.owner_id FROM automation_runs r JOIN customers c ON c.id=r.owner_id
            WHERE r.status='starting' AND {_ACTIVE} ORDER BY r.id LIMIT 50
        """).fetchall()
    for run in waiting:
        launch(db, run["owner_id"], run["id"])


def receive(db, automation_id, key, event, event_key):
    """A call from another system. Returns the recorded run."""
    with db.transaction() as conn:
        row = conn.execute(f"""
            SELECT a.owner_id,a.key_sha256,a.enabled FROM automations a JOIN customers c ON c.id=a.owner_id
            WHERE a.id=? AND a.kind='webhook' AND {_ACTIVE}
        """, (automation_id,)).fetchone()
        if not hmac.compare_digest(_digest(key), row["key_sha256"] if row else "0" * 64):
            raise HTTPException(401, "Unknown address or key")
        owner, automations = row["owner_id"], Automations(conn, row["owner_id"])
        known = event_key and conn.execute("SELECT 1 FROM automation_runs WHERE automation_id=? AND event_key=?",
                                           (automation_id, event_key)).fetchone()
        if not known and not row["enabled"]:
            raise HTTPException(409, "This automation is paused")
        if not known and automations._open_runs(automation_id) >= MAX_OPEN_EVENTS:
            raise HTTPException(429, "Too many runs are unfinished. Try again later.", headers={"Retry-After": "60"})
        run_id = automations.request(automation_id, event=event, event_key=event_key)
    if run_id is None:
        raise HTTPException(409, "This automation is paused")
    launch(db, owner, run_id)
    with db.read() as conn:
        run = conn.execute("SELECT id,status,reason,workflow_id FROM automation_runs WHERE id=?", (run_id,)).fetchone()
    if run["status"] == "failed":
        raise HTTPException(409, run["reason"])
    return {"run": run["id"], "status": run["status"], "workflow_id": run["workflow_id"]}
