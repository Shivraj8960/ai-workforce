"""Customer-session routes for the persistent workforce."""

import json
import os
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, StringConstraints, model_validator

from accounts import Input
from database.tasks import Tasks
from . import scores
from .store import Workforce
from .workflow_api import router as workflow_router


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Role = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Goal = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]


class Run(Input):
    parallelism: int = Field(default=3, ge=1, le=6)
    project_id: Identifier | None = None


class Settings(Input):
    instructions: str = Field(default="", max_length=4000)
    provider: str | None = Field(default=None, min_length=1, max_length=32)
    timeout_seconds: int = Field(default=90, ge=1, le=300)
    retries: int = Field(default=1, ge=0, le=2)
    role: Role | None = None
    goal: Goal | None = None

    @model_validator(mode="after")
    def check_updates(self):
        if not self.model_fields_set or any(
            getattr(self, key) is None for key in self.model_fields_set & {"role", "goal"}
        ):
            raise ValueError("Specify agent settings")
        return self


class Agent(Settings):
    name: Name = Field(pattern=r"^[A-Za-z][A-Za-z0-9 _-]*$")
    specialty: Literal["researcher", "analyst", "writer", "designer", "executor", "reviewer",
                       "developer", "qa", "project_manager", "marketer", "sales"]
    role: Role
    goal: Goal


class Assignment(Input):
    assigned_to: Name | None = None


class Rating(Input):
    good: bool | None


class Job(Assignment):
    title: Role
    description: str = Field(default="", max_length=16000)
    project_id: Identifier | None = None
    dependencies: list[Identifier] = Field(default_factory=list, max_length=16)
    review: bool = False
    tool: str | None = Field(default=None, min_length=1, max_length=40)
    arguments: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_mode(self):
        if (self.tool and self.review) or (not self.tool and self.arguments):
            raise ValueError("Review is for model work only; arguments require a tool")
        return self


def router(repository, current_customer, database):
    api = APIRouter()
    current = Depends(current_customer)

    @api.get("/workforce/status")
    def status(customer=current):
        with repository(Workforce, customer) as workforce:
            return {
                **workforce.snapshot(),
                "planning_provider_enabled": (
                    os.getenv("NEX_AI_PLAN_WITH_PROVIDER", "").strip().lower() == "true"
                ),
            }

    @api.get("/agents")
    def agents(customer=current):
        with repository(Workforce, customer) as workforce:
            return {"agents": workforce.profiles()}

    @api.get("/workforce/history")
    def history(customer=current):
        with repository(Workforce, customer) as workforce:
            counts = workforce.conn.execute("""
                SELECT count(*) total,count(*) FILTER (WHERE status='completed') completed,
                    count(*) FILTER (WHERE status='failed') failed FROM execution_history WHERE owner_id=?
            """, (workforce.owner_id,)).fetchone()
            entries = workforce.conn.execute("""
                SELECT h.id,h.task_id,t.title,h.agent,h.attempt,h.provider,h.status,h.result,
                    h.failure_analysis,h.recovery,h.created_at
                FROM execution_history h JOIN tasks t ON t.owner_id=h.owner_id AND t.id=h.task_id
                WHERE h.owner_id=? ORDER BY h.id DESC LIMIT 20
            """, (workforce.owner_id,))
            return {**dict(counts), "running": Tasks(workforce.conn, workforce.owner_id).counts()["running"],
                    "history": [dict(row) for row in entries]}

    @api.get("/workforce/memory")
    def memory(customer=current):
        with repository(Workforce, customer) as workforce:
            rows = workforce.conn.execute("""
                SELECT task_id,agent,memory,created_at FROM (
                    SELECT *,row_number() OVER (PARTITION BY agent ORDER BY id DESC) position
                    FROM agent_memory WHERE owner_id=?
                ) WHERE position<=5 ORDER BY id DESC
            """, (workforce.owner_id,))
            names = workforce.conn.execute("SELECT name FROM agents WHERE owner_id=? ORDER BY name",
                                           (workforce.owner_id,))
            return {"agents": [row[0] for row in names], "memories": [dict(row) for row in rows]}

    @api.post("/agents", status_code=201)
    def create_agent(body: Agent, customer=current):
        if body.name.lower() in {"manager", "planner", "queue"}:
            raise HTTPException(409, "Reserved agent name")
        try:
            with repository(Workforce, customer, write=True) as workforce:
                workforce.register(body.name, body.specialty, body.model_dump(exclude={"name", "specialty"}))
                return {"name": body.name}
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Agent already exists") from None

    @api.post("/agents/{name}/configure")
    def configure(name: str, body: Settings, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            workforce.configure(name, body.model_dump(exclude_unset=True))
            return {"name": name}

    @api.post("/agents/{name}/{action}")
    def agent_control(name: str, action: Literal["pause", "resume"], customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            workforce.agent_control(name, action == "pause")
            return {"name": name, "state": workforce.agent(name)["state"]}

    @api.get("/agents/{name}/activity")
    def agent_activity(name: str, customer=current):
        with repository(Workforce, customer) as workforce:
            agent = workforce.agent(name)
            calls = workforce.conn.execute("""
                SELECT task_id,run_id,provider,model,outcome,duration_ms,input_tokens,output_tokens,
                       estimated,execution_mode,route_reason_json,cost_micros,cost_status,
                       cache_hit,retries,created_at FROM agent_calls
                WHERE owner_id=? AND agent=? COLLATE NOCASE ORDER BY id DESC LIMIT 100
            """, (workforce.owner_id, agent["name"]))
            result = []
            for row in calls:
                item = dict(row)
                try:
                    item["route_reason"] = json.loads(item.pop("route_reason_json"))
                except (TypeError, ValueError):
                    item["route_reason"] = {}
                result.append(item)
            return {"calls": result}

    @api.post("/tasks", status_code=201)
    def create_task(body: Job, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            return {"task": workforce.enqueue(body)}

    @api.post("/tasks/{task_id}/assign")
    def assign(task_id: str, body: Assignment, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            return {"task": workforce.assign(task_id, body.assigned_to)}

    @api.get("/tasks/{task_id}/messages")
    def messages(task_id: str, customer=current):
        with repository(Workforce, customer) as workforce:
            task = Tasks(workforce.conn, workforce.owner_id).get(task_id)
            args = json.loads(workforce.conn.execute(
                "SELECT arguments FROM tasks WHERE owner_id=? AND id=?", (workforce.owner_id, task.id)
            ).fetchone()[0])
            args.pop("target_digest", None)
            rows = workforce.conn.execute("""
                SELECT id,run_id,sender,recipient,kind,body,created_at FROM agent_messages
                WHERE owner_id=? AND task_id=? ORDER BY id DESC LIMIT 100
            """, (workforce.owner_id, task.id))
            return {"task": task, "arguments": args, "messages": [dict(r) for r in rows][::-1]}

    @api.get("/workforce/scores")
    def employee_scores(customer=current):
        with repository(Workforce, customer) as workforce:
            return scores.overview(workforce.conn, workforce.owner_id)

    @api.post("/tasks/{task_id}/rating")
    def rate(task_id: str, body: Rating, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            scores.rate(workforce.conn, workforce.owner_id, task_id, body.good)
            return {"task_id": task_id, "good": body.good}

    @api.post("/tasks/{task_id}/{action}")
    def control(task_id: str, action: Literal["pause", "resume", "cancel"], customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            workforce.control(task_id, action)
            return {"task": Tasks(workforce.conn, workforce.owner_id).get(task_id)}

    api.include_router(workflow_router(repository, current_customer, database))
    return api
