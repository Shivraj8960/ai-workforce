from source_validator import validate_sources
from agent_executor import execute_agent, generate_plan, extract_handoff_context
from research_report import build_research_task_plan
from self_healing import analyze_failure, should_retry, execute_with_retries
from auth import hash_password, verify_password, create_access_token, decode_access_token
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import jwt
import os
import secrets
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Optional, List
import threading

from computer_agent.service import ComputerAgentService
from computer_agent.permissions import ActionCategory, PolicyError
from computer_agent.runtime.linux_adapter import LinuxDesktopAdapter
from computer_agent.device_registry import DeviceRegistry, DeviceRegistryError
import sqlite3
import uuid
import json
import asyncio
import ipaddress
from datetime import datetime, timezone
from fastapi import WebSocket, WebSocketDisconnect

app = FastAPI(
    title="Nex AI Platform",
    version="0.3.0",
    description="Nex AI task planning and execution API"
)

app.add_middleware(
    CORSMiddleware,
        allow_origins=[
        "http://localhost:8080",
        "http://127.0.0.1:8080",
        "http://127.0.0.1:5500",
        "http://localhost:5500",
        "http://127.0.0.1:5501",
        "http://localhost:5501",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def api_key_auth(request: Request, call_next):
    if request.method == "OPTIONS" or request.url.path in {
        "/health",
        "/auth/register",
        "/auth/login",
        "/computer/agent/pair",
    }:
        return await call_next(request)

    mode = os.getenv("NEX_ENV", "production").strip().lower()

    if mode == "development":
        return await call_next(request)

    if mode != "production":
        return JSONResponse(
            status_code=503,
            content={"detail": "Invalid server environment configuration"},
        )

    # Allow requests that carry a valid Bearer JWT (browser sessions) to
    # bypass the API-key gate.  The downstream route handler still enforces
    # `Depends(get_current_customer)` so an expired/forged token cannot
    # reach protected data — but the middleware no longer blocks the
    # request before the route is even entered.
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        bearer_token = auth_header.split(" ", 1)[1]
        try:
            decode_access_token(bearer_token)
            # Token is structurally valid — let the route handler do full
            # authorisation checks (expiry, active account, ownership).
            return await call_next(request)
        except Exception:
            # Token is invalid/expired; fall through to API-key check so
            # callers that supply *both* headers can still authenticate.
            pass

    api_key = os.getenv("NEX_API_KEY", "")
    if not api_key:
        return JSONResponse(
            status_code=503,
            content={"detail": "API authentication is not configured"},
        )

    provided_key = request.headers.get("X-API-Key", "")
    if not secrets.compare_digest(provided_key, api_key):
        return JSONResponse(
            status_code=401,
            content={"detail": "Missing or invalid API key"},
        )

    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)

    # NOTE: When served behind Nginx, the proxy's add_header directive
    # replaces these values.  Keep deploy/nginx/nex-ai.conf in sync with
    # any changes made here.
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'self' data:; "
        "connect-src 'self' http://127.0.0.1:8000 http://localhost:8000; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

    return response


# =========================
# Customer Authentication Helpers
# =========================

customer_bearer = HTTPBearer(auto_error=False)

def get_current_customer(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(customer_bearer),
):
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Authentication required")

    try:
        customer_id = decode_access_token(credentials.credentials)
    except (jwt.InvalidTokenError, RuntimeError):
        raise HTTPException(status_code=401, detail="Invalid or expired access token")

    connection = get_db()
    try:
        customer = connection.execute(
            """
            SELECT id, email, role, is_active
            FROM customers
            WHERE id = ?
            """,
            (customer_id,),
        ).fetchone()
    finally:
        connection.close()

    if customer is None or not customer["is_active"]:
        raise HTTPException(status_code=401, detail="Invalid or inactive account")

    return dict(customer)


# =========================
# Database
# =========================

DATABASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "workforce.db")

APPROVAL_NOT_REQUIRED = "not_required"
APPROVAL_AWAITING = "awaiting_approval"
APPROVAL_APPROVED = "approved"
APPROVAL_REJECTED = "rejected"
APPROVAL_EXECUTABLE_STATUSES = (
    APPROVAL_NOT_REQUIRED,
    APPROVAL_APPROVED,
)


def get_db():
    connection = sqlite3.connect(DATABASE, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def init_db():
    connection = get_db()
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                assigned_to TEXT,
                status TEXT DEFAULT 'pending',
                priority TEXT DEFAULT 'medium',
                dependencies TEXT DEFAULT '[]',
                result TEXT
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                goal TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS customers (
                id TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'customer',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        project_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(projects)").fetchall()
        }
        if "owner_id" not in project_columns:
            connection.execute("ALTER TABLE projects ADD COLUMN owner_id TEXT")

        task_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(tasks)").fetchall()
        }
        if "project_id" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN project_id TEXT")
        if "owner_id" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN owner_id TEXT")
        if "approval_status" not in task_columns:
            connection.execute(
                "ALTER TABLE tasks ADD COLUMN approval_status TEXT DEFAULT 'not_required'"
            )
        if "provider" not in task_columns:
            connection.execute("ALTER TABLE tasks ADD COLUMN provider TEXT")

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS execution_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                agent TEXT,
                attempt INTEGER NOT NULL,
                provider TEXT,
                status TEXT NOT NULL,
                result TEXT,
                failure_analysis TEXT,
                recovery TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent TEXT NOT NULL,
                task_id TEXT,
                memory TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_execution_history_task ON execution_history(task_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_memory_task ON agent_memory(task_id)"
        )

        connection.commit()
    finally:
        connection.close()


init_db()


# =========================
# Data Models
# =========================

class Employee(BaseModel):
    name: str
    role: str
    goal: str


class PlanRequest(BaseModel):
    goal: str
    project_id: Optional[str] = None


class ProjectCreate(BaseModel):
    name: str
    goal: str


class CustomerRegister(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=12, max_length=1024)


