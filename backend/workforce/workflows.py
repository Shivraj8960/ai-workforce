"""Tenant-owned durable plans, queue controls, events, and execution budgets."""

import hashlib
import json
import time
import uuid
from graphlib import TopologicalSorter

from fastapi import HTTPException

import work_updates
from database.repositories import Conflict, History, NotFound, Owned
from database.tasks import Tasks
from models import Task
from . import planning, tools


PRIORITY = {"low": 0, "medium": 10, "high": 20, "urgent": 30}
MIN_TASK_TOKENS = 512  # Below this not even one short call fits.
ACTIVE_WORKFLOWS = ("approved", "queued", "running", "paused")
TERMINAL_WORKFLOWS = ("completed", "failed", "cancelled", "stopped")


def plan_digest(owner, workflow_id, version, plan_json):
    return hashlib.sha256(
        f"{owner}\0{workflow_id}\0{version}\0{plan_json}".encode("utf-8")
    ).hexdigest()


class Workflows(Owned):
    def event(self, workflow_id, kind, payload=None, task_id=None):
        public = json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(public) > 4000:
            raise ValueError("Workflow event payload exceeds limit")
        self.conn.execute("""
            INSERT INTO workflow_events(owner_id,workflow_id,task_id,kind,payload)
            VALUES (?,?,?,?,?)
        """, (self.owner_id, workflow_id, task_id, kind, public))

    def _row(self, workflow_id):
        row = self.conn.execute(
            "SELECT * FROM workflows WHERE owner_id=? AND id=?", (self.owner_id, workflow_id)
        ).fetchone()
        if row is None:
            raise NotFound("Workflow not found")
        value = dict(row)
        value["analysis"] = json.loads(value.pop("analysis_json"))
        value["plan"] = json.loads(value.pop("plan_json"))
        counts = self.conn.execute("""
            SELECT count(*) total,count(*) FILTER (WHERE status='completed') completed,
                   count(*) FILTER (WHERE status='failed') failed,
                   count(*) FILTER (WHERE status='running') running,
                   count(*) FILTER (WHERE status='pending') pending
            FROM tasks WHERE owner_id=? AND workflow_id=?
        """, (self.owner_id, workflow_id)).fetchone()
        value["progress"] = round(100 * counts["completed"] / counts["total"]) if counts["total"] else 0
        value["task_counts"] = dict(counts)
        value["approval_required"] = value["status"] in ("draft", "needs_clarification")
        value["approval_expired"] = (
            value["status"] == "approved"
            and (not value["approved_until"] or value["approved_until"] <= int(time.time()))
        )
        return value

    def create(self, objective, analysis, plan, *, project_id=None, parallelism=2,
               token_budget=50000, cost_budget_micros=None, tool_budget=20,
               max_replans=2, deadline_seconds=86400):
        if plan.estimated_seconds > deadline_seconds:
            raise HTTPException(422, "Plan exceeds the workflow deadline")
        active = self.conn.execute("""
            SELECT count(*) FROM workflows WHERE owner_id=?
              AND status IN ('approved','queued','running','paused')
        """, (self.owner_id,)).fetchone()[0]
        total = self.conn.execute(
            "SELECT count(*) FROM workflows WHERE owner_id=?", (self.owner_id,)
        ).fetchone()[0]
        if active >= 20 or total >= 2000:
            raise Conflict("Workspace workflow limit reached")
        if project_id is not None and not self.conn.execute(
            "SELECT 1 FROM projects WHERE owner_id=? AND id=?", (self.owner_id, project_id)
        ).fetchone():
            raise NotFound("Project not found")
        candidate = planning.Plan.model_validate(plan)
        plan_text = planning.plan_json(candidate)
        workflow_id = "WF-" + uuid.uuid4().hex
        deadline = int(time.time()) + deadline_seconds
        missing = analysis.get("missing_information") or []
        status = "needs_clarification" if missing else "draft"
        self.conn.execute("""
            INSERT INTO workflows(id,owner_id,project_id,objective,status,analysis_json,plan_json,
                parallelism,token_budget,cost_budget_micros,tool_budget,max_replans,deadline_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (workflow_id, self.owner_id, project_id, objective, status,
              json.dumps(analysis, ensure_ascii=False, separators=(",", ":")), plan_text,
              parallelism, token_budget, cost_budget_micros, tool_budget, max_replans, deadline))
        self.event(workflow_id, "plan.generated", {
            "status": status, "task_count": len(candidate.tasks),
            "complexity": analysis["complexity"], "estimated_tokens": candidate.estimated_tokens,
        })
        return self._row(workflow_id)

    def list(self, limit=50):
        rows = self.conn.execute("""
            SELECT id FROM workflows WHERE owner_id=? ORDER BY created_at DESC,id DESC LIMIT ?
        """, (self.owner_id, max(1, min(100, limit))))
        return [self._row(row["id"]) for row in rows]

    def get(self, workflow_id):
        return self._row(workflow_id)

    def update_objective(self, workflow_id, objective, analysis, plan):
        row = self._row(workflow_id)
        if row["status"] not in ("draft", "needs_clarification"):
            raise Conflict("Only a draft workflow can be clarified")
        if self.conn.execute(
            "SELECT 1 FROM tasks WHERE owner_id=? AND workflow_id=? LIMIT 1",
            (self.owner_id, workflow_id),
        ).fetchone():
            raise Conflict("After execution begins, clarify the existing plan without replacing its scope")
        candidate = planning.Plan.model_validate(plan)
        status = "needs_clarification" if analysis.get("missing_information") else "draft"
        text = planning.plan_json(candidate)
        self.conn.execute("""
            UPDATE workflows SET objective=?,analysis_json=?,plan_json=?,status=?,version=version+1,
                approved_digest=NULL,approved_until=NULL,updated_at=unixepoch()
            WHERE owner_id=? AND id=? AND status IN ('draft','needs_clarification')
        """, (objective, json.dumps(analysis, ensure_ascii=False, separators=(",", ":")),
              text, status, self.owner_id, workflow_id))
        self.event(workflow_id, "plan.updated", {"status": status, "task_count": len(candidate.tasks)})
        return self._row(workflow_id)

    def update_plan(self, workflow_id, candidate, version=None):
        row = self._row(workflow_id)
        if row["status"] not in ("draft", "needs_clarification"):
            raise Conflict("An approved workflow plan is immutable")
        if version is not None and version != row["version"]:
            raise Conflict("This plan was changed somewhere else in the meantime. Open it again to see the new plan.")
        plan = planning.validate_plan(self.conn, self.owner_id, row, candidate)
        prior = self.conn.execute("""
            SELECT idempotency_key,tool,arguments,token_budget,status
            FROM tasks WHERE owner_id=? AND workflow_id=?
        """, (self.owner_id, workflow_id))
        existing = {r["idempotency_key"]: r for r in prior}
        if existing:
            updated = {item.key: item for item in plan.tasks}
            granted = {item["key"]: set(item.get("allowed_tools", [])) for item in row["plan"]["tasks"]}
            computers = {item["key"]: item.get("computer") for item in row["plan"]["tasks"]}
            if any((item.computer and item.computer.model_dump()) != computers.get(item.key) for item in plan.tasks):
                raise HTTPException(422, "A replan cannot change which computer or websites a task may use")
            if set(existing) - set(updated):
                raise HTTPException(422, "A replan cannot remove tasks that already exist")
            offered = {name for names in granted.values() for name in names}
            for key in set(updated) - set(existing):
                item = updated[key]
                # New work may think and read, never act or publish under an old approval.
                if item.tool or item.deliverables or set(item.allowed_tools) - offered:
                    raise HTTPException(422, "A task added by a replan may only use read-only tools already in the plan")
            for key, old in existing.items():
                item = updated[key]
                previous = self.conn.execute("""
                    SELECT a.specialty,t.arguments FROM tasks t
                    JOIN agents a ON a.owner_id=t.owner_id AND a.name=t.assigned_to
                    WHERE t.owner_id=? AND t.workflow_id=? AND t.idempotency_key=?
                """, (self.owner_id, workflow_id, key)).fetchone()
                allowed_agents = {
                    r[0].casefold() for r in self.conn.execute("""
                                SELECT name FROM agents WHERE owner_id=? AND specialty=(
                                    SELECT specialty FROM agents WHERE owner_id=? AND name=(
                                        SELECT assigned_to FROM tasks WHERE owner_id=? AND workflow_id=?
                                          AND idempotency_key=?
                                    )
                                )
                            """, (self.owner_id, self.owner_id, self.owner_id, workflow_id, key))
                }
                if (item.tool != old["tool"] or set(item.allowed_tools) - granted.get(key, set()) or item.estimated_tokens > old["token_budget"]
                        or item.assigned_to.casefold() not in allowed_agents):
                    raise HTTPException(422, "A replan may not expand task permissions or resource budgets")
                if item.tool:
                    normalized = tools.prepare(
                        self.conn, self.owner_id, previous["specialty"], item.tool, item.arguments
                    )
                    if normalized != json.loads(previous["arguments"]):
                        raise HTTPException(422, "A replan cannot change approved tool arguments")
                if item.deliverables and not previous["specialty"]:
                    raise HTTPException(422, "A replan cannot expand deliverable permissions")
        text = planning.plan_json(plan)
        self.conn.execute("""
            UPDATE workflows SET plan_json=?,version=version+1,approved_digest=NULL,
                approved_until=NULL,updated_at=unixepoch()
            WHERE owner_id=? AND id=? AND status IN ('draft','needs_clarification')
        """, (text, self.owner_id, workflow_id))
        self.event(workflow_id, "plan.edited", {"version": row["version"] + 1})
        return self._row(workflow_id)

    def replannable(self, workflow_id):
        row = self._row(workflow_id)
        if row["status"] not in ("failed", "paused") or row["replans"] >= row["max_replans"]:
            raise Conflict("Workflow cannot be replanned")
        return row

    def failures(self, workflow_id):
        """Tasks that failed themselves, with the reason. Blocked followers are left out."""
        found = {}
        for row in self.conn.execute("""
            SELECT idempotency_key,result FROM tasks
            WHERE owner_id=? AND workflow_id=? AND status='failed' AND tool IS NULL
        """, (self.owner_id, workflow_id)):
            try:
                result = json.loads(row["result"] or "{}")
                kind = (result.get("failure_analysis") or {}).get("failure_type")
                if result.get("recovery") != "dependency_failed":
                    found[row["idempotency_key"]] = (str(result.get("result") or "Unknown."), str(kind))
            except (ValueError, TypeError, AttributeError):
                found[row["idempotency_key"]] = ("Unknown.", "None")
        return found

    def request_replan(self, workflow_id, suggestions=None):
        row = self.replannable(workflow_id)
        prior = self.conn.execute("""
            SELECT id,idempotency_key,status,assigned_to FROM tasks
            WHERE owner_id=? AND workflow_id=?
        """, (self.owner_id, workflow_id)).fetchall()
        by_key = {r["idempotency_key"]: r for r in prior}
        if not by_key:
            raise Conflict("Workflow has no persisted tasks")
        plan = planning.Plan.model_validate(row["plan"])
        changed = False
        for item in plan.tasks:
            task = by_key.get(item.key)
            if task and task["status"] == "failed" and not item.tool:
                specialty = self.conn.execute("""
                    SELECT specialty FROM agents WHERE owner_id=? AND name=?
                """, (self.owner_id, task["assigned_to"])).fetchone()
                alternate = self.conn.execute("""
                    SELECT name FROM agent_status WHERE owner_id=? AND specialty=? AND paused=0
                      AND running_task IS NULL AND name<>? ORDER BY workload,name LIMIT 1
                """, (self.owner_id, specialty["specialty"], task["assigned_to"])).fetchone() if specialty else None
                if alternate:
                    item.assigned_to = alternate["name"]
                    changed = True
        failures = self.failures(workflow_id)
        for steps in (suggestions, None):
            repaired, added = planning.repair(plan, failures, steps)
            try:
                plan = planning.validate_plan(self.conn, self.owner_id, row, repaired)
                break
            except HTTPException:
                added = []  # The customer can still edit or approve the unchanged plan.
        key_to_id = {key: value["id"] for key, value in by_key.items()}
        self.conn.execute("""
            DELETE FROM workflow_queue WHERE owner_id=? AND workflow_id=?
        """, (self.owner_id, workflow_id))
        for item in plan.tasks:
            task = by_key.get(item.key)
            # Added tasks are created when the customer approves the plan.
            if task is None or task["status"] == "completed":
                continue
            args = {}
            approval = "not_required"
            if item.tool:
                agent = self.conn.execute(
                    "SELECT specialty FROM agents WHERE owner_id=? AND name=?",
                    (self.owner_id, item.assigned_to),
                ).fetchone()
                args = tools.prepare(self.conn, self.owner_id, agent["specialty"], item.tool, item.arguments)
                if tools.REGISTRY[item.tool].approval:
                    approval = "awaiting_approval"
            self.conn.execute("""
                UPDATE tasks SET title=?,description=?,assigned_to=?,priority=?,dependencies=?,
                    review=?,tool=?,arguments=?,approval_status=?,control='active',status='pending',
                    result=NULL,provider=NULL,run_id=NULL,started_at=NULL,lease_until=NULL,
                    heartbeat_at=NULL,reserved_tokens=0,reserved_cost_micros=0,
                    progress=0,phase='awaiting plan approval',available_at=unixepoch(),
                    attempt_count=0,tokens_used=0,cost_used_micros=0,tool_invocations=0,checkpoint='{}',
                    completion_criteria=?,deliverable_spec=?
                WHERE owner_id=? AND id=? AND workflow_id=? AND status IN ('pending','failed')
            """, (item.title, item.description, item.assigned_to, item.priority,
                  json.dumps([key_to_id[key] for key in item.dependencies if key in key_to_id]), item.review,item.tool,
                  json.dumps(args, ensure_ascii=False, allow_nan=False), approval,
                  json.dumps(item.completion_criteria, ensure_ascii=False),
                  json.dumps([d.model_dump() for d in item.deliverables], ensure_ascii=False),
                  self.owner_id, task["id"], workflow_id))
        from .computer_work import Proposals
        Proposals(self.conn, self.owner_id).withdraw(workflow_id)
        text = planning.plan_json(plan)
        self.conn.execute("""
            UPDATE workflows SET plan_json=?,version=version+1,status='draft',approved_digest=NULL,
                approved_until=NULL,replans=replans+1,completed_at=NULL,updated_at=unixepoch()
            WHERE owner_id=? AND id=? AND replans<max_replans AND status IN ('failed','paused')
        """, (text, self.owner_id, workflow_id))
        self.event(workflow_id, "workflow.replanned", {
            "version": row["version"] + 1, "requires_customer_approval": True,
            "successful_tasks_preserved": True, "assignment_changed": changed,
            "added_tasks": added[:20],
            "replans_remaining": row["max_replans"] - row["replans"] - 1,
        })
        return self._row(workflow_id)

    def approve(self, workflow_id):
        row = self._row(workflow_id)
        if row["status"] not in ("draft", "needs_clarification", "approved"):
            raise Conflict("Workflow plan is not awaiting approval")
        if row["status"] == "approved" and row["approved_until"] and row["approved_until"] > int(time.time()):
            raise Conflict("Workflow approval is still active")
        if row["analysis"].get("missing_information"):
            raise Conflict("Clarify the missing objective information before approval")
        plan = planning.validate_plan(self.conn, self.owner_id, row, row["plan"])
        if plan.estimated_tokens > row["token_budget"]:
            raise Conflict("Plan exceeds the token budget")
        if row["cost_budget_micros"] is not None:
            if not row["analysis"].get("cost_estimate_configured") or plan.estimated_cost_micros is None:
                raise Conflict("Configure server-side provider cost rates before setting a cost budget")
            if plan.estimated_cost_micros > row["cost_budget_micros"]:
                raise Conflict("Plan exceeds the cost budget")
        existing = {r["idempotency_key"]: r for r in self.conn.execute("""
            SELECT id,idempotency_key,status,title,description,assigned_to,priority,dependencies,tool,
                   arguments,review FROM tasks WHERE owner_id=? AND workflow_id=?
        """, (self.owner_id, workflow_id))}
        key_to_id = {
            item.key: existing[item.key]["id"] if item.key in existing else "TASK-" + uuid.uuid4().hex
            for item in plan.tasks
        }
        # Share what is left of the approved budget between unfinished tasks, so
        # drafting, review and corrections fit without exceeding what was approved.
        open_tasks = [item for item in plan.tasks
                      if item.key not in existing or existing[item.key]["status"] != "completed"]
        total_task_tokens = max(1, sum(item.estimated_tokens for item in open_tasks))
        tokens_left = row["token_budget"] - row["tokens_used"]
        if tokens_left < MIN_TASK_TOKENS * sum(1 for item in open_tasks if not item.tool):
            raise Conflict("The token budget of this workflow is used up. Start a new one with a larger budget.")
        task_tokens = {
            item.key: max(1, min(200000, tokens_left * item.estimated_tokens // total_task_tokens))
            for item in open_tasks
        }
        remaining_task_cost = row["cost_budget_micros"]
        if remaining_task_cost is not None:
            cost_left = remaining_task_cost = max(0, remaining_task_cost - row["cost_used_micros"])
        task_costs = {}
        if remaining_task_cost is not None:
            for index, item in enumerate(open_tasks):
                if index == len(open_tasks) - 1:
                    allocation = remaining_task_cost
                else:
                    allocation = (cost_left * item.estimated_tokens) // total_task_tokens
                    remaining_task_cost -= allocation
                task_costs[item.key] = allocation
        # Dependencies first, so that an edit which reverses two tasks is never
        # mistaken for a cycle while only one of them is updated.
        by_key = {item.key: item for item in plan.tasks}
        for key in TopologicalSorter({item.key: item.dependencies for item in plan.tasks}).static_order():
            item = by_key[key]
            args = {}
            approval = "not_required"
            if item.tool:
                args = tools.prepare(self.conn, self.owner_id,
                                     self.conn.execute("SELECT specialty FROM agents WHERE owner_id=? AND name=?",
                                                       (self.owner_id, item.assigned_to)).fetchone()[0],
                                     item.tool, item.arguments)
                if tools.REGISTRY[item.tool].approval:
                    approval = "awaiting_approval"
            task = Task(
                id=key_to_id[item.key], title=item.title, description=item.description,
                assigned_to=item.assigned_to, priority=item.priority,
                dependencies=[key_to_id[key] for key in item.dependencies],
                owner_id=self.owner_id, project_id=row["project_id"],
                approval_status=approval, review=item.review, tool=item.tool,
            )
            prior = existing.get(item.key)
            if prior and prior["status"] == "completed":
                if (prior["title"] != item.title or prior["description"] != item.description
                        or prior["assigned_to"] != item.assigned_to or prior["tool"] != item.tool
                        or prior["review"] != item.review
                        or prior["dependencies"] != json.dumps([key_to_id[key] for key in item.dependencies])
                        or json.loads(prior["arguments"]) != args):
                    raise HTTPException(422, "Completed task scope cannot be changed during replan")
            elif prior:
                self.conn.execute("""
                    UPDATE tasks SET title=?,description=?,assigned_to=?,priority=?,dependencies=?,
                        review=?,tool=?,arguments=?,approval_status=?,control='active',status='pending',
                        result=NULL,provider=NULL,run_id=NULL,started_at=NULL,lease_until=NULL,
                        heartbeat_at=NULL,reserved_tokens=0,reserved_cost_micros=0,
                        progress=0,phase='approved',priority_rank=?,deadline_at=?,
                        token_budget=?,retry_limit=?,cost_budget_micros=?,cost_used_micros=0,
                        completion_criteria=?,deliverable_spec=?,
                        available_at=unixepoch()
                    WHERE owner_id=? AND id=? AND workflow_id=?
                """, (item.title,item.description,item.assigned_to,item.priority,
                      json.dumps([key_to_id[key] for key in item.dependencies]),item.review,item.tool,
                      json.dumps(args, ensure_ascii=False, allow_nan=False),approval,PRIORITY[item.priority],
                      row["deadline_at"],task_tokens[item.key],item.retry_limit,task_costs.get(item.key),
                      json.dumps(item.completion_criteria, ensure_ascii=False),
                      json.dumps([d.model_dump() for d in item.deliverables], ensure_ascii=False),
                      self.owner_id,prior["id"],workflow_id))
                task.id = prior["id"]
            else:
                Tasks(self.conn, self.owner_id).create(
                    task, arguments=args, workflow_id=workflow_id,
                    priority_rank=PRIORITY[item.priority], deadline_at=row["deadline_at"],
                    token_budget=task_tokens[item.key], cost_budget_micros=task_costs.get(item.key),
                    retry_limit=item.retry_limit,
                    completion_criteria=item.completion_criteria,
                    deliverables=[d.model_dump() for d in item.deliverables],
                    idempotency_key=item.key,
                )
            self.event(workflow_id, "task.assigned", {
                "task_id": task.id, "task_key": item.key, "agent": item.assigned_to,
                "priority": item.priority, "dependencies": task.dependencies,
            }, task.id)
        serialized = planning.plan_json(plan)
        digest = plan_digest(self.owner_id, workflow_id, row["version"], serialized)
        self.conn.execute("""
            UPDATE workflows SET plan_json=?,status='approved',approved_digest=?,approved_until=?,
                updated_at=unixepoch() WHERE owner_id=? AND id=?
                  AND status IN ('draft','needs_clarification','approved')
        """, (serialized, digest, int(time.time()) + 7 * 86400, self.owner_id, workflow_id))
        self.event(workflow_id, "plan.approved", {
            "version": row["version"], "task_count": len(plan.tasks), "expires_in_seconds": 7 * 86400,
        })
        return self._row(workflow_id)

    def start(self, workflow_id):
        row = self._row(workflow_id)
        if row["status"] != "approved":
            raise Conflict("Only an approved workflow can be started")
        digest = plan_digest(self.owner_id, workflow_id, row["version"], planning.plan_json(row["plan"]))
        if (row["approved_digest"] != digest or not row["approved_until"]
                or row["approved_until"] <= int(time.time())):
            raise Conflict("Workflow approval expired or no longer matches the plan")
        controls = self.conn.execute("""
            SELECT c.emergency_stop,coalesce(p.emergency_stop,0) project_stop
            FROM account_controls c LEFT JOIN projects p ON p.owner_id=c.owner_id AND p.id=?
            WHERE c.owner_id=?
        """, (row["project_id"], self.owner_id)).fetchone()
        if not controls or controls["emergency_stop"] or controls["project_stop"]:
            raise Conflict("Execution is stopped by an emergency control")
        if row["deadline_at"] <= int(time.time()):
            raise Conflict("Workflow deadline has expired")
        tasks = self.conn.execute("""
            SELECT id,status,available_at FROM tasks WHERE owner_id=? AND workflow_id=? ORDER BY rowid
        """, (self.owner_id, workflow_id)).fetchall()
        if not tasks or len(tasks) > planning.MAX_TASKS:
            raise Conflict("Workflow has no valid tasks")
        self.conn.executemany("""
            INSERT INTO workflow_queue(owner_id,workflow_id,task_id,state,available_at)
            VALUES (?,?,?,?,?)
        """, [(self.owner_id, workflow_id, r["id"],
               "completed" if r["status"] == "completed" else "pending", r["available_at"])
              for r in tasks])
        self.conn.execute("""
            UPDATE workflows SET status='queued',updated_at=unixepoch()
            WHERE owner_id=? AND id=? AND status='approved'
        """, (self.owner_id, workflow_id))
        self.event(workflow_id, "workflow.queued", {
            "task_count": len(tasks), "parallelism": row["parallelism"],
            "deadline_at": row["deadline_at"],
        })
        return self._row(workflow_id)

    def control(self, workflow_id, action):
        row = self._row(workflow_id)
        valid = {"pause": ("queued", "running"), "resume": ("paused",),
                 "cancel": ("draft", "needs_clarification", "approved", "queued", "running", "paused")}
        if row["status"] not in valid[action]:
            raise Conflict("Invalid workflow state transition")
        if action == "pause":
            self.conn.execute("""
                UPDATE tasks SET control='paused',status='pending',run_id=NULL,lease_until=NULL,
                    heartbeat_at=NULL,reserved_tokens=0,reserved_cost_micros=0,
                    phase='paused',progress=0,
                    approval_status=CASE WHEN approval_status='approved' THEN 'awaiting_approval'
                                         ELSE approval_status END
                WHERE owner_id=? AND workflow_id=? AND control='active' AND status IN ('pending','running')
            """, (self.owner_id, workflow_id))
            self.conn.execute("""
                UPDATE workflow_queue SET state='pending',lease_token=NULL,lease_until=NULL,heartbeat_at=NULL,
                    updated_at=unixepoch() WHERE owner_id=? AND workflow_id=? AND state IN ('pending','running')
            """, (self.owner_id, workflow_id))
            next_status = "paused"
        elif action == "resume":
            self.conn.execute("""
                UPDATE tasks SET control='active',available_at=unixepoch(),phase='queued'
                WHERE owner_id=? AND workflow_id=? AND control='paused' AND status='pending'
            """, (self.owner_id, workflow_id))
            self.conn.execute("""
                UPDATE workflow_queue SET state='pending',available_at=unixepoch(),last_error=NULL,
                    updated_at=unixepoch() WHERE owner_id=? AND workflow_id=? AND state IN ('pending','running')
            """, (self.owner_id, workflow_id))
            next_status = "queued"
        else:
            self.conn.execute("""
                UPDATE tasks SET control='cancelled',status='failed',run_id=NULL,lease_until=NULL,
                    heartbeat_at=NULL,reserved_tokens=0,reserved_cost_micros=0,
                    phase='',progress=0,
                    approval_status=CASE WHEN approval_status='approved' THEN 'awaiting_approval'
                                         ELSE approval_status END
                WHERE owner_id=? AND workflow_id=? AND control<>'cancelled'
                  AND status IN ('pending','running','failed')
            """, (self.owner_id, workflow_id))
            self.conn.execute("""
                UPDATE workflow_queue SET state='cancelled',lease_token=NULL,lease_until=NULL,
                    heartbeat_at=NULL,updated_at=unixepoch()
                WHERE owner_id=? AND workflow_id=? AND state IN ('pending','running','failed')
            """, (self.owner_id, workflow_id))
            next_status = "cancelled"
        self.conn.execute("""
            UPDATE workflows SET status=?,completed_at=CASE WHEN ?='cancelled' THEN unixepoch()
                ELSE completed_at END,updated_at=unixepoch() WHERE owner_id=? AND id=?
        """, (next_status, next_status, self.owner_id, workflow_id))
        self.event(workflow_id, "workflow." + action, {"status": next_status})
        return self._row(workflow_id)

    def emergency_stop(self, *, project_id=None, active=True, actor="customer"):
        if project_id is None:
            if active:
                self.conn.execute("""
                    UPDATE account_controls SET emergency_stop=1,stopped_at=unixepoch(),updated_at=unixepoch()
                    WHERE owner_id=?
                """, (self.owner_id,))
                ids = [r[0] for r in self.conn.execute("""
                    SELECT id FROM workflows WHERE owner_id=? AND status IN ('approved','queued','running','paused')
                """, (self.owner_id,))]
            else:
                self.conn.execute("""
                    UPDATE account_controls SET emergency_stop=0,stopped_at=NULL,updated_at=unixepoch()
                    WHERE owner_id=?
                """, (self.owner_id,))
                ids = []
        else:
            if not self.conn.execute("UPDATE projects SET emergency_stop=? WHERE owner_id=? AND id=?",
                                     (int(active), self.owner_id, project_id)).rowcount:
                raise NotFound("Project not found")
            ids = [r[0] for r in self.conn.execute("""
                SELECT id FROM workflows WHERE owner_id=? AND project_id=?
                  AND status IN ('approved','queued','running','paused')
            """, (self.owner_id, project_id))] if active else []
        for workflow_id in ids:
            row = self._row(workflow_id)
            self.conn.execute("""
                UPDATE tasks SET control='cancelled',status='failed',run_id=NULL,lease_until=NULL,
                    heartbeat_at=NULL,reserved_tokens=0,reserved_cost_micros=0,
                    phase='',progress=0,
                    approval_status=CASE WHEN approval_status='approved' THEN 'awaiting_approval'
                                         ELSE approval_status END
                WHERE owner_id=? AND workflow_id=? AND control<>'cancelled'
                  AND status IN ('pending','running','failed')
            """, (self.owner_id, workflow_id))
            self.conn.execute("""
                UPDATE workflow_queue SET state='cancelled',lease_token=NULL,lease_until=NULL,
                    heartbeat_at=NULL,updated_at=unixepoch()
                WHERE owner_id=? AND workflow_id=? AND state IN ('pending','running','failed')
            """, (self.owner_id, workflow_id))
            self.conn.execute("""
                UPDATE workflows SET status='stopped',completed_at=unixepoch(),updated_at=unixepoch()
                WHERE owner_id=? AND id=?
            """, (self.owner_id, workflow_id))
            self.event(workflow_id, "emergency.stop", {"actor": actor, "scope": "project" if project_id else "account"})
        return {"scope": "project" if project_id else "account",
                "active": active, "stopped_workflows": len(ids)}

    def events_since(self, workflow_id, event_id=0, limit=100):
        if not self.conn.execute(
            "SELECT 1 FROM workflows WHERE owner_id=? AND id=?", (self.owner_id, workflow_id)
        ).fetchone():
            raise NotFound("Workflow not found")
        rows = self.conn.execute("""
            SELECT id,task_id,kind,payload,created_at FROM workflow_events
            WHERE owner_id=? AND workflow_id=? AND id>? ORDER BY id LIMIT ?
        """, (self.owner_id, workflow_id, max(0, event_id), min(100, max(1, limit))))
        return [dict(r, payload=json.loads(r["payload"])) for r in rows]

    def record_progress(self, workflow_id, task_id, *, phase, progress):
        self.event(workflow_id, "task.progress", {
            "task_id": task_id, "phase": phase[:100], "progress": max(0, min(100, int(progress))),
        }, task_id)

    def reconcile(self, workflow_id, task_id):
        workflow = self.conn.execute("""
            SELECT status,deadline_at,max_replans,replans FROM workflows
            WHERE owner_id=? AND id=?
        """, (self.owner_id, workflow_id)).fetchone()
        if not workflow:
            return
        task = self.conn.execute("""
            SELECT t.status,t.tool,t.approval_status,t.retry_limit,t.attempt_count,
                t.assigned_to,a.specialty,t.tokens_used,t.priority_rank
            FROM tasks t LEFT JOIN agents a ON a.owner_id=t.owner_id AND a.name=t.assigned_to
            WHERE t.owner_id=? AND t.id=? AND t.workflow_id=?
        """, (self.owner_id, task_id, workflow_id)).fetchone()
        queue = self.conn.execute("""
            SELECT state,attempts FROM workflow_queue WHERE owner_id=? AND task_id=?
        """, (self.owner_id, task_id)).fetchone()
        if not task or not queue or workflow["status"] in TERMINAL_WORKFLOWS:
            return
        if task["status"] == "failed" and workflow["deadline_at"] > int(time.time()):
            raw = self.conn.execute("SELECT result FROM tasks WHERE owner_id=? AND id=?",
                                    (self.owner_id, task_id)).fetchone()[0]
            try:
                result = json.loads(raw or "{}")
            except (TypeError, ValueError):
                result = {}
            # Work that needed an approval is never repeated without a new one.
            retryable = (result.get("retryable") is True and task["tool"] is None
                         and task["approval_status"] == "not_required")
            if retryable and queue["attempts"] <= task["retry_limit"]:
                delay = min(300, 2 ** max(0, queue["attempts"] - 1))
                self.conn.execute("""
                    UPDATE tasks SET status='pending',available_at=?,phase='retry scheduled',progress=0
                    WHERE owner_id=? AND id=? AND status='failed' AND approval_status='not_required'
                """, (int(time.time()) + delay, self.owner_id, task_id))
                self.conn.execute("""
                    UPDATE workflow_queue SET state='pending',available_at=?,last_error='retryable failure',
                        updated_at=unixepoch() WHERE owner_id=? AND task_id=?
                """, (int(time.time()) + delay, self.owner_id, task_id))
                self.event(workflow_id, "task.retry", {"task_id": task_id, "attempt": queue["attempts"],
                                                       "delay_seconds": delay}, task_id)
                return
        while True:
            blocked = self.conn.execute("""
                SELECT t.id,t.assigned_to,(
                    SELECT p.title FROM task_dependencies d JOIN tasks p
                      ON p.owner_id=d.owner_id AND p.id=d.depends_on
                    WHERE d.owner_id=t.owner_id AND d.task_id=t.id
                      AND (p.status='failed' OR p.control='cancelled') ORDER BY p.rowid LIMIT 1
                  ) AS cause
                FROM tasks t JOIN workflow_queue q
                  ON q.owner_id=t.owner_id AND q.task_id=t.id
                WHERE t.owner_id=? AND t.workflow_id=? AND t.status='pending' AND q.state='pending'
                  AND EXISTS (
                    SELECT 1 FROM task_dependencies d JOIN tasks p
                      ON p.owner_id=d.owner_id AND p.id=d.depends_on
                    WHERE d.owner_id=t.owner_id AND d.task_id=t.id
                      AND (p.status='failed' OR p.control='cancelled')
                  )
            """, (self.owner_id, workflow_id)).fetchall()
            if not blocked:
                break
            for item in blocked:
                reason = f"Not started, because it needs the result of “{item['cause']}”, which was not finished."
                self.conn.execute("""
                    UPDATE tasks SET status='failed',result=?,phase='',progress=100
                    WHERE owner_id=? AND id=? AND status='pending'
                """, (json.dumps({"status": "failed", "result": reason, "recovery": "dependency_failed"}),
                      self.owner_id, item["id"]))
                self.conn.execute("""
                    UPDATE workflow_queue SET state='failed',last_error='dependency_failed',
                        updated_at=unixepoch() WHERE owner_id=? AND task_id=?
                """, (self.owner_id, item["id"]))
                History(self.conn, self.owner_id).append(item["id"], {
                    "agent": item["assigned_to"], "status": "failed", "result": reason,
                    "recovery": "dependency_failed",
                })
                self.event(workflow_id, "task.blocked", {"task_id": item["id"],
                                                         "reason": "dependency_failed"}, item["id"])
        summary = self.conn.execute("""
            SELECT count(*) total,
                sum(t.status='completed') completed,
                sum(t.status='failed' OR q.state='cancelled') failed,
                sum(t.status='running' OR q.state='running') running,
                sum(q.state='pending') pending
            FROM workflow_queue q JOIN tasks t ON t.owner_id=q.owner_id AND t.id=q.task_id
            WHERE q.owner_id=? AND q.workflow_id=?
        """, (self.owner_id, workflow_id)).fetchone()
        if summary["total"] and summary["completed"] == summary["total"]:
            self.conn.execute("""
                UPDATE workflows SET status='completed',completed_at=unixepoch(),updated_at=unixepoch()
                WHERE owner_id=? AND id=? AND status IN ('queued','running')
            """, (self.owner_id, workflow_id))
            self.event(workflow_id, "workflow.completed", {"task_count": summary["total"]})
            work_updates.add(self.conn, self.owner_id, "workflow", workflow_id)
            from knowledge import record_workflow_template
            record_workflow_template(self.conn, self.owner_id, workflow_id)
        elif summary["failed"] and not summary["running"] and not summary["pending"]:
            self.conn.execute("""
                UPDATE workflows SET status='failed',completed_at=unixepoch(),updated_at=unixepoch()
                WHERE owner_id=? AND id=? AND status IN ('queued','running')
            """, (self.owner_id, workflow_id))
            self.event(workflow_id, "workflow.failed", {"task_id": task_id, "blocked_tasks": summary["pending"]})
            work_updates.add(self.conn, self.owner_id, "workflow", workflow_id)
