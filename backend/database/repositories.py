"""Repositories operate on one caller-owned connection and transaction."""

import json
import sqlite3
from dataclasses import dataclass


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


def audit(conn, owner_id, event, resource_id):
    conn.execute(
        "INSERT INTO audit_events(owner_id, event, resource_id) VALUES (?, ?, ?)",
        (owner_id, event, resource_id),
    )


class Customers:
    def __init__(self, conn):
        self.conn = conn

    def create(self, customer_id, email, password_hash, *, verification_required=False):
        self.conn.execute(
            "INSERT INTO customers(id, email, password_hash, verification_required) VALUES (?, ?, ?, ?)",
            (customer_id, email.strip().lower(), password_hash, verification_required),
        )
        audit(self.conn, customer_id, "customer.created", customer_id)

    def get(self, customer_id):
        return self.conn.execute(
            """SELECT id, email, role, is_active, email_verified_at, verification_required, deleted_at
               FROM customers WHERE id = ?""",
            (customer_id,)
        ).fetchone()

    def for_login(self, email):
        return self.conn.execute(
            """SELECT id, email, password_hash, is_active, role, email_verified_at, verification_required
               FROM customers WHERE email = ?""",
            (email.strip().lower(),),
        ).fetchone()

    def update(self, customer_id, *, email=None, password_hash=None, active=None):
        changed = self.conn.execute("""
            UPDATE customers SET email = COALESCE(?, email),
                password_hash = COALESCE(?, password_hash), is_active = COALESCE(?, is_active)
            WHERE id = ?
        """, (email.strip().lower() if email is not None else None,
              password_hash, active, customer_id)).rowcount
        if changed:
            audit(self.conn, customer_id, "customer.updated", customer_id)
        return bool(changed)

    def deactivate(self, customer_id):
        # Retain ownership, history and audit records for closed accounts.
        return self.update(customer_id, active=False)


@dataclass
class Owned:
    conn: sqlite3.Connection
    owner_id: str

    def __post_init__(self):
        if not isinstance(self.owner_id, str) or not self.owner_id.strip():
            raise ValueError("An owner is required")

    def record(self, event, resource_id):
        audit(self.conn, self.owner_id, event, resource_id)

    def events(self):
        return self.conn.execute("""
            SELECT id, event, resource_id, created_at FROM audit_events
            WHERE owner_id = ? ORDER BY id DESC
        """, (self.owner_id,)).fetchall()


class Projects(Owned):
    def create(self, project_id, name, goal):
        self.conn.execute(
            "INSERT INTO projects(id, name, goal, owner_id) VALUES (?, ?, ?, ?)",
            (project_id, name, goal, self.owner_id),
        )
        self.record("project.created", project_id)
        return self.get(project_id)

    def get(self, project_id):
        row = self.conn.execute(
            "SELECT * FROM projects WHERE id = ? AND owner_id = ?", (project_id, self.owner_id)
        ).fetchone()
        if row is None:
            raise NotFound("Project not found")
        return dict(row)

    def list(self):
        rows = self.conn.execute("""
            SELECT p.*, COUNT(t.id) AS total_tasks,
                   COUNT(CASE WHEN t.status='completed' THEN 1 END) AS completed_tasks
            FROM projects p LEFT JOIN tasks t ON t.owner_id=p.owner_id AND t.project_id=p.id
            WHERE p.owner_id = ? GROUP BY p.id ORDER BY p.created_at DESC, p.rowid DESC
        """, (self.owner_id,))
        return [dict(row) for row in rows]

    def update(self, project_id, name, goal, status):
        if not self.conn.execute("""
            UPDATE projects SET name=?, goal=?, status=?, updated_at=CURRENT_TIMESTAMP
            WHERE owner_id=? AND id=?
        """, (name, goal, status, self.owner_id, project_id)).rowcount:
            raise NotFound("Project not found")
        self.record("project.updated", project_id)
        return self.get(project_id)

    def delete(self, project_id):
        if not self.conn.execute(
            "DELETE FROM projects WHERE owner_id=? AND id=?", (self.owner_id, project_id)
        ).rowcount:
            raise NotFound("Project not found")
        self.record("project.deleted", project_id)


