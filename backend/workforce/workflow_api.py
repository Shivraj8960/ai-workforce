"""Authenticated customer routes for reviewed autonomous workflows."""

import asyncio
import hashlib
import json
import time
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import Field

import accounts
from accounts import Input
from database import identity
from . import planning
from .store import Workforce
from .workflows import Workflows


class Clarification(Input):
    objective: str = Field(min_length=1, max_length=8000)


class Emergency(Input):
    active: bool


def router(repository, current_customer):
    api = APIRouter()
    current = Depends(current_customer)

    @api.post("/workflows/analyze", status_code=201)
    def analyze(body: planning.Objective, customer=current):
        analysis = planning.analyze_objective(body.objective)
        with repository(Workforce, customer) as workforce:
            names = [r["name"] for r in workforce.conn.execute(
                "SELECT name FROM agents WHERE owner_id=? ORDER BY name", (workforce.owner_id,)
            )]
        plan = planning.generate_plan(body.objective, analysis, names)
        with repository(Workforce, customer, write=True) as workforce:
            planning.validate_plan(
                workforce.conn, workforce.owner_id,
                {"objective": body.objective, "token_budget": body.token_budget}, plan,
            )
            workflow = Workflows(workforce.conn, workforce.owner_id).create(
                body.objective, analysis, plan, project_id=body.project_id,
                parallelism=body.parallelism, token_budget=body.token_budget,
                cost_budget_micros=body.cost_budget_micros, tool_budget=body.tool_budget,
                max_replans=body.max_replans, deadline_seconds=body.deadline_seconds,
            )
            return {"workflow": workflow}

    @api.get("/workflows")
    def workflows(customer=current):
        with repository(Workforce, customer) as workforce:
            return {"workflows": Workflows(workforce.conn, workforce.owner_id).list()}

    @api.get("/workflows/{workflow_id}")
    def get_workflow(workflow_id: str, customer=current):
        with repository(Workforce, customer) as workforce:
            return {"workflow": Workflows(workforce.conn, workforce.owner_id).get(workflow_id)}

    @api.put("/workflows/{workflow_id}/objective")
    def clarify(workflow_id: str, body: Clarification, customer=current):
        analysis = planning.analyze_objective(body.objective)
        with repository(Workforce, customer) as workforce:
            names = [r["name"] for r in workforce.conn.execute(
                "SELECT name FROM agents WHERE owner_id=? ORDER BY name", (workforce.owner_id,)
            )]
        plan = planning.generate_plan(body.objective, analysis, names)
        with repository(Workforce, customer, write=True) as workforce:
            old = Workflows(workforce.conn, workforce.owner_id).get(workflow_id)
            planning.validate_plan(
                workforce.conn, workforce.owner_id,
                {**old, "objective": body.objective}, plan,
            )
            return {"workflow": Workflows(workforce.conn, workforce.owner_id).update_objective(
                workflow_id, body.objective, analysis, plan
            )}

    @api.put("/workflows/{workflow_id}/plan")
    def edit_plan(workflow_id: str, body: planning.Plan, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            workflow = Workflows(workforce.conn, workforce.owner_id)
            return {"workflow": workflow.update_plan(workflow_id, body)}

    @api.post("/workflows/{workflow_id}/approve")
    def approve_plan(workflow_id: str, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            return {"workflow": Workflows(workforce.conn, workforce.owner_id).approve(workflow_id)}

    @api.post("/workflows/{workflow_id}/start")
    def start_workflow(workflow_id: str, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            return {"workflow": Workflows(workforce.conn, workforce.owner_id).start(workflow_id)}

    @api.post("/workflows/{workflow_id}/replan")
    def replan(workflow_id: str, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            return {"workflow": Workflows(workforce.conn, workforce.owner_id).request_replan(workflow_id)}

    @api.post("/workflows/{workflow_id}/{action}")
    def control(workflow_id: str, action: Literal["pause", "resume", "cancel"], customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            return {"workflow": Workflows(workforce.conn, workforce.owner_id).control(workflow_id, action)}

    @api.get("/workflows/{workflow_id}/deliverables")
    def deliverables(workflow_id: str, customer=current):
        with repository(Workforce, customer) as workforce:
            Workflows(workforce.conn, workforce.owner_id).get(workflow_id)
            rows = workforce.conn.execute("""
                SELECT d.id,d.task_id,d.agent,d.format,d.content_type,d.size,d.sha256,
                    d.criteria_json,d.qa_json,d.accepted,d.created_at,d.file_id,f.name
                FROM workflow_deliverables d JOIN customer_files f
                  ON f.owner_id=d.owner_id AND f.id=d.file_id
                WHERE d.owner_id=? AND d.workflow_id=?
                ORDER BY d.created_at,d.id
            """, (workforce.owner_id, workflow_id))
            result = []
            for row in rows:
                item = dict(row)
                item["criteria"] = json.loads(item.pop("criteria_json"))
                item["qa"] = json.loads(item.pop("qa_json"))
                item["download"] = f"/workflows/{workflow_id}/deliverables/{item['id']}"
                item.pop("file_id", None)
                result.append(item)
            return {"deliverables": result}

    @api.get("/workflows/{workflow_id}/deliverables/{deliverable_id}")
    def download_deliverable(workflow_id: str, deliverable_id: str, customer=current):
        with repository(Workforce, customer) as workforce:
            conn = workforce.conn
            row = conn.execute("""
                SELECT d.file_id,d.sha256,d.size,f.name,f.content
                FROM workflow_deliverables d JOIN customer_files f
                  ON f.owner_id=d.owner_id AND f.id=d.file_id
                WHERE d.owner_id=? AND d.workflow_id=? AND d.id=?
            """, (customer["id"], workflow_id, deliverable_id)).fetchone()
        if not row:
            raise HTTPException(404, "Deliverable not found")
        if (hashlib.sha256(row["content"]).hexdigest() != row["sha256"]
                or len(row["content"]) != row["size"]):
            raise HTTPException(500, "Deliverable integrity check failed")
        return Response(row["content"], media_type="application/octet-stream",
                        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(row["name"], safe=""),
                                 "Cache-Control": "no-store"})

    @api.get("/workflows/{workflow_id}/events")
    def recent_events(workflow_id: str, after: int = Query(default=0, ge=0), customer=current):
        with repository(Workforce, customer) as workforce:
            events = Workflows(workforce.conn, workforce.owner_id).events_since(
                workflow_id, after, 100
            )
            return {"events": events, "last_event_id": events[-1]["id"] if events else after}

    @api.get("/workflows/{workflow_id}/events/after/{event_id}")
    def recent_events_path(workflow_id: str, event_id: int, customer=current):
        with repository(Workforce, customer) as workforce:
            events = Workflows(workforce.conn, workforce.owner_id).events_since(
                workflow_id, event_id, 100
            )
            return {"events": events, "last_event_id": events[-1]["id"] if events else event_id}

    @api.get("/workflows/{workflow_id}/events/stream")
    async def stream_events(workflow_id: str, request: Request, after: int = Query(default=0, ge=0),
                            customer=current):
        raw_id = request.headers.get("last-event-id")
        if raw_id:
            if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 18:
                raise HTTPException(400, "Invalid event cursor")
            after = max(after, int(raw_id))
        with repository(Workforce, customer) as workforce:
            conn = workforce.conn
            if not conn.execute(
                "SELECT 1 FROM workflows WHERE owner_id=? AND id=?", (customer["id"], workflow_id)
            ).fetchone():
                raise HTTPException(404, "Workflow not found")

        async def events():
            cursor = after
            deadline = time.monotonic() + 3600
            while time.monotonic() < deadline:
                if await request.is_disconnected():
                    return
                try:
                    with repository(Workforce, customer) as workforce:
                        conn = workforce.conn
                        if not identity.revalidate(conn, customer):
                            return
                        rows = conn.execute("""
                            SELECT id,task_id,kind,payload,created_at FROM workflow_events
                            WHERE owner_id=? AND workflow_id=? AND id>? ORDER BY id LIMIT 100
                        """, (customer["id"], workflow_id, cursor)).fetchall()
                        state = conn.execute(
                            "SELECT status FROM workflows WHERE owner_id=? AND id=?",
                            (customer["id"], workflow_id),
                        ).fetchone()
                except HTTPException:
                    return
                for row in rows:
                    cursor = row["id"]
                    data = {
                        "workflow_id": workflow_id, "task_id": row["task_id"],
                        "kind": row["kind"], "payload": json.loads(row["payload"]),
                        "created_at": row["created_at"],
                    }
                    yield f"id: {cursor}\nevent: {row['kind']}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
                if state and state["status"] in ("completed", "failed", "cancelled", "stopped") and not rows:
                    return
                if not rows:
                    yield ": keepalive\n\n"
                    await asyncio.sleep(1)

        return StreamingResponse(events(), media_type="text/event-stream", headers={
            "Cache-Control": "no-store", "X-Accel-Buffering": "no",
        })

    @api.get("/workforce/approvals")
    def approvals(customer=current):
        with repository(Workforce, customer) as workforce:
            plans = workforce.conn.execute("""
                SELECT id,objective,status,updated_at FROM workflows
                WHERE owner_id=? AND status IN ('draft','needs_clarification')
                ORDER BY updated_at DESC LIMIT 50
            """, (workforce.owner_id,))
            tasks = workforce.conn.execute("""
                SELECT id,title,tool,approval_status,arguments,project_id
                FROM tasks WHERE owner_id=? AND approval_status='awaiting_approval'
                ORDER BY rowid DESC LIMIT 50
            """, (workforce.owner_id,))
            result = [dict(r, kind="plan") for r in plans]
            for row in tasks:
                item = dict(row, kind="tool")
                item["arguments"] = json.loads(item["arguments"])
                item["arguments"].pop("target_digest", None)
                result.append(item)
            return {"approvals": result}

    @api.post("/workforce/emergency-stop")
    def account_emergency(body: Emergency, customer=current):
        if not body.active:
            accounts.require_admin(customer)
        with repository(Workforce, customer, write=True) as workforce:
            result = Workflows(workforce.conn, workforce.owner_id).emergency_stop(active=body.active)
            workforce.record("workforce.emergency_stop" if body.active else "workforce.emergency_release",
                             workforce.owner_id)
            return result

    @api.post("/projects/{project_id}/emergency-stop")
    def project_emergency(project_id: str, body: Emergency, customer=current):
        if not body.active:
            accounts.require_admin(customer)
        with repository(Workforce, customer, write=True) as workforce:
            result = Workflows(workforce.conn, workforce.owner_id).emergency_stop(
                project_id=project_id, active=body.active
            )
            workforce.record("project.emergency_stop" if body.active else "project.emergency_release",
                             project_id)
            return result

    return api
