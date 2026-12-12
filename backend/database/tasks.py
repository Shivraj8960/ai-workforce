"""Task plans, decisions and fenced execution transitions."""

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass

from models import Task
from .repositories import Conflict, History, Memory, NotFound, Owned, Projects


@dataclass(frozen=True)
class Claim:
    task: Task
    run_id: str
    dependencies: list[Task]


def row_to_task(row):
    data = dict(row)
    data["dependencies"] = json.loads(data["dependencies"])
    if "effective_approval" in data:
        data["approval_status"] = data["effective_approval"]
    return Task(**data)


class Tasks(Owned):
    def get(self, task_id):
        row = self.conn.execute(
            "SELECT * FROM workflow_tasks WHERE id=? AND owner_id=?", (task_id, self.owner_id)
        ).fetchone()
        if row is None:
            raise NotFound("Task not found")
        return row_to_task(row)

    def list(self, project_id=None):
        if project_id is None:
            rows = self.conn.execute(
                "SELECT * FROM workflow_tasks WHERE owner_id=? ORDER BY queue_position", (self.owner_id,)
            )
        else:
            rows = self.conn.execute("""
                SELECT * FROM workflow_tasks WHERE owner_id=? AND project_id=? ORDER BY queue_position
            """, (self.owner_id, project_id))
        return [row_to_task(row) for row in rows]

    def counts(self):
        return dict(self.conn.execute("""
            SELECT COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status='pending') AS pending,
                COUNT(*) FILTER (WHERE status='running') AS running,
                COUNT(*) FILTER (WHERE status='completed') AS completed
            FROM tasks WHERE owner_id=?
        """, (self.owner_id,)).fetchone())

    def create(self, task, *, arguments=None, automatic=False):
        if task.owner_id != self.owner_id:
            raise sqlite3.IntegrityError("Invalid task owner")
        self.conn.execute("""
            INSERT INTO tasks(id, title, description, assigned_to, status, priority,
                dependencies, result, approval_status, provider, project_id, owner_id,review,tool,arguments,automatic)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (task.id, task.title, task.description, task.assigned_to, task.status,
              task.priority, json.dumps(task.dependencies), task.result, task.approval_status,
              task.provider, task.project_id, self.owner_id, task.review, task.tool,
              json.dumps(arguments or {}, allow_nan=False), automatic))
        self.record("task.created", task.id)

    def create_plan(self, items, project_id):
        if project_id is not None:
            Projects(self.conn, self.owner_id).get(project_id)
        last = self.conn.execute("""
            UPDATE task_sequence SET last_number=last_number+? WHERE singleton=1 RETURNING last_number
        """, (len(items),)).fetchone()[0]
        ids = {i: f"TASK-{last - len(items) + i:03d}" for i in range(1, len(items) + 1)}
        tasks = []
        for index, item in enumerate(items, 1):
            task = Task(
                id=ids[index], title=item["title"], description=item["description"],
                assigned_to=item["assigned_to"], project_id=project_id, owner_id=self.owner_id,
                dependencies=[ids[dep] for dep in item["dependencies"]],
            )
            self.create(task)
            tasks.append(task)
        return tasks

    def update(self, task):
        # A general edit may never re-arm a finished task or change an
        # approved payload. State changes have dedicated operations below.
        if task.owner_id != self.owner_id:
            raise NotFound("Task not found")
        if not self.conn.execute("""
            UPDATE tasks SET title=?, description=?, assigned_to=?, priority=?, dependencies=?, project_id=?
            WHERE owner_id=? AND id=? AND status='pending'
              AND approval_status IN ('not_required','awaiting_approval')
        """, (task.title, task.description, task.assigned_to, task.priority,
              json.dumps(task.dependencies), task.project_id, self.owner_id, task.id)).rowcount:
            self.get(task.id)
            raise Conflict("Task is not editable")
        self.record("task.updated", task.id)
        return self.get(task.id)

    def delete(self, task_id):
        if not self.conn.execute("""
            DELETE FROM tasks WHERE owner_id=? AND id=? AND status='pending'
        """, (self.owner_id, task_id)).rowcount:
            self.get(task_id)
            raise Conflict("Task is not deletable")
        self.record("task.deleted", task_id)

    def decide(self, task_id, approve):
        decision, status = ("approved", "pending") if approve else ("rejected", "failed")
        if not self.conn.execute("""
            UPDATE tasks SET approval_status=?, status=?, approval_consumed_at=NULL,
                grant_until=CASE WHEN tool IS NOT NULL AND ? THEN unixepoch()+600 END
            WHERE owner_id=? AND id=? AND control='active'
              AND (approval_status='awaiting_approval' OR (tool IS NOT NULL AND approval_status='approved'
                    AND status='pending' AND coalesce(grant_until,0)<=unixepoch()))
              AND status IN ('pending','failed')
        """, (decision, status, approve, self.owner_id, task_id)).rowcount:
            self.get(task_id)
            raise Conflict("Task is not awaiting approval")
        self.record("task." + decision, task_id)
        return self.get(task_id)

    def claim(self, task_id):
        task = self.get(task_id)
        if task.control != "active":
            raise Conflict("Task is paused or cancelled")
        if task.approval_status == "awaiting_approval":
            raise Conflict("Task requires approval before execution")
        if task.approval_status not in ("not_required", "approved"):
            raise Conflict("Task approval state does not permit execution")

        dependencies = [row_to_task(row) for row in self.conn.execute("""
            SELECT t.* FROM task_dependencies d
            JOIN tasks t ON t.owner_id=d.owner_id AND t.id=d.depends_on
            WHERE d.owner_id=? AND d.task_id=? ORDER BY d.position
        """, (self.owner_id, task_id))]
        if [dep.id for dep in dependencies] != task.dependencies:
            raise Conflict("Task cannot execute because a dependency is unavailable")
        if any(dep.status != "completed" for dep in dependencies):
            raise Conflict("Task is waiting for a dependency to complete")

        for name in [task.assigned_to] + (["Reviewer"] if task.review else []):
            if name and not self.conn.execute("""
                SELECT 1 FROM agent_status WHERE owner_id=? AND name=? AND paused=0 AND running_task IS NULL
            """, (self.owner_id, name)).fetchone():
                raise Conflict("Required agent is paused or busy")
        run_id = uuid.uuid4().hex
        if not self.conn.execute("""
            UPDATE tasks SET status='running', run_id=?,started_at=?,progress=5,phase='starting',
                approval_consumed_at=CASE WHEN approval_status='approved' THEN CURRENT_TIMESTAMP END
            WHERE owner_id=? AND id=? AND status IN ('pending','failed')
              AND approval_status IN ('not_required','approved') AND approval_consumed_at IS NULL
              AND (tool IS NULL OR approval_status='not_required' OR grant_until>unixepoch())
        """, (run_id, time.time(), self.owner_id, task_id)).rowcount:
            raise Conflict({
                "error": "Task is already running or is not eligible for execution",
                "task_id": task_id, "status": task.status,
            })
        self.record("task.started", task_id)
        task.status = "running"
        return Claim(task, run_id, dependencies)

    def finish(self, task_id, run_id, execution):
        status = "completed" if execution["status"] == "completed" else "failed"
        if not self.conn.execute("""
            UPDATE tasks SET status=?, result=?, provider=?, run_id=NULL,progress=100,phase='',
                approval_status=CASE WHEN approval_status='approved' AND ?='failed'
                    THEN 'awaiting_approval' ELSE approval_status END
            WHERE owner_id=? AND id=? AND status='running' AND run_id IS ?
        """, (status, json.dumps(execution), execution.get("provider"), status,
              self.owner_id, task_id, run_id)).rowcount:
            raise Conflict("Execution no longer owns this task")
        task = self.get(task_id)
        entry = {**execution, "agent": execution.get("agent") or task.assigned_to}
        History(self.conn, self.owner_id).append(task_id, entry, run_id)
        if status == "completed" and entry["result"]:
            Memory(self.conn, self.owner_id).append(entry["agent"], task_id, entry["result"])
        self.record("task." + status, task_id)
        return task

    def fail_pending(self, task_id):
        if self.conn.execute("""
            UPDATE tasks SET status='failed' WHERE owner_id=? AND id=? AND status='pending' AND control='active'
        """, (self.owner_id, task_id)).rowcount:
            self.record("task.failed", task_id)


def recover_interrupted(conn):
    """Run once under the exclusive startup lock, never during requests."""
    rows = conn.execute("SELECT owner_id, id, run_id FROM tasks WHERE status='running'").fetchall()
    for row in rows:
        Tasks(conn, row["owner_id"]).finish(row["id"], row["run_id"], {
            "status": "failed",
            "result": "Execution interrupted by backend restart. Review before retrying.",
            "recovery": "interrupted",
        })
    return len(rows)
