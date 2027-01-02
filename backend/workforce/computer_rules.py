"""What a customer keeps from work on a computer: recordings of steps, and rules about not being asked again.

A recording is only a list of steps. Running it makes a new plan and a new list, and both are approved
like any other. A rule is a standing approval, so it is narrow: for one computer and 30 days, and either
for one exact list that starts by opening a page, or for lists that only look at pages. Lists that send
a form always ask.
"""

import hashlib
import json
import sqlite3
import time
import uuid

from fastapi import HTTPException

from database.repositories import Conflict, NotFound

RULE_SECONDS = 30 * 24 * 3600
MAX_RULES = 50
MAX_RECORDINGS = 100
MAX_RECORDED_STEPS = 40
LOOKING = {"open", "read", "scroll"}


def _packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def steps_digest(steps):
    return hashlib.sha256(_packed(steps).encode()).hexdigest()


def offers(steps, grant):
    """Kinds of rules that could cover this list."""
    found = []
    # The same click does something else on another page, so an exact list must bring its own page.
    if steps[0]["do"] == "open" and not any(step["do"] == "submit" for step in steps):
        found.append("exact")
    # Signed in, even opening a page can change something. An address with a question mark can
    # carry data that a hostile page asked for, so a person looks at it.
    if (not grant.get("sign_ins") and all(step["do"] in LOOKING for step in steps)
            and not any("?" in step.get("url", "") for step in steps)):
        found.append("looking")
    return found


class Rules:
    def __init__(self, conn, owner):
        self.conn, self.owner = conn, owner

    def add(self, kind, proposal, grant):
        """Called together with the approval of a list that the customer has seen."""
        if kind not in offers(proposal["steps"], grant):
            raise HTTPException(422, "These steps always need your approval")
        self.conn.execute("DELETE FROM computer_rules WHERE owner_id=? AND expires_at<=unixepoch()", (self.owner,))
        if self.conn.execute("SELECT count(*) FROM computer_rules WHERE owner_id=?", (self.owner,)).fetchone()[0] >= MAX_RULES:
            raise HTTPException(422, f"You can have at most {MAX_RULES} rules. Delete one first")
        rule_id, now = "RUL-" + uuid.uuid4().hex, int(time.time())
        self.conn.execute("""
            INSERT INTO computer_rules(id,owner_id,device_record_id,kind,label,hosts_json,steps_digest,created_at,expires_at)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (rule_id, self.owner, proposal["device_record_id"], kind, proposal["goal"], json.dumps(grant["hosts"]),
              steps_digest(proposal["steps"]) if kind == "exact" else None, now, now + RULE_SECONDS))
        return rule_id

    def match(self, device_id, steps, grant):
        possible = offers(steps, grant)
        for row in self.conn.execute("""
            SELECT id,kind,hosts_json,steps_digest FROM computer_rules
            WHERE owner_id=? AND device_record_id=? AND expires_at>unixepoch() ORDER BY kind,created_at
        """, (self.owner, device_id)).fetchall():
            # A job that may reach more websites than the customer saw is not covered.
            if row["kind"] not in possible or not set(grant["hosts"]) <= set(json.loads(row["hosts_json"])):
                continue
            if row["kind"] == "looking" or row["steps_digest"] == steps_digest(steps):
                return row["id"]
        return None

    def used(self, rule_id, proposal_id):
        self.conn.execute("UPDATE computer_rules SET uses=uses+1,last_used_at=unixepoch() WHERE owner_id=? AND id=?",
                          (self.owner, rule_id))
        self.conn.execute("UPDATE computer_proposals SET rule_id=? WHERE owner_id=? AND id=?",
                          (rule_id, self.owner, proposal_id))

    def list(self):
        return [{**{key: row[key] for key in ("id", "kind", "label", "device_name", "created_at", "expires_at", "uses",
                                              "last_used_at")}, "hosts": json.loads(row["hosts_json"])}
                for row in self.conn.execute("""
                    SELECT r.*,d.device_name FROM computer_rules r
                      JOIN devices d ON d.owner_id=r.owner_id AND d.id=r.device_record_id AND d.status='active'
                    WHERE r.owner_id=? AND r.expires_at>unixepoch() ORDER BY r.created_at DESC,r.id
                """, (self.owner,))]

    def remove(self, rule_id):
        if not self.conn.execute("DELETE FROM computer_rules WHERE owner_id=? AND id=?", (self.owner, rule_id)).rowcount:
            raise NotFound("Rule not found")


class Recordings:
    def __init__(self, conn, owner):
        self.conn, self.owner = conn, owner

    def add(self, task_id, name):
        """Keep the steps of a task that were really done, in their order."""
        from .computer_work import Grant, Proposals, grant_of
        grant = grant_of(self.conn, self.owner, task_id)
        if not grant:
            raise NotFound("Task not found")
        proposals = Proposals(self.conn, self.owner).of_task(task_id)
        if not proposals or proposals[-1]["status"] in ("waiting", "approved", "running"):
            raise Conflict("Wait until the steps of this task are finished")
        steps = [{key: value for key, value in step.items() if key != "sign_in"}
                 for item in proposals for step, result in zip(item["steps"], item["results"])
                 if result["outcome"] == "done"]
        if not steps:
            raise HTTPException(422, "No step of this task worked, so there is nothing to keep")
        if len(steps) > MAX_RECORDED_STEPS:
            raise HTTPException(422, f"A recording can have at most {MAX_RECORDED_STEPS} steps")
        try:
            Grant.model_validate({**grant, "steps": steps})
        except ValueError:
            raise HTTPException(422, "These steps cannot run again on their own") from None
        if self.conn.execute("SELECT count(*) FROM computer_recordings WHERE owner_id=?",
                             (self.owner,)).fetchone()[0] >= MAX_RECORDINGS:
            raise HTTPException(422, f"You can have at most {MAX_RECORDINGS} recordings. Delete one first")
        recording_id = "REC-" + uuid.uuid4().hex
        try:
            self.conn.execute("""
                INSERT INTO computer_recordings(id,owner_id,name,hosts_json,sign_ins_json,steps_json) VALUES (?,?,?,?,?,?)
            """, (recording_id, self.owner, name, json.dumps(grant["hosts"]), json.dumps(grant.get("sign_ins", [])),
                  _packed(steps)))
        except sqlite3.IntegrityError:
            raise Conflict("You already have a recording with this name") from None
        return recording_id

    def list(self):
        from .computer_work import describe
        result = []
        for row in self.conn.execute("SELECT * FROM computer_recordings WHERE owner_id=? ORDER BY name", (self.owner,)):
            steps = json.loads(row["steps_json"])
            result.append({"id": row["id"], "name": row["name"], "created_at": row["created_at"],
                           "hosts": json.loads(row["hosts_json"]), "sign_ins": json.loads(row["sign_ins_json"]),
                           "steps": [{**step, "text": describe(step)} for step in steps]})
        return result

    def remove(self, recording_id):
        if not self.conn.execute("DELETE FROM computer_recordings WHERE owner_id=? AND id=?",
                                 (self.owner, recording_id)).rowcount:
            raise NotFound("Recording not found")
