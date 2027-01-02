"""Customer routes for the steps that the Computer Agent asks for in a workflow."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import StringConstraints

from accounts import Input
from database.repositories import Conflict, NotFound
from database.tasks import Tasks
from . import computer_work
from .computer_rules import Recordings, Rules
from .store import Workforce
from .workflows import Workflows


class Decision(Input):
    digest: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
    # Only with an approval: do not ask again for a while.
    remember: Literal["exact", "looking"] | None = None


class Recording(Input):
    task_id: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


def router(current_customer, repository, connected):
    api = APIRouter()
    current = Depends(current_customer)

    @api.get("/workforce/computers")
    def computers(customer=current):
        with repository(Workforce, customer) as workforce:
            return {"computers": computer_work.computers(workforce.conn, workforce.owner_id, connected)}

    @api.get("/workflows/{workflow_id}/computer")
    def steps(workflow_id: str, customer=current):
        with repository(Workforce, customer) as workforce:
            Workflows(workforce.conn, workforce.owner_id).get(workflow_id)
            return {"proposals": computer_work.Proposals(workforce.conn, workforce.owner_id).list(workflow_id)}

    @api.post("/computer/steps/{proposal_id}/{decision}")
    def decide(proposal_id: str, decision: Literal["approve", "reject"], body: Decision, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            conn, owner = workforce.conn, workforce.owner_id
            row = conn.execute("""
                SELECT task_id,digest,device_record_id FROM computer_proposals
                WHERE owner_id=? AND id=? AND status='waiting'
            """, (owner, proposal_id)).fetchone()
            if not row:
                if conn.execute("SELECT 1 FROM computer_proposals WHERE owner_id=? AND id=?",
                                (owner, proposal_id)).fetchone():
                    raise Conflict("These steps are not waiting for a decision any more")
                raise NotFound("Steps not found")
            if row["digest"] != body.digest:
                raise Conflict("These are not the steps that were shown")
            if decision == "approve":
                if conn.execute("SELECT 1 FROM account_controls WHERE owner_id=? AND emergency_stop=1",
                                (owner,)).fetchone():
                    raise Conflict("The emergency stop is active")
                if not connected(row["device_record_id"]):
                    raise Conflict("Your computer is not connected. Start the Local Agent on it, then approve")
            if body.remember:
                if decision != "approve":
                    raise HTTPException(422, "Only approved steps can be remembered")
                proposal = next(item for item in computer_work.Proposals(conn, owner).of_task(row["task_id"])
                                if item["id"] == proposal_id)
                rule_id = Rules(conn, owner).add(body.remember, proposal, computer_work.grant_of(conn, owner, row["task_id"]))
                workforce.record("computer_rule.added", rule_id)
            Tasks(conn, owner).decide(row["task_id"], decision == "approve", body.digest)
            workforce.record("computer_steps." + ("approved" if decision == "approve" else "rejected"), proposal_id)
            return {"id": proposal_id, "status": "approved" if decision == "approve" else "rejected"}

    @api.get("/computer/recordings")
    def recordings(customer=current):
        with repository(Workforce, customer) as workforce:
            return {"recordings": Recordings(workforce.conn, workforce.owner_id).list()}

    @api.post("/computer/recordings", status_code=201)
    def record(body: Recording, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            recording_id = Recordings(workforce.conn, workforce.owner_id).add(body.task_id, body.name)
            workforce.record("computer_recording.added", recording_id)
            return {"id": recording_id}

    @api.delete("/computer/recordings/{recording_id}")
    def forget_recording(recording_id: str, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            Recordings(workforce.conn, workforce.owner_id).remove(recording_id)
            workforce.record("computer_recording.removed", recording_id)
            return {"id": recording_id}

    @api.get("/computer/rules")
    def rules(customer=current):
        with repository(Workforce, customer) as workforce:
            return {"rules": Rules(workforce.conn, workforce.owner_id).list()}

    @api.delete("/computer/rules/{rule_id}")
    def forget_rule(rule_id: str, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            Rules(workforce.conn, workforce.owner_id).remove(rule_id)
            workforce.record("computer_rule.removed", rule_id)
            return {"id": rule_id}

    return api
