"""Tenant-scoped workforce projections and transactional transitions."""

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from itertools import islice

from fastapi import HTTPException

import providers
import spending
from agent_executor import AGENT_CONFIG, extract_handoff_context
from database.repositories import Agents, Conflict, History, NotFound, Owned, Projects
from database.tasks import Claim, Tasks
from models import Task
from . import tools


CAPABILITIES = {
    "planner": "planning dependencies sequencing",
    "computer_agent": "observation proposal",
    "researcher": "research sources evidence search verify investigate findings",
    "analyst": "analyze analysis metrics statistics data reason calculate forecast solve",
    "writer": "write draft report documentation content article summarize",
    "designer": "design designer ui ux layout wireframe prototype visual creative",
    "executor": "implement automate automation execute build",
    "developer": "code coding script website webpage app software program bug html javascript python develop",
    "qa": "test tests testing qa acceptance defects regression",
    "project_manager": "project roadmap milestone milestones schedule timeline sprint backlog scope",
    "marketer": "marketing campaign seo advertising advert brand newsletter social promotion",
    "sales": "sales pitch outreach prospect prospects lead leads quotation",
    "reviewer": "review audit validate qa errors critique quality correctness",
}


@dataclass
class Work:
    claim: Claim
    profile: dict
    reviewer: dict | None
    context: str
    arguments: dict
    sources: list = field(default_factory=list)
    external_context_allowed: bool = False


def text_result(raw):
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return str(parsed.get("result", raw))
    except (ValueError, TypeError):
        pass
    return raw or ""