class Agents(Owned):
    def ensure_planning_role(self, name):
        """Provision Phase 4 text-only roles on demand, never repurpose an existing agent."""
        goals = {
            "Planner": "Plan the work and identify approval boundaries",
            "Computer Agent": "Suggest a grounded action without authorizing or executing it",
        }
        if name not in goals:
            return
        specialty = name.lower().replace(" ", "_")
        existing = self.conn.execute(
            "SELECT specialty FROM agents WHERE owner_id=? AND name=?", (self.owner_id, name)
        ).fetchone()
        if existing:
            if existing[0] != specialty:
                raise Conflict("A workspace agent already uses this planning role name")
            return
        if len(self.list()) >= 100:
            raise Conflict("Workspace agent limit reached")
        self.conn.execute("""
            INSERT INTO agents(owner_id,name,role,goal,specialty) VALUES (?,?,?,?,?)
        """, (self.owner_id, name, name, goals[name], specialty))
        self.record("agent.created", name)

    def create(self, name, role, goal):
        self.conn.execute(
            "INSERT INTO agents(owner_id, name, role, goal) VALUES (?, ?, ?, ?)",
            (self.owner_id, name, role, goal),
        )
        self.record("agent.created", name)

    def get(self, name):
        row = self.conn.execute(
            "SELECT name, role, goal FROM agents WHERE owner_id=? AND name=?", (self.owner_id, name)
        ).fetchone()
        if not row:
            raise NotFound("Employee not found")
        return dict(row)

    def list(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT name, role, goal FROM agents WHERE owner_id=? ORDER BY rowid", (self.owner_id,)
        )]

    def update(self, name, role, goal):
        if not self.conn.execute(
            "UPDATE agents SET role=?, goal=? WHERE owner_id=? AND name=?",
            (role, goal, self.owner_id, name),
        ).rowcount:
            raise NotFound("Employee not found")
        self.record("agent.updated", name)
        return self.get(name)

    def delete(self, name):
        if not self.conn.execute(
            "DELETE FROM agents WHERE owner_id=? AND name=?", (self.owner_id, name)
        ).rowcount:
            raise NotFound("Employee not found")
        self.record("agent.deleted", name)


class History(Owned):
    def append(self, task_id, execution, run_id=None):
        analysis = execution.get("failure_analysis")
        return self.conn.execute("""
            INSERT INTO execution_history
                (owner_id, task_id, agent, attempt, provider, status, result,
                 failure_analysis, recovery, run_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (self.owner_id, task_id, execution.get("agent"), execution.get("attempts", 1),
              execution.get("provider"), execution["status"], execution.get("result"),
              json.dumps(analysis) if analysis else None, execution.get("recovery"), run_id)).lastrowid

    def for_task(self, task_id):
        if not self.conn.execute(
            "SELECT 1 FROM tasks WHERE id=? AND owner_id=?", (task_id, self.owner_id)
        ).fetchone():
            raise NotFound("Task not found")
        return [dict(row) for row in self.conn.execute("""
            SELECT id, task_id, agent, attempt, provider, status, result, failure_analysis, recovery, created_at
            FROM execution_history WHERE owner_id=? AND task_id=? ORDER BY id DESC
        """, (self.owner_id, task_id))]

    def for_agent(self, agent):
        return [dict(row) for row in self.conn.execute("""
            SELECT id, task_id, agent, attempt, provider, status, result, failure_analysis, recovery, created_at
            FROM execution_history WHERE owner_id=? AND agent=? ORDER BY id DESC
        """, (self.owner_id, agent))]

    def get(self, entry_id):
        return self.conn.execute(
            "SELECT * FROM execution_history WHERE owner_id=? AND id=?", (self.owner_id, entry_id)
        ).fetchone()

    def update_analysis(self, entry_id, analysis, recovery):
        return self.conn.execute("""
            UPDATE execution_history SET failure_analysis=?, recovery=? WHERE owner_id=? AND id=?
        """, (json.dumps(analysis), recovery, self.owner_id, entry_id)).rowcount == 1

    def delete(self, entry_id):
        if self.conn.execute(
            "DELETE FROM execution_history WHERE owner_id=? AND id=?", (self.owner_id, entry_id)
        ).rowcount:
            self.record("history.deleted", str(entry_id))
            return True
        return False


class Memory(Owned):
    def append(self, agent, task_id, memory):
        return self.conn.execute("""
            INSERT INTO agent_memory(owner_id, agent, task_id, memory) VALUES (?, ?, ?, ?)
        """, (self.owner_id, agent, task_id, memory)).lastrowid

    def get(self, entry_id):
        return self.conn.execute(
            "SELECT * FROM agent_memory WHERE owner_id=? AND id=?", (self.owner_id, entry_id)
        ).fetchone()

    def recent(self, agent, limit=5):
        return [dict(row) for row in self.conn.execute("""
            SELECT task_id, memory, created_at FROM agent_memory
            WHERE owner_id=? AND agent=? ORDER BY id DESC LIMIT ?
        """, (self.owner_id, agent, limit))]

    def update(self, entry_id, memory):
        return self.conn.execute(
            "UPDATE agent_memory SET memory=? WHERE owner_id=? AND id=?",
            (memory, self.owner_id, entry_id),
        ).rowcount == 1

    def delete(self, entry_id):
        if self.conn.execute(
            "DELETE FROM agent_memory WHERE owner_id=? AND id=?", (self.owner_id, entry_id)
        ).rowcount:
            self.record("memory.deleted", str(entry_id))
            return True
        return False
