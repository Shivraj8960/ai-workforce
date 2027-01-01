"""Customer routes for the steps that the Computer Agent asks for in a workflow."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import StringConstraints

from accounts import Input
from database.repositories import Conflict, NotFound
from database.tasks import Tasks
from . import computer_work
from .store import Workforce
from .workflows import Workflows


class Decision(Input):
    digest: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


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
            Tasks(conn, owner).decide(row["task_id"], decision == "approve", body.digest)
            workforce.record("computer_steps." + ("approved" if decision == "approve" else "rejected"), proposal_id)
            return {"id": proposal_id, "status": "approved" if decision == "approve" else "rejected"}

    return api