class Workforce(Owned):
    def agent(self, name):
        row = self.conn.execute("""
            SELECT * FROM agent_status WHERE owner_id=? AND name=? COLLATE NOCASE
        """, (self.owner_id, name)).fetchone()
        if not row:
            raise NotFound("Agent not found")
        return dict(row)

    def configure(self, name, changes):
        current = self.agent(name)
        if current["running_task"]:
            raise Conflict("Cannot configure a busy agent")
        if changes.get("provider") and changes["provider"] not in providers.allowed():
            raise HTTPException(403, "Provider is not authorized")
        updated = {**current, **changes}
        self.conn.execute("""
            UPDATE agents SET instructions=?,provider=?,timeout_seconds=?,retries=?,role=?,goal=?
            WHERE owner_id=? AND name=?
        """, (updated["instructions"], updated["provider"], updated["timeout_seconds"], updated["retries"],
              updated["role"], updated["goal"], self.owner_id, name))
        self.record("agent.configured", name)

    def register(self, name, specialty, changes):
        if len(Agents(self.conn, self.owner_id).list()) >= 100:
            raise Conflict("Workspace agent limit reached")
        Agents(self.conn, self.owner_id).create(name, changes["role"], changes["goal"])
        self.conn.execute("UPDATE agents SET specialty=? WHERE owner_id=? AND name=?",
                          (specialty, self.owner_id, name))
        self.configure(name, changes)

    def select(self, title, description, tool=None, assigned_to=None, review=False):
        if assigned_to:
            choices = [self.agent(assigned_to)]
        else:
            choices = [dict(row) for row in self.conn.execute(
                """SELECT * FROM agent_status WHERE owner_id=? AND paused=0
                   AND specialty NOT IN ('planner','computer_agent')""", (self.owner_id,)
            )]
        if tool:
            if tool not in tools.REGISTRY:
                raise HTTPException(403, "Unknown tool")
            choices = [a for a in choices if tool in tools.permissions(a["specialty"])]
            if not choices:
                raise HTTPException(403, "No permitted agent for this tool")
        if review:
            choices = [a for a in choices if a["specialty"] != "reviewer"]
        if not choices:
            raise Conflict("No eligible agent")
        terms = set(re.findall("[a-z]+", (title + " " + description).lower()))

        def rank(agent):
            specialty = agent["specialty"]
            matches = len(terms.intersection(CAPABILITIES[specialty].split()))
            return (-matches, bool(agent["running_task"]), agent["workload"], specialty != "writer", agent["name"])

        return min(choices, key=rank)

    def message(self, task_id, sender, recipient, kind, body, run_id=None):
        self.conn.execute("""
            INSERT INTO agent_messages(owner_id,task_id,run_id,sender,recipient,kind,body)
            VALUES (?,?,?,?,?,?,?)
        """, (self.owner_id, task_id, run_id, sender, recipient, kind, body[:8192]))

    def enqueue(self, body):
        tasks = Tasks(self.conn, self.owner_id)
        if body.project_id is not None:
            Projects(self.conn, self.owner_id).get(body.project_id)
        if len(set(body.dependencies)) != len(body.dependencies):
            raise Conflict("Duplicate dependency")
        for dep in body.dependencies:
            parent = tasks.get(dep)
            if parent.project_id != body.project_id or parent.control == "cancelled":
                raise Conflict("Dependency must be in the same project and not cancelled")
        agent = self.select(body.title, body.description, body.tool, body.assigned_to, body.review)
        approval, args = "not_required", {}
        if body.tool:
            args = tools.prepare(self.conn, self.owner_id, agent["specialty"], body.tool, body.arguments)
            if tools.REGISTRY[body.tool].approval:
                approval = "awaiting_approval"
        task = Task(id="TASK-" + uuid.uuid4().hex, owner_id=self.owner_id, assigned_to=agent["name"],
                    title=body.title, description=body.description, project_id=body.project_id,
                    dependencies=body.dependencies, approval_status=approval, tool=body.tool, review=body.review)
        tasks.create(task, arguments=args, automatic=not body.assigned_to and not body.tool)
        self.message(task.id, "Manager", agent["name"], "assignment", body.title)
        return tasks.get(task.id)

    def assign(self, task_id, name):
        tasks = Tasks(self.conn, self.owner_id)
        task = tasks.get(task_id)
        if task.tool or task.control != "active" or task.approval_status != "not_required":
            raise Conflict("Only active, unrestricted model tasks can be reassigned")
        workflow_id = self.conn.execute(
            "SELECT workflow_id FROM tasks WHERE owner_id=? AND id=?", (self.owner_id, task_id)
        ).fetchone()[0]
        if workflow_id:
            raise Conflict("Workflow task assignments are controlled by the approved plan")
        agent = self.select(task.title, task.description, assigned_to=name, review=task.review)
        task.assigned_to = agent["name"]
        tasks.update(task)
        self.conn.execute("UPDATE tasks SET automatic=? WHERE owner_id=? AND id=?",
                          (not name, self.owner_id, task_id))
        self.message(task.id, "Manager", agent["name"], "assignment", task.title)
        return task

    def control(self, task_id, action):
        row = self.conn.execute("""
            SELECT * FROM workflow_tasks WHERE owner_id=? AND id=?
        """, (self.owner_id, task_id)).fetchone()
        if not row:
            raise NotFound("Task not found")
        valid = {"pause": {"assigned", "waiting", "running"}, "resume": {"paused"},
                 "cancel": {"assigned", "waiting", "running", "paused"}}
        if row["state"] not in valid[action]:
            raise Conflict("Invalid task state transition")
        control = {"cancel": "cancelled", "pause": "paused", "resume": "active"}[action]
        status = "failed" if action == "cancel" else "pending"
        if row["status"] == "running":
            History(self.conn, self.owner_id).append(task_id, {
                "agent": row["assigned_to"], "status": control, "result": "Execution " + control
            }, row["run_id"])
        self.conn.execute("""
            UPDATE tasks SET control=?,status=?,run_id=NULL,phase='',progress=0,started_at=NULL,
                lease_until=NULL,heartbeat_at=NULL,reserved_tokens=0,reserved_cost_micros=0,
                approval_status=CASE WHEN approval_status='approved' THEN 'awaiting_approval'
                    ELSE approval_status END
            WHERE owner_id=? AND id=?
        """, (control, status, self.owner_id, task_id))
        workflow_id = row["workflow_id"]
        if workflow_id:
            queue_state = "cancelled" if action == "cancel" else "pending"
            self.conn.execute("""
                UPDATE workflow_queue SET state=?,available_at=unixepoch(),lease_token=NULL,lease_until=NULL,
                    heartbeat_at=NULL,updated_at=unixepoch() WHERE owner_id=? AND task_id=?
            """, (queue_state, self.owner_id, task_id))
            from .workflows import Workflows
            workflows = Workflows(self.conn, self.owner_id)
            workflows.event(workflow_id, "task." + action, {"task_id": task_id}, task_id)
            if action == "cancel":
                workflows.reconcile(workflow_id, task_id)
        self.record("task." + action, task_id)
        self.message(task_id, "Manager", row["assigned_to"] or "Queue", "control", action, row["run_id"])

    def agent_control(self, name, pause):
        agent = self.agent(name)
        if bool(agent["paused"]) == pause:
            raise Conflict("Invalid agent state transition")
        if pause and agent["running_task"]:
            self.control(agent["running_task"], "pause")
        self.conn.execute("UPDATE agents SET paused=? WHERE owner_id=? AND name=?", (pause, self.owner_id, name))
        self.record("agent.paused" if pause else "agent.resumed", name)

    def start(self, task_id):
        tasks = Tasks(self.conn, self.owner_id)
        task = tasks.get(task_id)
        stored = self.conn.execute("""
            SELECT workflow_id,deadline_at,token_budget,tokens_used,reserved_tokens,tool_invocations,
                   completion_criteria,deliverable_spec
            FROM tasks WHERE owner_id=? AND id=?
        """, (self.owner_id, task_id)).fetchone()
        controls = self.conn.execute("""
            SELECT c.emergency_stop,coalesce(p.emergency_stop,0) project_stop
            FROM account_controls c LEFT JOIN projects p
              ON p.owner_id=c.owner_id AND p.id=?
            WHERE c.owner_id=?
        """, (task.project_id, self.owner_id)).fetchone()
        if not controls or controls["emergency_stop"] or controls["project_stop"]:
            raise Conflict("Execution is stopped by an emergency control")
        if stored["deadline_at"] is not None and stored["deadline_at"] <= time.time():
            raise Conflict("Task deadline has expired")
        if stored["workflow_id"]:
            workflow = self.conn.execute("""
                SELECT status,deadline_at,tokens_used,token_budget,tool_calls,tool_budget
                FROM workflows WHERE owner_id=? AND id=?
            """, (self.owner_id, stored["workflow_id"])).fetchone()
            queue = self.conn.execute("""
                SELECT state,available_at FROM workflow_queue WHERE owner_id=? AND task_id=?
            """, (self.owner_id, task_id)).fetchone()
            if (not workflow or workflow["status"] not in ("queued", "running") or not queue
                    or queue["state"] != "pending" or queue["available_at"] > time.time()):
                raise Conflict("Workflow task is not queued for execution")
            if workflow["deadline_at"] <= time.time():
                raise Conflict("Workflow deadline has expired")
            workflow_reserved = self.conn.execute("""
                SELECT coalesce(sum(reserved_tokens),0) FROM tasks
                WHERE owner_id=? AND workflow_id=?
            """, (self.owner_id, stored["workflow_id"])).fetchone()[0]
            if (workflow["tokens_used"] + workflow_reserved >= workflow["token_budget"]
                    or stored["tokens_used"] + stored["reserved_tokens"] >= stored["token_budget"]):
                raise Conflict("Workflow token budget exhausted")
            if task.tool:
                if workflow["tool_calls"] >= workflow["tool_budget"]:
                    raise Conflict("Workflow tool budget exhausted")
                if not self.conn.execute("""
                    UPDATE workflows SET tool_calls=tool_calls+1,updated_at=unixepoch()
                    WHERE owner_id=? AND id=? AND tool_calls<tool_budget
                """, (self.owner_id, stored["workflow_id"])).rowcount:
                    raise Conflict("Workflow tool budget exhausted")
        if not task.assigned_to and task.approval_status == "not_required":
            task = self.assign(task_id, None)
        elif task.status == "pending" and self.conn.execute(
            "SELECT 1 FROM tasks WHERE owner_id=? AND id=? AND automatic=1 AND control='active'",
            (self.owner_id, task_id)
        ).fetchone():
            # An automatic assignment may move to an equivalent free specialist.
            # Explicit assignments and immutable tool requests never move.
            assigned = self.agent(task.assigned_to)
            if assigned["paused"] or assigned["running_task"]:
                alternate = self.conn.execute("""
                    SELECT name FROM agent_status WHERE owner_id=? AND specialty=?
                    AND paused=0 AND running_task IS NULL ORDER BY workload,name LIMIT 1
                """, (self.owner_id, assigned["specialty"])).fetchone()
                if alternate:
                    task.assigned_to = alternate["name"]
                    tasks.update(task)
                    self.message(task_id, "Manager", task.assigned_to, "assignment", "Rebalanced: " + task.title)
        if stored["workflow_id"]:
            criteria = json.loads(stored["completion_criteria"])
            if criteria:
                task.description += "\n\nCompletion criteria:\n- " + "\n- ".join(criteria)
            deliverables = json.loads(stored["deliverable_spec"])
            if deliverables:
                output_spec = [
                    f"{item['name']} ({item['format']}): " + "; ".join(item.get("criteria", []))
                    for item in deliverables
                ]
                task.description += "\n\nRequired deliverables and QA criteria:\n- " + "\n- ".join(output_spec)
        claim = tasks.claim(task_id)
        agent = self.agent(task.assigned_to)
        reviewer = self.agent("Reviewer") if task.review else None
        args = {}
        if task.tool:
            if task.review:
                raise Conflict("Tool execution cannot enter a correction loop")
            raw = self.conn.execute("SELECT arguments FROM tasks WHERE owner_id=? AND id=?",
                                    (self.owner_id, task_id)).fetchone()[0]
            args = tools.prepare(self.conn, self.owner_id, agent["specialty"], task.tool,
                                 json.loads(raw), replay=True)
            if tools.REGISTRY[task.tool].approval and task.approval_status != "approved":
                raise Conflict("Tool approval required")
        context = []
        external_context_allowed = self.conn.execute("""
            SELECT external_context_allowed FROM knowledge_settings WHERE owner_id=?
        """, (self.owner_id,)).fetchone()
        external_context_allowed = bool(
            external_context_allowed and external_context_allowed["external_context_allowed"]
        )
        from knowledge import _llm_is_local
        local_provider = _llm_is_local(agent)
        include_private_context = local_provider or external_context_allowed
        if task.project_id:
            project = Projects(self.conn, self.owner_id).get(task.project_id)
            if include_private_context:
                context.append({"project": project["name"], "goal": project["goal"][:4000]})
                recent = self.conn.execute("""
                    SELECT id,assigned_to,result FROM tasks
                    WHERE owner_id=? AND project_id=? AND status='completed'
                    ORDER BY started_at DESC,rowid DESC LIMIT 4
                """, (self.owner_id, task.project_id))
                for row in recent:
                    if row["id"] not in task.dependencies:
                        context.append({"task": row["id"], "agent": row["assigned_to"],
                                        "summary": extract_handoff_context(text_result(row["result"]))[:1200]})
        for dep in claim.dependencies:
            if not include_private_context:
                continue
            handoff = extract_handoff_context(text_result(dep.result))
            if len(handoff) > 4000:
                handoff = handoff[:4000] + (
                    f"\n[{dep.title}. The file continues. Use read_attachment for the rest.]" if dep.tool == "file_read" else "")
            try:
                evidence = json.loads(dep.result).get("source_validation")
            except (ValueError, TypeError, AttributeError):
                evidence = None
            if evidence:
                handoff += "\nSource accessibility, not factual verification: " + json.dumps(evidence)[:1500]
            self.message(task_id, dep.assigned_to or "Queue", agent["name"], "handoff",
                         f"{dep.id}: {handoff}", claim.run_id)
            context.append({"dependency": dep.id, "from": dep.assigned_to, "handoff": handoff})
        if include_private_context:
            from knowledge import about, without_file_names
            from .planning import topic

            memory = self.conn.execute("""
                SELECT m.task_id,m.memory,t.title,t.description FROM agent_memory m
                JOIN tasks t ON t.id=m.task_id AND t.owner_id=m.owner_id
                WHERE m.owner_id=? AND m.agent=? AND t.project_id IS ?
                ORDER BY m.id DESC LIMIT 50
            """, (self.owner_id, agent["name"], task.project_id))
            wanted = topic(task.title, task.description)
            related = (row for row in memory if about(
                wanted, topic(row["title"], row["description"]) + "\n" + row["memory"]))
            context.extend({"memory": without_file_names(row["memory"])[:800], "task": row["task_id"]} for row in islice(related, 5))
        shared = json.dumps(context, ensure_ascii=False)[:30000] if context else ""
        if shared:
            self.message(task_id, "Manager", agent["name"], "context", shared, claim.run_id)
        return Work(claim, agent, reviewer, shared, args, [], external_context_allowed)

    def call(self, agent, info, claim=None):
        execution_mode = info.get("execution_mode", "auto")
        if execution_mode not in {
            "auto", "best_quality", "fast", "low_cost", "free_tier", "local_only", "manual",
        }:
            execution_mode = "auto"
        route_reason = info.get("route_reason")
        if not isinstance(route_reason, dict):
            route_reason = {}
        route_json = json.dumps(route_reason, separators=(",", ":"), sort_keys=True)
        if len(route_json) > 8192:
            route_json = "{}"
        cost = info.get("cost_micros")
        if type(cost) is not int or cost < 0:
            cost = None
        cost_status = info.get("cost_status")
        if cost_status not in {"unknown", "configured_estimate", "provider_reported"}:
            cost_status = "unknown"
        cache_hit = int(info.get("cache_hit") is True)
        retries = info.get("retries", 0)
        if type(retries) is not int or not 0 <= retries <= 2:
            retries = 0
        call = self.conn.execute("""
            INSERT INTO agent_calls(owner_id,task_id,run_id,agent,provider,model,outcome,duration_ms,
                                    input_tokens,output_tokens,estimated,execution_mode,route_reason_json,
                                    cost_micros,cost_status,cache_hit,retries)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (self.owner_id, claim.task.id if claim else None, claim.run_id if claim else None,
              agent, info.get("provider"), info.get("model"), info["outcome"], info["duration_ms"],
              info.get("input_tokens", 0), info.get("output_tokens", 0), info.get("estimated", False),
              execution_mode, route_json, cost, cost_status, cache_hit, retries))
        from billing import record_usage

        record_usage(
            self.conn, self.owner_id,
            idempotency_key=f"agent-call:{call.lastrowid}",
            category="ai_model_call",
            quantity=info.get("input_tokens", 0) + info.get("output_tokens", 0),
            unit="tokens",
            cost_micros=cost,
            details={"provider": info.get("provider"), "model": info.get("model")},
        )
        provider = info.get("provider")
        if provider not in providers.names():
            return
        from model_gateway import record_provider_health

        record_provider_health(
            self.conn, self.owner_id, provider, info.get("outcome", "unknown")
        )

    def settle_budget(self, claim, reservation, observations):
        """Replace a pre-call reservation with measured or conservative usage."""
        if not claim or not reservation:
            return
        spending.settle(self.conn, reservation.get("spending"), observations)
        refused = bool(observations) and all(map(spending.free, observations))
        observations = [item for item in observations if not spending.free(item)]
        reported = all(
            type(item.get("input_tokens")) is int and type(item.get("output_tokens")) is int
            for item in observations
        )
        input_tokens = sum(item.get("input_tokens", 0) for item in observations)
        output_tokens = sum(item.get("output_tokens", 0) for item in observations)
        tokens = input_tokens + output_tokens
        estimated = not reported or any(item.get("estimated") for item in observations)
        if estimated:
            tokens = max(tokens, reservation["tokens"])

        completed = [item for item in observations if item.get("outcome") == "completed"]
        known_costs = [
            item["cost_micros"] for item in completed
            if type(item.get("cost_micros")) is int and item["cost_micros"] >= 0
        ]
        cost_is_known = (
            bool(completed) and len(known_costs) == len(completed) and not estimated
            and all(
                item.get("outcome") == "completed"
                and item.get("retries", 0) == 0
                for item in observations
            )
        )
        cost = sum(known_costs) if cost_is_known else reservation["cost_micros"]
        if refused:  # Otherwise waiting for a busy provider would use up the budget.
            tokens = cost = 0

        changed = self.conn.execute("""
            UPDATE tasks SET tokens_used=tokens_used+?,
                cost_used_micros=cost_used_micros+?,
                reserved_tokens=reserved_tokens-?,
                reserved_cost_micros=reserved_cost_micros-?
            WHERE owner_id=? AND id=? AND run_id=? AND status='running'
              AND reserved_tokens>=? AND reserved_cost_micros>=?
        """, (tokens, cost, reservation["tokens"], reservation["cost_micros"],
              self.owner_id, claim.task.id, claim.run_id,
              reservation["tokens"], reservation["cost_micros"])).rowcount
        if changed != 1:
            raise Conflict("Execution budget reservation was lost")
        if reservation["workflow_id"]:
            self.conn.execute("""
                UPDATE workflows SET tokens_used=tokens_used+?,
                    cost_used_micros=cost_used_micros+?,updated_at=unixepoch()
                WHERE owner_id=? AND id=?
            """, (tokens, cost, self.owner_id, reservation["workflow_id"]))

    def profiles(self):
        metrics = {r["agent"].lower(): dict(r) for r in self.conn.execute("""
            SELECT agent,count(*) calls,sum(outcome='completed') successful,
                sum(input_tokens) input_tokens,sum(output_tokens) output_tokens,
                sum(estimated) estimated_calls,round(avg(duration_ms)) avg_ms
            FROM agent_calls WHERE owner_id=? GROUP BY agent COLLATE NOCASE
        """, (self.owner_id,))}
        profiles = []
        for row in self.conn.execute("SELECT * FROM agent_status WHERE owner_id=? ORDER BY name", (self.owner_id,)):
            agent = dict(row)
            del agent["owner_id"]
            specialty = agent["specialty"]
            stats = metrics.get(agent["name"].lower(), {})
            stats.pop("agent", None)
            profiles.append({
                **agent, "available": not agent["paused"] and agent["running_task"] is None,
                "capabilities": CAPABILITIES[specialty].split(),
                "base_instructions": AGENT_CONFIG[specialty]["instruction"],
                "permissions": tools.permissions(specialty),
                "metrics": {"calls": 0, "successful": 0, "input_tokens": 0, "output_tokens": 0,
                            "estimated_calls": 0, "avg_ms": 0, **stats},
            })
        return profiles

    def snapshot(self):
        rows = self.conn.execute("""
            SELECT id,title,project_id,assigned_to,state,phase,progress,dependencies,
                effective_approval AS approval_status,review,tool,started_at,
                CASE WHEN state='failed' THEN result END AS problem,
                (SELECT good FROM task_ratings r WHERE r.owner_id=w.owner_id AND r.task_id=w.id) AS good
            FROM workflow_tasks w WHERE owner_id=? ORDER BY queue_position
        """, (self.owner_id,))
        tasks = [dict(row, dependencies=json.loads(row["dependencies"]),
                      problem=text_result(row["problem"])[:600] or None) for row in rows]
        agents = self.profiles()
        completed = sum(t["state"] == "completed" for t in tasks)
        controls = self.conn.execute(
            "SELECT emergency_stop FROM account_controls WHERE owner_id=?", (self.owner_id,)
        ).fetchone()
        project_stops = [
            dict(row) for row in self.conn.execute("""
                SELECT id,name,emergency_stop FROM projects
                WHERE owner_id=? AND emergency_stop=1 ORDER BY name
            """, (self.owner_id,))
        ]
        return {"agents": agents, "tasks": tasks, "providers": providers.allowed(),
                "controls": {"emergency_stop": bool(controls["emergency_stop"]) if controls else False,
                             "stopped_projects": project_stops},
                "tools": {k: {"approval": v.approval, "fields": list(v.inputs.model_fields)}
                          for k, v in tools.REGISTRY.items()},
                "statistics": {"total": len(tasks), "completed": completed,
                               "running": sum(t["state"] == "running" for t in tasks),
                               "failed": sum(t["state"] == "failed" for t in tasks),
                               "available": sum(a["available"] for a in agents),
                               "progress": round(100*completed/len(tasks)) if tasks else 0}}