class CustomerLogin(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


class Task(BaseModel):
    id: str
    title: str
    description: str = ""
    assigned_to: Optional[str] = None
    status: str = "pending"
    priority: str = "medium"
    dependencies: List[str] = Field(default_factory=list)
    result: Optional[str] = None
    approval_status: str = "not_required"
    provider: Optional[str] = None
    project_id: Optional[str] = None
    owner_id: Optional[str] = None




# =========================
# Customer Authentication
# =========================

@app.post("/auth/register", status_code=201)
def register_customer(request: CustomerRegister):
    mode = os.getenv("NEX_ENV", "production").strip().lower()
    registration_enabled = (
        mode == "development"
        or os.getenv("NEX_ALLOW_PUBLIC_REGISTRATION", "").strip().lower() == "true"
    )
    if not registration_enabled:
        raise HTTPException(status_code=403, detail="Registration is disabled")

    email = request.email.strip().lower()
    if (
        len(email) > 254
        or email.count("@") != 1
        or email.startswith("@")
        or email.endswith("@")
        or "." not in email.rsplit("@", 1)[-1]
        or any(char.isspace() for char in email)
    ):
        raise HTTPException(status_code=422, detail="Invalid email address")

    try:
        password_hash = hash_password(request.password)
        customer_id = f"CUSTOMER-{uuid.uuid4().hex[:16].upper()}"
        token = create_access_token(customer_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except RuntimeError:
        raise HTTPException(
            status_code=503,
            detail="Authentication is not configured",
        )

    connection = get_db()
    try:
        connection.execute(
            """
            INSERT INTO customers (id, email, password_hash)
            VALUES (?, ?, ?)
            """,
            (customer_id, email, password_hash),
        )
        connection.commit()
    except sqlite3.IntegrityError:
        connection.rollback()
        raise HTTPException(status_code=409, detail="Email is already registered")
    finally:
        connection.close()

    return {
        "status": "registered",
        "customer": {"id": customer_id, "email": email},
        "access_token": token,
        "token_type": "bearer",
        "expires_in": 1800,
    }


@app.post("/auth/login")
def login_customer(request: CustomerLogin):
    email = request.email.strip().lower()
    connection = get_db()
    try:
        customer = connection.execute(
            """
            SELECT id, email, password_hash, is_active
            FROM customers
            WHERE email = ?
            """,
            (email,),
        ).fetchone()
    finally:
        connection.close()

    if (
        customer is None
        or not customer["is_active"]
        or not verify_password(request.password, customer["password_hash"])
    ):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    try:
        token = create_access_token(customer["id"])
    except RuntimeError:
        raise HTTPException(
            status_code=503,
            detail="Authentication is not configured",
        )

    return {
        "status": "authenticated",
        "customer": {"id": customer["id"], "email": customer["email"]},
        "access_token": token,
        "token_type": "bearer",
        "expires_in": 1800,
    }

# =========================
# AI Employees
# =========================

employees_db = [
    Employee(
        name="Researcher",
        role="Research AI",
        goal="Find and organize useful information"
    ),
    Employee(
        name="Analyst",
        role="Analysis AI",
        goal="Analyze information and identify insights"
    ),
    Employee(
        name="Writer",
        role="Writing AI",
        goal="Create clear and personalized content"
    ),
    Employee(
        name="Designer",
        role="Design AI",
        goal="Create layouts, UX concepts, and design specifications"
    ),
    Employee(
        name="Executor",
        role="Execution AI",
        goal="Execute approved actions"
    ),
    Employee(
        name="Reviewer",
        role="Review AI",
        goal="Review results and identify improvements"
    )
]


# =========================
# Helper Functions
# =========================

def row_to_task(row):
    dependencies_raw = row["dependencies"]
    try:
        dependencies = json.loads(dependencies_raw)
        if not isinstance(dependencies, list) or not all(
            isinstance(item, str) for item in dependencies
        ):
            dependencies = []
    except (TypeError, json.JSONDecodeError):
        dependencies = []

    return Task(
        id=row["id"],
        title=row["title"],
        description=row["description"],
        assigned_to=row["assigned_to"],
        status=row["status"],
        priority=row["priority"],
        dependencies=dependencies,
        result=row["result"],
        approval_status=row["approval_status"],
        provider=row["provider"],
        project_id=row["project_id"] if "project_id" in row.keys() else None,
        owner_id=row["owner_id"] if "owner_id" in row.keys() else None,
    )


def save_task(task: Task):
    connection = get_db()

    try:
        with connection:
            cursor = connection.execute(
                """
                INSERT INTO tasks
                (id, title, description, assigned_to, status,
                 priority, dependencies, result, approval_status, provider, project_id, owner_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    description = excluded.description,
                    assigned_to = excluded.assigned_to,
                    status = excluded.status,
                    priority = excluded.priority,
                    dependencies = excluded.dependencies,
                    result = excluded.result,
                    approval_status = excluded.approval_status,
                    provider = excluded.provider,
                    project_id = excluded.project_id
                WHERE tasks.owner_id = excluded.owner_id
                """,
                (
                    task.id,
                    task.title,
                    task.description,
                    task.assigned_to,
                    task.status,
                    task.priority,
                    json.dumps(task.dependencies),
                    task.result,
                    task.approval_status,
                    task.provider,
                    task.project_id,
                    task.owner_id,
                ),
            )

            if cursor.rowcount != 1:
                raise sqlite3.IntegrityError(
                    "Task identifier conflicts with another owner"
                )
    finally:
        connection.close()


def get_task_from_db(task_id: str):
    connection = get_db()

    row = connection.execute(
        "SELECT * FROM tasks WHERE id = ?",
        (task_id,)
    ).fetchone()

    connection.close()

    if row:
        return row_to_task(row)

    return None

def get_task_from_db_for_owner(task_id: str, owner_id: str):
    connection = get_db()
    try:
        row = connection.execute(
            "SELECT * FROM tasks WHERE id = ? AND owner_id = ?",
            (task_id, owner_id),
        ).fetchone()
    finally:
        connection.close()

    if row:
        return row_to_task(row)

    return None

def get_agent_memory(
    agent: str,
    owner_id: str,
    limit: int = 5,
):
    connection = get_db()
    try:
        rows = connection.execute(
            """
            SELECT am.task_id, am.memory, am.created_at
            FROM agent_memory am
            INNER JOIN tasks t ON t.id = am.task_id
            WHERE am.agent = ?
              AND t.owner_id = ?
            ORDER BY am.id DESC
            LIMIT ?
            """,
            (agent, owner_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def save_agent_memory(agent: str, task_id: str, memory: str):
    if not memory:
        return

    connection = get_db()
    try:
        with connection:
            connection.execute(
                """
                INSERT INTO agent_memory
                (agent, task_id, memory)
                VALUES (?, ?, ?)
                """,
                (agent, task_id, memory),
            )
    finally:
        connection.close()


def save_execution_history(task_id: str, execution: dict):
    connection = get_db()
    try:
        with connection:
            connection.execute(
                """
                INSERT INTO execution_history
                (task_id, agent, attempt, provider, status, result, failure_analysis, recovery)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    execution.get("agent"),
                    execution.get("attempts", 1),
                    execution.get("provider"),
                    execution.get("status", "unknown"),
                    execution.get("result"),
                    json.dumps(execution.get("failure_analysis")) if execution.get("failure_analysis") else None,
                    execution.get("recovery"),
                ),
            )
    finally:
        connection.close()


# =========================
# Basic Endpoints
# =========================

@app.get("/")
def home():
    return {
        "message": "Nex AI Platform is running",
        "version": "0.3.0",
        "database": "SQLite"
    }


@app.get("/health")
def health():
    # This endpoint is public. Keep it limited to liveness information and
    # never disclose global customer or task metrics.
    return {"status": "healthy"}


# =========================
# Employee Endpoints
# =========================

@app.get("/employees")
def get_employees(customer: dict = Depends(get_current_customer)):
    return {
        "total_employees": len(employees_db),
        "employees": employees_db
    }


@app.post("/employees")
def create_employee(
    employee: Employee,
    customer: dict = Depends(get_current_customer),
):
    employees_db.append(employee)

    return {
        "message": "AI Employee created successfully",
        "employee": employee
    }


# =========================
# Planning Engine
# =========================

@app.post("/projects")
def create_project(
    request: ProjectCreate,
    customer: dict = Depends(get_current_customer)
):
    name = request.name.strip()
    goal = request.goal.strip()

    if not name or not goal:
        raise HTTPException(
            status_code=400,
            detail="Project name and goal are required"
        )

    project_id = f"PROJECT-{uuid.uuid4().hex[:12].upper()}"
    connection = get_db()
    try:
        connection.execute(
            """
            INSERT INTO projects (id, name, goal, status, owner_id)
            VALUES (?, ?, ?, 'active', ?)
            """,
            (project_id, name, goal, customer["id"])
        )
        connection.commit()
        row = connection.execute(
            "SELECT * FROM projects WHERE id = ? AND owner_id = ?",
            (project_id, customer["id"])
        ).fetchone()
    finally:
        connection.close()

    return {"status": "project_created", "project": dict(row)}


@app.get("/projects")
def get_projects(customer: dict = Depends(get_current_customer)):
    connection = get_db()
    try:
        rows = connection.execute(
            """
            SELECT p.*,
                COUNT(t.id) AS total_tasks,
                SUM(CASE WHEN t.status = 'completed' THEN 1 ELSE 0 END) AS completed_tasks
            FROM projects p
            LEFT JOIN tasks t
              ON t.project_id = p.id
             AND t.owner_id = p.owner_id
            WHERE p.owner_id = ?
            GROUP BY p.id
            ORDER BY p.created_at DESC
            """,
            (customer["id"],)
        ).fetchall()
    finally:
        connection.close()

    projects = []
    for row in rows:
        project = dict(row)
        project["completed_tasks"] = project["completed_tasks"] or 0
        projects.append(project)

    return {"total_projects": len(projects), "projects": projects}


@app.get("/projects/{project_id}")
def get_project(
    project_id: str,
    customer: dict = Depends(get_current_customer)
):
    connection = get_db()
    try:
        row = connection.execute(
            "SELECT * FROM projects WHERE id = ? AND owner_id = ?",
            (project_id, customer["id"])
        ).fetchone()

        if row is None:
            raise HTTPException(status_code=404, detail="Project not found")

        task_rows = connection.execute(
            """
            SELECT t.*
            FROM tasks t
            INNER JOIN projects p ON p.id = t.project_id
            WHERE t.project_id = ?
              AND t.owner_id = ?
              AND p.owner_id = ?
            ORDER BY t.rowid
            """,
            (project_id, customer["id"], customer["id"]),
        ).fetchall()
    finally:
        connection.close()

    tasks = [row_to_task(task_row) for task_row in task_rows]
    completed = sum(task.status == "completed" for task in tasks)

    return {
        "project": dict(row),
        "total_tasks": len(tasks),
        "completed_tasks": completed,
        "progress_percent": round(completed / len(tasks) * 100) if tasks else 0,
        "tasks": tasks
    }


@app.post("/research/report-plan")
def create_research_report_plan(
    request: PlanRequest,
    customer: dict = Depends(get_current_customer)
):
    goal = request.goal.strip() if isinstance(request.goal, str) else ""
    if not goal:
        raise HTTPException(status_code=422, detail="Research goal cannot be empty")

    planned_tasks = build_research_task_plan(goal)
    connection = get_db()
    created_tasks = []

    try:
        connection.execute("BEGIN IMMEDIATE")

        if request.project_id:
            project = connection.execute(
                "SELECT id FROM projects WHERE id = ? AND owner_id = ?",
                (request.project_id, customer["id"])
            ).fetchone()
            if project is None:
                raise HTTPException(status_code=404, detail="Project not found")

        rows = connection.execute(
            "SELECT id FROM tasks WHERE id LIKE 'TASK-%'"
        ).fetchall()

        numbers = []
        for row in rows:
            try:
                numbers.append(int(row["id"].split("-")[1]))
            except (IndexError, ValueError):
                continue

        first_number = max(numbers, default=0) + 1
        task_id_map = {
            i: f"TASK-{first_number + i - 1:03d}"
            for i in range(1, len(planned_tasks) + 1)
        }

        for index, item in enumerate(planned_tasks, start=1):
            dependencies = [
                task_id_map[int(dep)] for dep in item["dependencies"]
            ]
            task = Task(
                id=task_id_map[index],
                title=item["title"],
                description=item["description"],
                assigned_to=item["assigned_to"],
                status="pending",
                priority="medium",
                dependencies=dependencies,
                project_id=request.project_id,
                owner_id=customer["id"],
            )

            connection.execute(
                """
                INSERT INTO tasks
                (id, title, description, assigned_to, status, priority,
                 dependencies, result, approval_status, provider,
                 project_id, owner_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.id, task.title, task.description, task.assigned_to,
                    task.status, task.priority, json.dumps(task.dependencies),
                    task.result, task.approval_status, task.provider,
                    task.project_id, task.owner_id,
                ),
            )
            created_tasks.append(task)

        connection.commit()
    except HTTPException:
        connection.rollback()
        raise
    except Exception:
        connection.rollback()
        raise HTTPException(
            status_code=500,
            detail="Unable to create the research report plan",
        )
    finally:
        connection.close()

    return {
        "goal": goal,
        "status": "plan_created",
        "workflow": "research_to_report",
        "review_required": True,
        "ai_execution_started": False,
        "plan": {"total_tasks": len(created_tasks), "tasks": created_tasks},
    }


VALID_PLAN_AGENTS = {
    "researcher": "Researcher",
    "analyst": "Analyst",
    "writer": "Writer",
    "designer": "Designer",
    "reviewer": "Reviewer",
    "executor": "Executor",
}


def _strip_json_code_fences(raw_plan: str) -> str:
    text = raw_plan.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _has_dependency_cycle(task_deps: dict[int, list[int]]) -> bool:
    # 0 = unvisited, 1 = visiting, 2 = visited
    state = {node: 0 for node in task_deps}

    def dfs(node: int) -> bool:
        state[node] = 1
        for dep in task_deps[node]:
            if state[dep] == 1:
                return True
            if state[dep] == 0 and dfs(dep):
                return True
        state[node] = 2
        return False

    return any(state[node] == 0 and dfs(node) for node in task_deps)


@app.post("/plan")
def create_plan(
    request: PlanRequest,
    customer: dict = Depends(get_current_customer)
):
    goal = request.goal.strip() if isinstance(request.goal, str) else ""
    if not goal:
        raise HTTPException(status_code=422, detail="Goal cannot be empty")

    if request.project_id:
        connection = get_db()
        try:
            project = connection.execute(
                "SELECT id FROM projects WHERE id = ? AND owner_id = ?",
                (request.project_id, customer["id"])
            ).fetchone()
        finally:
            connection.close()

        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")

    try:
        raw_plan = generate_plan(goal)
        planned_tasks = json.loads(_strip_json_code_fences(raw_plan))
    except Exception:
        return {
            "goal": goal,
            "status": "planning_failed",
            "error": "AI planning failed due to an internal error.",
        }

    if not isinstance(planned_tasks, list) or not 3 <= len(planned_tasks) <= 7:
        return {"goal": goal, "status": "planning_failed", "error": "AI planner must return between 3 and 7 tasks"}

    task_count = len(planned_tasks)
    parsed_deps: dict[int, list[int]] = {}
    normalized_items = []

    for index, item in enumerate(planned_tasks, start=1):
        if not isinstance(item, dict):
            return {"goal": goal, "status": "planning_failed", "error": "AI planner returned an invalid task format"}

        required = ["title", "description", "assigned_to", "dependencies"]
        if not all(key in item for key in required):
            return {"goal": goal, "status": "planning_failed", "error": "AI planner returned an invalid task format"}

        title = item["title"].strip() if isinstance(item["title"], str) else ""
        description = item["description"].strip() if isinstance(item["description"], str) else ""
        assigned_raw = item["assigned_to"].strip().lower() if isinstance(item["assigned_to"], str) else ""
        assigned_to = VALID_PLAN_AGENTS.get(assigned_raw)

        if not title or not description or not assigned_to:
            return {"goal": goal, "status": "planning_failed", "error": "AI planner returned an invalid task format"}

        deps_raw = item["dependencies"]
        if not isinstance(deps_raw, list):
            return {"goal": goal, "status": "planning_failed", "error": "AI planner returned invalid dependency references"}

        dep_numbers: list[int] = []
        for dep in deps_raw:
            if isinstance(dep, bool):
                return {"goal": goal, "status": "planning_failed", "error": "AI planner returned invalid dependency references"}
            try:
                dep_num = int(dep)
            except (TypeError, ValueError):
                return {"goal": goal, "status": "planning_failed", "error": "AI planner returned invalid dependency references"}

            if not 1 <= dep_num <= task_count or dep_num == index:
                return {"goal": goal, "status": "planning_failed", "error": "AI planner returned invalid dependency references"}

            if dep_num not in dep_numbers:
                dep_numbers.append(dep_num)

        parsed_deps[index] = dep_numbers
        normalized_items.append({
            "title": title,
            "description": description,
            "assigned_to": assigned_to,
            "dependencies": dep_numbers,
        })

    if _has_dependency_cycle(parsed_deps):
        return {"goal": goal, "status": "planning_failed", "error": "AI planner returned cyclic task dependencies"}

    connection = get_db()
    created_tasks = []

    try:
        connection.execute("BEGIN IMMEDIATE")

        if request.project_id:
            project = connection.execute(
                "SELECT id FROM projects WHERE id = ? AND owner_id = ?",
                (request.project_id, customer["id"])
            ).fetchone()
            if project is None:
                raise HTTPException(status_code=404, detail="Project not found")

        existing_task_ids = connection.execute(
            "SELECT id FROM tasks WHERE id LIKE 'TASK-%'"
        ).fetchall()

        existing_numbers = []
        for row in existing_task_ids:
            try:
                existing_numbers.append(int(row["id"].split("-")[1]))
            except (IndexError, ValueError):
                continue

        next_task_number = max(existing_numbers, default=0) + 1
        task_id_map = {
            index: f"TASK-{next_task_number + index - 1:03d}"
            for index in range(1, task_count + 1)
        }

        for index, item in enumerate(normalized_items, start=1):
            dependencies = [task_id_map[dep] for dep in item["dependencies"]]
            task = Task(
                id=task_id_map[index],
                title=item["title"],
                description=item["description"],
                assigned_to=item["assigned_to"],
                status="pending",
                priority="medium",
                dependencies=dependencies,
                project_id=request.project_id,
                owner_id=customer["id"],
            )

            connection.execute(
                """
                INSERT INTO tasks
                (id, title, description, assigned_to, status, priority,
                 dependencies, result, approval_status, provider,
                 project_id, owner_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.id, task.title, task.description, task.assigned_to,
                    task.status, task.priority, json.dumps(task.dependencies),
                    task.result, task.approval_status, task.provider,
                    task.project_id, task.owner_id,
                ),
            )
            created_tasks.append(task)

        connection.commit()
    except HTTPException:
        connection.rollback()
        raise
    except Exception:
        connection.rollback()
        raise HTTPException(
            status_code=500,
            detail="Unable to create the workforce plan",
        )
    finally:
        connection.close()

    return {
        "goal": goal,
        "status": "plan_created",
        "plan": {
            "total_tasks": len(created_tasks),
            "tasks": created_tasks
        }
    }

@app.get("/tasks")
def get_tasks(customer: dict = Depends(get_current_customer)):
    connection = get_db()
    try:
        rows = connection.execute(
            "SELECT * FROM tasks WHERE owner_id = ? ORDER BY rowid",
            (customer["id"],)
        ).fetchall()
    finally:
        connection.close()

    tasks = [row_to_task(row) for row in rows]

    return {
        "total_tasks": len(tasks),
        "tasks": tasks
    }


@app.get("/tasks/{task_id}")
def get_task(
    task_id: str,
    customer: dict = Depends(get_current_customer)
):
    connection = get_db()
    try:
        row = connection.execute(
            "SELECT * FROM tasks WHERE id = ? AND owner_id = ?",
            (task_id, customer["id"])
        ).fetchone()
    finally:
        connection.close()

    if row is None:
        raise HTTPException(status_code=404, detail="Task not found")

    return row_to_task(row)


@app.get("/tasks/{task_id}/history")
def get_task_history(
    task_id: str,
    customer: dict = Depends(get_current_customer)
):
    connection = get_db()
    try:
        task = connection.execute(
            "SELECT id FROM tasks WHERE id = ? AND owner_id = ?",
            (task_id, customer["id"])
        ).fetchone()

        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")

        rows = connection.execute(
            """
            SELECT id, task_id, agent, attempt, provider, status,
                   result, failure_analysis, recovery, created_at
            FROM execution_history
            WHERE task_id = ?
            ORDER BY id DESC
            """,
            (task_id,),
        ).fetchall()
    finally:
        connection.close()

    return {
        "task_id": task_id,
        "total_executions": len(rows),
        "history": [dict(row) for row in rows],
    }


@app.get("/agents/{agent}/history")
def get_agent_history(
    agent: str,
    customer: dict = Depends(get_current_customer),
):
    connection = get_db()

    rows = connection.execute(
        """
        SELECT eh.id, eh.task_id, eh.agent, eh.attempt, eh.provider,
               eh.status, eh.result, eh.failure_analysis, eh.recovery, eh.created_at
        FROM execution_history eh
        INNER JOIN tasks t ON t.id = eh.task_id
        WHERE LOWER(eh.agent) = LOWER(?)
          AND t.owner_id = ?
        ORDER BY eh.id DESC
        """,
        (agent, customer["id"]),
    ).fetchall()

    connection.close()

    return {
        "agent": agent,
        "total_executions": len(rows),
        "history": [dict(row) for row in rows],
    }


@app.get("/agents/{agent}/memory")
def get_agent_memory_endpoint(
    agent: str,
    customer: dict = Depends(get_current_customer),
):
    memories = get_agent_memory(agent, owner_id=customer["id"])

    return {
        "agent": agent,
        "total_memories": len(memories),
        "memories": memories,
    }



@app.post("/tasks/{task_id}/execute")
def execute_task(
    task_id: str,
    customer: dict = Depends(get_current_customer),
):
    connection = get_db()
    try:
        row = connection.execute(
            "SELECT * FROM tasks WHERE id = ? AND owner_id = ?",
            (task_id, customer["id"]),
        ).fetchone()
    finally:
        connection.close()

    if not row:
        raise HTTPException(status_code=404, detail="Task not found")

    task = row_to_task(row)

    # Approval is enforced on the server. Unknown approval states also fail
    # closed rather than being treated as permission to execute.
    if task.approval_status == APPROVAL_AWAITING:
        raise HTTPException(
            status_code=409,
            detail="Task requires approval before execution",
        )

    if task.approval_status not in APPROVAL_EXECUTABLE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail="Task approval state does not permit execution",
        )

    # Fail closed if a dependency is missing, inaccessible, or incomplete.
    for dependency_id in task.dependencies:
        dependency = get_task_from_db_for_owner(
            dependency_id,
            customer["id"],
        )

        if dependency is None:
            raise HTTPException(
                status_code=409,
                detail="Task cannot execute because a dependency is unavailable",
            )

        if dependency.status != "completed":
            raise HTTPException(
                status_code=409,
                detail="Task is waiting for a dependency to complete",
            )

    # Atomically claim pending or failed tasks before starting AI execution.
    connection = get_db()
    try:
        with connection:
            cursor = connection.execute(
                """
                UPDATE tasks
                SET status = 'running'
                WHERE id = ?
                  AND owner_id = ?
                  AND status IN ('pending', 'failed')
                  AND approval_status IN (?, ?)
                """,
                (
                    task_id,
                    customer["id"],
                    APPROVAL_NOT_REQUIRED,
                    APPROVAL_APPROVED,
                ),
            )
            claimed = cursor.rowcount == 1
    finally:
        connection.close()

    if not claimed:
        latest_task = get_task_from_db_for_owner(task_id, customer["id"])
        raise HTTPException(
            status_code=409,
            detail={
                "error": "Task is already running or is not eligible for execution",
                "task_id": task_id,
                "status": latest_task.status if latest_task else "not_found",
            },
        )

    try:
        task.status = "running"

        # Gather completed dependency results for agent-to-agent context.
        previous_results = []

        # Retrieve recent memory for the assigned agent.
        agent_memories = get_agent_memory(
            task.assigned_to,
            owner_id=customer["id"],
        )

        memory_context = ""
        if agent_memories:
            memory_context = "\n\nRelevant previous agent memory:\n" + "\n\n".join(
                f"Memory from task {item['task_id']} ({item['created_at']}):\n{item['memory']}"
                for item in agent_memories
            )
        for dependency_id in task.dependencies:
            dependency = get_task_from_db_for_owner(dependency_id, customer["id"])

            if dependency and dependency.result:
                dependency_execution = {}
                try:
                    parsed_execution = json.loads(dependency.result)
                    if isinstance(parsed_execution, dict):
                        dependency_execution = parsed_execution
                        dependency_output = parsed_execution.get("result", dependency.result)
                    else:
                        dependency_output = dependency.result
                except (TypeError, json.JSONDecodeError):
                    dependency_output = dependency.result

                handoff_context = extract_handoff_context(dependency_output)

                # Pass Researcher source accessibility results downstream.
                if isinstance(dependency_execution, dict):
                    source_validation = dependency_execution.get("source_validation")
                    if source_validation:
                        handoff_context += (
                            "\n\nResearcher source accessibility validation (not factual verification):\n"
                            + json.dumps(source_validation, ensure_ascii=False, indent=2)
                        )

                previous_results.append(
                    f"Previous task {dependency.id} ({dependency.title}) handoff:\n"
                    f"{handoff_context}"
                )

        # Phase 3 agent execution.
        execution = execute_agent(
            task.assigned_to,
            task.title,
            task.description
            + ("\n\nContext from completed previous tasks:\n" + "\n\n".join(previous_results) if previous_results else "")
            + memory_context,
        )

        # Validate sources only for successfully completed Researcher tasks.
        if (
            execution.get("status") == "completed"
            and str(execution.get("agent", task.assigned_to)).strip().lower() == "researcher"
        ):
            execution["source_validation"] = validate_sources(
                execution.get("result", "")
            )

        task.result = json.dumps(execution)
        task.provider = execution.get("provider")
        save_execution_history(task.id, execution)
        if execution.get("status") == "completed":
            save_agent_memory(execution.get("agent", task.assigned_to), task.id, execution.get("result", ""))

        if execution["status"] == "completed":
            task.status = "completed"
        else:
            task.status = "failed"
        save_task(task)

        return {
            "message": "Task executed successfully" if task.status == "completed" else "Task execution failed",
            "task": task,
            "result": task.result
        }
    except Exception:
        task.status = "failed"
        task.result = json.dumps({
            "status": "failed",
            "result": "Task execution failed due to an internal error.",
        })
        save_task(task)
        raise HTTPException(
            status_code=500,
            detail="Task execution failed due to an internal error.",
        )



# =========================
# ============================
# Human Approval
# ============================

@app.post("/tasks/{task_id}/approve")
def approve_task(
    task_id: str,
    customer: dict = Depends(get_current_customer),
):
    connection = get_db()
    try:
        row = connection.execute(
            "SELECT * FROM tasks WHERE id = ? AND owner_id = ?",
            (task_id, customer["id"]),
        ).fetchone()
    finally:
        connection.close()

    if not row:
        raise HTTPException(status_code=404, detail="Task not found")

    task = row_to_task(row)

    if task.approval_status != "awaiting_approval" or task.status != "pending":
        raise HTTPException(
            status_code=409,
            detail="Task is not awaiting approval",
        )

    connection = get_db()
    try:
        with connection:
            cursor = connection.execute(
                """
                UPDATE tasks
                SET approval_status = 'approved'
                WHERE id = ?
                  AND owner_id = ?
                  AND approval_status = 'awaiting_approval'
                  AND status = 'pending'
                """,
                (task_id, customer["id"]),
            )
            if cursor.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail="Task state changed; approval was not applied",
                )
    finally:
        connection.close()

    return {
        "message": "Task approved",
        "task": get_task_from_db_for_owner(task_id, customer["id"]),
    }


@app.post("/tasks/{task_id}/reject")
def reject_task(
    task_id: str,
    customer: dict = Depends(get_current_customer),
):
    connection = get_db()
    try:
        row = connection.execute(
            "SELECT * FROM tasks WHERE id = ? AND owner_id = ?",
            (task_id, customer["id"]),
        ).fetchone()
    finally:
        connection.close()

    if not row:
        raise HTTPException(status_code=404, detail="Task not found")

    task = row_to_task(row)

    if task.approval_status != "awaiting_approval" or task.status != "pending":
        raise HTTPException(
            status_code=409,
            detail="Task is not awaiting approval",
        )

    connection = get_db()
    try:
        with connection:
            cursor = connection.execute(
                """
                UPDATE tasks
                SET approval_status = 'rejected', status = 'failed'
              WHERE id = ?
  AND owner_id = ?
  AND approval_status = 'awaiting_approval'
  AND status = 'pending'
                """,
                (task_id, customer["id"]),
            )
            if cursor.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail="Task state changed; rejection was not applied",
                )
    finally:
        connection.close()

    return {
        "message": "Task rejected",
        "task": get_task_from_db_for_owner(task_id, customer["id"]),
    }


# Workforce Status
# =========================

@app.get("/workforce")
def workforce_status(
    customer: dict = Depends(get_current_customer),
):

    connection = get_db()

    total = connection.execute(
        "SELECT COUNT(*) FROM tasks WHERE owner_id = ?",
        (customer["id"],),
    ).fetchone()[0]

    pending = connection.execute(
        "SELECT COUNT(*) FROM tasks WHERE owner_id = ? AND status = 'pending'",
        (customer["id"],),
    ).fetchone()[0]

    completed = connection.execute(
        "SELECT COUNT(*) FROM tasks WHERE owner_id = ? AND status = 'completed'",
        (customer["id"],),
    ).fetchone()[0]

    running = connection.execute(
        "SELECT COUNT(*) FROM tasks WHERE owner_id = ? AND status = 'running'",
        (customer["id"],),
    ).fetchone()[0]

    connection.close()

    return {
        "employees": len(employees_db),
        "tasks": {
            "total": total,
            "pending": pending,
            "running": running,
            "completed": completed
        },
        "database": "SQLite"
    }
@app.post("/workforce/run")
def run_workforce(customer: dict = Depends(get_current_customer)):
    executed = []
    failed = []
    blocked = []

    while True:
        progress = False
        tasks = get_tasks(customer)["tasks"]

        for task in tasks:
            if task.status != "pending":
                continue

            dependencies_ready = True

            for dependency_id in task.dependencies:
                dependency = get_task_from_db_for_owner(
                    dependency_id,
                    customer["id"],
                )

                if not dependency or dependency.status != "completed":
                    dependencies_ready = False
                    break

            if not dependencies_ready:
                continue

            execution_error_status = None

            try:
                execute_task(task.id, customer)
            except HTTPException as exc:
                execution_error_status = exc.status_code
            except Exception:
                execution_error_status = 500

            updated_task = get_task_from_db_for_owner(
                task.id,
                customer["id"],
            )

            if (
                execution_error_status is not None
                and updated_task
                and updated_task.status == "pending"
            ):
                approval_blocked = (
                    execution_error_status == 409
                    and updated_task.approval_status
                    not in APPROVAL_EXECUTABLE_STATUSES
                )

                if approval_blocked:
                    # A fail-closed approval gate must leave the task pending
                    # so it can be approved later.
                    continue

                connection = get_db()
                try:
                    connection.execute(
                        """
                        UPDATE tasks
                        SET status = 'failed'
                        WHERE id = ? AND owner_id = ? AND status = 'pending'
                        """,
                        (task.id, customer["id"]),
                    )
                    connection.commit()
                finally:
                    connection.close()

                updated_task = get_task_from_db_for_owner(
                    task.id,
                    customer["id"],
                )

            if updated_task:
                if updated_task.status == "completed":
                    executed.append(task.id)
                elif updated_task.status == "failed":
                    failed.append(task.id)

                if updated_task.status != "pending":
                    progress = True

        if not progress:
            break

    for task in get_tasks(customer)["tasks"]:
        if task.status == "pending":
            blocked.append(task.id)

    return {
        "message": "Workforce execution completed",
        "executed": executed,
        "failed": failed,
        "blocked": blocked,
    }


# NEX_COMPUTER_AGENT_API_V1

class ComputerOpenAppRequest(BaseModel):
    app: str = Field(min_length=1, max_length=64)


class AgentPairRequest(BaseModel):
    pairing_code: str = Field(min_length=32, max_length=128)
    device_id: str = Field(min_length=1, max_length=64)
    device_name: str = Field(min_length=1, max_length=100)


_computer_agent_service = None
_computer_agent_lock = threading.Lock()

_device_registry = None
_device_registry_lock = threading.Lock()


def get_device_registry():
    """Return the persistent device registry, failing closed if unconfigured."""
    global _device_registry

    if _device_registry is None:
        with _device_registry_lock:
            if _device_registry is None:
                rate_limit_secret = os.getenv("NEX_RATE_LIMIT_SECRET", "")
                if len(rate_limit_secret.encode("utf-8")) < 32:
                    raise HTTPException(
                        status_code=503,
                        detail="Device pairing service is not configured",
                    )

                database_path = os.path.join(
                    os.path.dirname(os.path.abspath(__file__)),
                    "computer_agent",
                    "device_data",
                    "devices.db",
                )

                try:
                    _device_registry = DeviceRegistry(
                        db_path=database_path,
                        pairing_ttl=300,
                        rate_limit_secret=rate_limit_secret,
                    )
                except (ValueError, PermissionError, OSError, RuntimeError, sqlite3.Error):
                    raise HTTPException(
                        status_code=503,
                        detail="Device pairing service is unavailable",
                    )

    return _device_registry


def get_computer_agent_service():
    """Create one persistent approval service per backend process."""
    global _computer_agent_service

    if _computer_agent_service is None:
        with _computer_agent_lock:
            if _computer_agent_service is None:
                _computer_agent_service = ComputerAgentService()

    return _computer_agent_service


def computer_agent_error(exc):
    message = str(exc)
    status = (
        404
        if "does not exist" in message.lower()
        or "unavailable" in message.lower()
        else 409
    )
    raise HTTPException(status_code=status, detail=message)


@app.post("/computer/actions/request", status_code=201)
def computer_request_action(
    request: ComputerOpenAppRequest,
    customer: dict = Depends(get_current_customer),
):
    if request.app not in LinuxDesktopAdapter.APP_ALLOWLIST:
        raise HTTPException(
            status_code=400,
            detail="Application is not in the permitted launch allowlist.",
        )

    service = get_computer_agent_service()

    try:
        approval = service.request_action(
            customer["id"],
            "open_app",
            ActionCategory.LOCAL,
            {"app": request.app},
        )
    except PolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return {
        "status": "approval_pending",
        "request_id": approval.request_id,
        "action": approval.action,
        "category": approval.category.value,
        "expires_at": approval.expires_at,
    }


@app.post("/computer/actions/{request_id}/approve")
def computer_approve_action(
    request_id: str,
    customer: dict = Depends(get_current_customer),
):
    service = get_computer_agent_service()

    try:
        service.approve_action(customer["id"], request_id)
    except PolicyError as exc:
        computer_agent_error(exc)

    return {"status": "approved", "request_id": request_id}


@app.post("/computer/actions/{request_id}/deny")
def computer_deny_action(
    request_id: str,
    customer: dict = Depends(get_current_customer),
):
    service = get_computer_agent_service()

    try:
        service.deny_action(customer["id"], request_id)
    except PolicyError as exc:
        computer_agent_error(exc)

    return {"status": "denied", "request_id": request_id}



# NEX_COMPUTER_EXECUTE_API_V1

@app.post("/computer/actions/{request_id}/execute")
async def computer_execute_action(
    request_id: str,
    request: ComputerOpenAppRequest,
    customer: dict = Depends(get_current_customer),
):
    if request.app not in LinuxDesktopAdapter.APP_ALLOWLIST:
        raise HTTPException(
            status_code=400,
            detail="Application is not in the permitted launch allowlist.",
        )

    service = get_computer_agent_service()

    try:
        result = await service.execute_approved_action(
            customer["id"],
            request_id,
            "open_app",
            ActionCategory.LOCAL,
            {"app": request.app},
        )
    except PolicyError as exc:
        computer_agent_error(exc)

    return {
        "status": "executed",
        "action": result.action,
        "message": result.message,
        "data": dict(result.data),
    }


@app.get("/computer/audit")
def computer_audit_events(
    customer: dict = Depends(get_current_customer),
):
    service = get_computer_agent_service()

    return {
        "events": service.audit_events(customer["id"])
    }


# NEX_DEVICE_PAIRING_API_V1

@app.post("/computer/agent/pairing-codes", status_code=201)
def create_agent_pairing_code(
    customer: dict = Depends(get_current_customer),
):
    registry = get_device_registry()

    try:
        allowed = registry.check_rate_limit(
            "pairing_create", customer["id"], limit=5, window_seconds=300
        )
        if not allowed:
            raise HTTPException(status_code=429, detail="Too many pairing requests")

        return registry.create_pairing_code(customer["id"])

    except HTTPException:
        raise
    except (RuntimeError, sqlite3.Error, OSError):
        raise HTTPException(
            status_code=503, detail="Device pairing service is unavailable"
        )


@app.post("/computer/agent/pair", status_code=201)
def pair_agent_device(
    request: AgentPairRequest,
    http_request: Request,
):
    registry = get_device_registry()

    client_host = (
        http_request.client.host
        if http_request.client is not None
        else "unknown"
    )

    try:
        # Count attempts before validating the pairing code.
        allowed = registry.check_rate_limit(
            "pairing_exchange", client_host, limit=10, window_seconds=300
        )
        if not allowed:
            raise HTTPException(status_code=429, detail="Too many pairing attempts")

        return registry.exchange_pairing_code(
            request.pairing_code,
            request.device_id,
            request.device_name,
        )

    except HTTPException:
        raise
    except DeviceRegistryError:
        raise HTTPException(
            status_code=401, detail="Invalid or expired pairing code"
        )
    except sqlite3.IntegrityError:
        raise HTTPException(
            status_code=409, detail="Device is already registered"
        )
    except (RuntimeError, sqlite3.Error, OSError):
        raise HTTPException(
            status_code=503, detail="Device pairing service is unavailable"
        )


@app.get("/computer/agent/devices")
def list_agent_devices(
    customer: dict = Depends(get_current_customer),
):
    try:
        devices = get_device_registry().list_devices(customer["id"])
        return {"devices": devices}
    except (RuntimeError, sqlite3.Error, OSError):
        raise HTTPException(
            status_code=503, detail="Device registry is unavailable"
        )



@app.delete("/computer/agent/devices/{device_record_id}")
async def revoke_agent_device(
    device_record_id: str,
    customer: dict = Depends(get_current_customer),
):
    try:
        revoked = get_device_registry().revoke_device(
            customer["id"], device_record_id
        )

        if not revoked:
            raise HTTPException(
                status_code=404,
                detail="Device not found or already revoked",
            )

        await _agent_connections.revoke(device_record_id)

        return {
            "status": "revoked",
            "device_record_id": device_record_id,
        }

    except HTTPException:
        raise
    except (RuntimeError, sqlite3.Error, OSError):
        raise HTTPException(
            status_code=503,
            detail="Device registry is unavailable",
        )



# NEX_COMPUTER_AGENT_WEBSOCKET_V1

# NEX_COMPUTER_AGENT_CONNECTION_MANAGER_V1


class AgentConnectionManager:
    """Manage authenticated device connections and correlated commands."""

    def __init__(self):
        self._connections = {}
        self._send_locks = {}
        self._pending = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _validate_command(command):
        if not isinstance(command, dict):
            raise ValueError("Command must be an object")

        if set(command) != {
            "type", "command_id", "action", "payload"
        }:
            raise ValueError("Invalid command fields")

        if command["type"] != "execute_command":
            raise ValueError("Invalid command type")

        command_id = command["command_id"]

        if not isinstance(command_id, str):
            raise ValueError("Invalid command ID")

        try:
            parsed_id = uuid.UUID(command_id)
        except (ValueError, AttributeError):
            raise ValueError("Invalid command ID") from None

        if str(parsed_id) != command_id or parsed_id.version != 4:
            raise ValueError("Command ID must be canonical UUIDv4")

        action = command["action"]

        if not isinstance(action, str):
            raise ValueError("Invalid command action")

        payload = command["payload"]

        if not isinstance(payload, dict):
            raise ValueError("Command payload must be an object")

        if action == "open_app":
            if set(payload) != {"app"}:
                raise ValueError("Invalid open_app payload")

            app = payload["app"]

            if not isinstance(app, str) or app not in LinuxDesktopAdapter.APP_ALLOWLIST:
                raise ValueError("Application is not allowed")

        elif action == "capture_screen":
            if payload:
                raise ValueError("capture_screen payload must be empty")

        else:
            raise ValueError("Unsupported command action")


    async def register(self, device, websocket, token):
        device_record_id = device["id"]

        async with self._lock:
            current_device = await asyncio.to_thread(
                get_device_registry().authenticate_device,
                token,
            )

            if (
                current_device is None
                or current_device["id"] != device_record_id
            ):
                return False

            self._connections.setdefault(
                device_record_id, set()
            ).add(websocket)

            self._send_locks.setdefault(websocket, asyncio.Lock())

            return True

    async def send_ws_json(self, websocket, payload):
        async with self._lock:
            send_lock = self._send_locks.setdefault(websocket, asyncio.Lock())
        async with send_lock:
            await websocket.send_json(payload)

    async def unregister(self, device_record_id, websocket):
        async with self._lock:
            connections = self._connections.get(device_record_id)

            if connections is not None:
                connections.discard(websocket)

                if not connections:
                    self._connections.pop(device_record_id, None)

            self._send_locks.pop(websocket, None)

            for key, pending in list(self._pending.items()):
                future, pending_websocket, _action = pending

                if (
                    key[0] == device_record_id
                    and pending_websocket is websocket
                ):
                    self._pending.pop(key, None)

                    if not future.done():
                        future.set_exception(
                            ConnectionError("Device disconnected")
                        )

    async def send_command(
        self, device_record_id, command, timeout_seconds=30
    ):
        """Send one command to exactly one active device connection."""

        self._validate_command(command)

        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not 0 < timeout_seconds <= 120
        ):
            raise ValueError("Invalid command timeout")

        key = (device_record_id, command["command_id"])

        async with self._lock:
            connections = self._connections.get(device_record_id, set())

            if len(connections) != 1:
                raise ConnectionError(
                    "Device must have exactly one active connection"
                )

            websocket = next(iter(connections))
            send_lock = self._send_locks.setdefault(
                websocket, asyncio.Lock()
            )

            if key in self._pending:
                raise ValueError("Duplicate pending command ID")

            future = asyncio.get_running_loop().create_future()

            self._pending[key] = (
                future,
                websocket,
                command["action"],
            )

        try:
            async with send_lock:
                await websocket.send_json(command)

            return await asyncio.wait_for(
                asyncio.shield(future),
                timeout=timeout_seconds,
            )

        finally:
            async with self._lock:
                pending = self._pending.get(key)

                if pending is not None and pending[0] is future:
                    self._pending.pop(key, None)

                if not future.done():
                    future.cancel()

    async def resolve_command(
        self, device_record_id, websocket, message
    ):
        """Resolve a result only from the exact connection assigned the command."""

        if not isinstance(message, dict):
            return False

        if set(message) != {
            "type", "command_id", "action", "success", "message"
        }:
            return False

        if message.get("type") != "command_result":
            return False

        command_id = message.get("command_id")
        if not isinstance(command_id, str):
            return False

        try:
            parsed_id = uuid.UUID(command_id)
        except (ValueError, AttributeError):
            return False

        if str(parsed_id) != command_id or parsed_id.version != 4:
            return False

        if type(message.get("success")) is not bool:
            return False

        result_message = message.get("message")
        if not isinstance(result_message, str) or len(result_message) > 1000:
            return False

        key = (device_record_id, command_id)

        async with self._lock:
            pending = self._pending.get(key)

            if pending is None:
                return False

            future, assigned_websocket, action = pending

            if future.done():
                return False

            if assigned_websocket is not websocket:
                return False

            connections = self._connections.get(device_record_id, set())
            if websocket not in connections:
                return False

            if message.get("action") != action:
                return False

            future.set_result(message)
            return True

    async def fail_pending(self, device_record_id, reason):
        """Fail all pending commands for one device."""

        async with self._lock:
            for key, pending in list(self._pending.items()):
                if key[0] != device_record_id:
                    continue

                future, _websocket, _action = pending
                self._pending.pop(key, None)

                if not future.done():
                    future.set_exception(ConnectionError(reason))

    async def revoke(self, device_record_id):
        async with self._lock:
            connections = list(
                self._connections.pop(device_record_id, set())
            )

            for websocket in connections:
                self._send_locks.pop(websocket, None)

            for key, pending in list(self._pending.items()):
                if key[0] == device_record_id:
                    future, _websocket, _action = pending
                    self._pending.pop(key, None)

                    if not future.done():
                        future.set_exception(
                            ConnectionError("Device revoked")
                        )

        # Network operations happen outside the manager lock.
        for websocket in connections:
            try:
                await websocket.send_json({
                    "type": "device_revoked",
                    "reason": "Device access revoked by owner",
                })
            except Exception:
                pass

            try:
                await websocket.close(
                    code=4410,
                    reason="Device revoked",
                )
            except Exception:
                pass


_agent_connections = AgentConnectionManager()




AGENT_WS_MAX_MESSAGE_BYTES = 64 * 1024
AGENT_WS_HELLO_TIMEOUT = 10
AGENT_WS_HEARTBEAT_INTERVAL = 20
AGENT_WS_HEARTBEAT_TIMEOUT = 45


@app.websocket("/computer/agent/ws")
async def computer_agent_websocket(websocket: WebSocket):
    # Authenticate using the dedicated device token.
    # No customer JWT or global API key is used by the Local Agent.
    authorization = websocket.headers.get("authorization", "")
    scheme, separator, token = authorization.partition(" ")

    if scheme.lower() != "bearer" or not separator or not token:
        await websocket.close(code=4401)
        return

    try:
        device = await asyncio.to_thread(
            get_device_registry().authenticate_device,
            token,
        )
    except Exception:
        await websocket.close(code=1011)
        return

    if device is None:
        await websocket.close(code=4401)
        return

    await websocket.accept()

    async def receive_text_message(timeout_seconds: int):
        message = await asyncio.wait_for(
            websocket.receive(),
            timeout=timeout_seconds,
        )

        if message.get("type") == "websocket.disconnect":
            raise WebSocketDisconnect(
                code=message.get("code", 1000)
            )

        if message.get("type") != "websocket.receive":
            return None

        raw = message.get("text")

        # Reject binary frames.
        if not isinstance(raw, str):
            return None

        if len(raw.encode("utf-8")) > AGENT_WS_MAX_MESSAGE_BYTES:
            return "TOO_LARGE"

        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None

        if not isinstance(parsed, dict):
            return None

        return parsed

    try:
        # First message must be agent_hello.
        try:
            hello = await receive_text_message(
                AGENT_WS_HELLO_TIMEOUT
            )
        except asyncio.TimeoutError:
            await websocket.close(code=4408)
            return

        if hello == "TOO_LARGE":
            await websocket.close(code=4409)
            return

        if not isinstance(hello, dict):
            await websocket.close(code=4400)
            return

        if hello.get("type") != "agent_hello":
            await websocket.close(code=4400)
            return

        if type(hello.get("protocol_version")) is not int:
            await websocket.close(code=4406)
            return

        if hello["protocol_version"] != 1:
            await websocket.close(code=4406)
            return

        if hello.get("device_id") != device["device_id"]:
            await websocket.close(code=4403)
            return

        if not isinstance(hello.get("capabilities"), dict):
            await websocket.close(code=4400)
            return

        registered = await _agent_connections.register(
            device, websocket, token
        )

        if not registered:
            await websocket.close(
                code=4410,
                reason="Device revoked",
            )
            return


        await _agent_connections.send_ws_json(websocket, {
            "type": "server_status",
            "status": "connected",
            "protocol_version": 1,
        })

        # Continuous single-reader loop for heartbeat and command results.
        loop = asyncio.get_running_loop()
        next_ping_at = loop.time()
        pending_ping_id = None
        ping_sent_at = None

        while True:
            now = loop.time()

            # Enforce heartbeat response deadline.
            if (
                pending_ping_id is not None
                and now - ping_sent_at >= AGENT_WS_HEARTBEAT_TIMEOUT
            ):
                await websocket.close(code=4408)
                return

            # Send the next heartbeat when due.
            if (
                pending_ping_id is None
                and now >= next_ping_at
            ):
                pending_ping_id = str(uuid.uuid4())
                ping_sent_at = loop.time()

                await _agent_connections.send_ws_json(websocket, {
                    "type": "ping",
                    "id": pending_ping_id,
                })

            # Wait only until the next heartbeat event/deadline.
            if pending_ping_id is not None:
                receive_timeout = max(
                    0.001,
                    AGENT_WS_HEARTBEAT_TIMEOUT
                    - (loop.time() - ping_sent_at),
                )
            else:
                receive_timeout = max(
                    0.001,
                    next_ping_at - loop.time(),
                )

            try:
                message = await receive_text_message(receive_timeout)
            except asyncio.TimeoutError:
                continue

            if message == "TOO_LARGE":
                await websocket.close(code=4409)
                return

            if not isinstance(message, dict):
                await websocket.close(code=4400)
                return

            message_type = message.get("type")

            if message_type == "pong":
                if (
                    pending_ping_id is None
                    or message.get("id") != pending_ping_id
                ):
                    await websocket.close(code=4403)
                    return

                pending_ping_id = None
                ping_sent_at = None
                next_ping_at = (
                    loop.time() + AGENT_WS_HEARTBEAT_INTERVAL
                )

            elif message_type == "command_result":
                resolved = await _agent_connections.resolve_command(
                    device["id"],
                    websocket,
                    message,
                )

                if not resolved:
                    await websocket.close(code=4403)
                    return

            else:
                await websocket.close(code=4400)
                return


    except WebSocketDisconnect:
        return

    except Exception:
        # Do not expose credentials or raw messages.
        try:
            await websocket.close(code=1011)
        except Exception:
            pass

    finally:
        await _agent_connections.unregister(
            device["id"], websocket
        )
