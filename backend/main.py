from agent_executor import execute_agent, generate_plan
from research_report import build_research_task_plan
import accounts
import phase4_agent
from billing import PUBLIC_ROUTES as BILLING_PUBLIC_ROUTES
from billing import router as billing_router
import first_task
import legal
import observability
import platform_overview
import support
import team
import workspace
from knowledge import router as knowledge_router
from workforce import api as workforce_api
import spending
from model_api import router as model_router
from model_gateway import server_rates
from workforce.app_sign_in import CLIENT_PATH
from workforce.automation_api import HOOKS
from workforce.automation_api import router as automation_router
from workforce.connection_api import router as connection_router
from workforce.engine import Execution, schedule
from workforce.store import Workforce
from workforce.computer_api import router as computer_work_router
from workforce.computer_work import Link as ComputerLink
from workforce.worker import WorkflowWorker
from auth import decode_access_token
from database import identity
from security import BodyLimit, allowed_browser_request, api_path, cors_origins, observation_upload, security_log
from contextlib import asynccontextmanager, closing, contextmanager
from database import Database
from database.repositories import Agents, Customers, History, Memory, Projects, Conflict, NotFound
from database.tasks import Tasks, recover_interrupted
from models import Task
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from starlette.middleware.trustedhost import TrustedHostMiddleware
import jwt
import logging
import os
import secrets
import time
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Optional
import threading

from computer_agent.service import ComputerAgentService
from computer_agent.approval_store import PersistentApprovalManager
from computer_agent.permissions import ActionCategory, PolicyError
from computer_agent.runtime.linux_adapter import LinuxDesktopAdapter
from computer_agent.device_registry import DeviceRegistry, DeviceRegistryError
from computer_agent.automation import (
    AutomationStore,
    CAPABILITIES as COMPUTER_CAPABILITIES,
    make_envelope as make_computer_envelope,
    validate_envelope as validate_computer_envelope,
)
from computer_agent.api import create_router as computer_agent_router
from computer_agent.dispatch import CommandDispatcher
from nex_config import validate_startup_config
import sqlite3
import uuid
import json
import asyncio
from fastapi import WebSocket, WebSocketDisconnect

log = logging.getLogger("nex.server")


@asynccontextmanager
async def lifespan(app):
    with observability.recording(DATABASE):
        async with running():
            yield


@asynccontextmanager
async def running():
    global _device_registry, _computer_agent_service, _workflow_worker
    settings = validate_startup_config(database_path=DATABASE)
    legal.start()
    db = database()
    with db.exclusive():
        initialize_storage(db)
        _workflow_worker = WorkflowWorker(
            database, execute_agent, _agent_connections.connected,
            concurrency=settings.worker_concurrency,
            max_concurrent_workflows=settings.max_concurrent_workflows,
            link=ComputerLink(asyncio.get_running_loop(), _computer_commands),
        )
        # The last SQLite close removes -wal and -shm. Read-only systemd
        # health/backup jobs can't recreate them when the app is idle. Keep
        # them available without holding a read transaction across requests.
        with closing(db.connect()) as wal_anchor:
            wal_anchor.execute("PRAGMA query_only = ON")
            _workflow_worker.start()
            try:
                yield
            finally:
                _workflow_worker.stop()
                _workflow_worker = None
                _device_registry = None
                _computer_agent_service = None


app = FastAPI(
    title="Nex AI Platform",
    version="0.3.0",
    lifespan=lifespan,
    description="Nex AI task planning and execution API"
)

_workflow_worker = None


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # Even the field name of an unexpected key can contain sensitive input.
    return JSONResponse(status_code=422, content={"detail": [
        {"type": error["type"], "loc": error["loc"][:1], "msg": "Invalid request data"}
        for error in exc.errors()[:10]
    ]})

browser_origins = cors_origins()
app.add_middleware(BodyLimit)
app.add_middleware(
    CORSMiddleware,
    allow_origins=browser_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)
_trusted_hosts = tuple(
    item.strip().lower() for item in os.getenv("NEX_TRUSTED_HOSTS", "").split(",")
    if item.strip()
)
if _trusted_hosts:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(_trusted_hosts))


@app.middleware("http")
async def api_key_auth(request: Request, call_next):
    if not allowed_browser_request(request, browser_origins):
        return JSONResponse({"detail": "Untrusted origin"}, 403)
    path = api_path(request.scope)
    if request.method == "OPTIONS" or path in {
        "/health", "/legal", "/computer/agent/pair", *BILLING_PUBLIC_ROUTES,
    }:
        return await call_next(request)

    mode = os.getenv("NEX_ENV", "production").strip().lower()

    if mode not in {"development", "production", "staging", "testing"}:
        return JSONResponse(
            status_code=503,
            content={"detail": "Invalid server environment configuration"},
        )

    if observation_upload(request.scope):
        # Device-only endpoint. It checks the credential and executing capture
        # before processing any image, and rechecks the grant before storage.
        if (len(request.headers.getlist("x-device-credential")) != 1
                or "authorization" in request.headers or "x-api-key" in request.headers
                or "origin" in request.headers):
            return JSONResponse({"detail": "Device authentication required"}, 401)
        return await call_next(request)
    if path.startswith("/computer/agent/") and (
        mode == "development" or "x-api-key" in request.headers
    ):
        try:
            phase4_agent.require_service_key(request)
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, exc.status_code)
        limited = phase4_agent._agent_http_rate_limit_response(request)
        if limited is not None:
            return limited

    if path.startswith(HOOKS):
        # Other systems hold a key for one automation and no customer or service credential.
        if request.method != "POST" or any(name in request.headers for name in (
                "authorization", "x-api-key", "x-device-credential", "origin")):
            return JSONResponse({"detail": "Only the key of this automation is accepted"}, 401)
        return await call_next(request)
    if mode == "development" or path in accounts.PUBLIC_AUTH or path == CLIENT_PATH:
        return await call_next(request)
    if path not in {"/", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}:
        # Protected routes independently authenticate the current DB session.
        if not request.headers.get("authorization", "").lower().startswith("bearer "):
            return JSONResponse({"detail": "Authentication required"}, 401)
        return await call_next(request)

    api_key = os.getenv("NEX_API_KEY", "")
    if not api_key:
        return JSONResponse(
            status_code=503,
            content={"detail": "API authentication is not configured"},
        )

    provided_key = request.headers.get("X-API-Key", "")
    if not secrets.compare_digest(provided_key.encode(), api_key.encode()):
        return JSONResponse(
            status_code=401,
            content={"detail": "Missing or invalid API key"},
        )

    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)

    if response.status_code in (401, 403, 429):
        route = getattr(request.scope.get("route"), "path", "middleware")
        security_log.info("Access denied: status=%d route=%s", response.status_code, route)
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    )
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.url.scheme == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000"

    return response


# The last one added is the outermost: nothing fails without a line in the log.
app.add_middleware(observability.Requests)


# =========================
# Customer Authentication Helpers
# =========================

customer_bearer = HTTPBearer(auto_error=False)

def get_current_customer(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(customer_bearer),
):
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Authentication required")

    try:
        claims = decode_access_token(credentials.credentials)
    except (jwt.InvalidTokenError, RuntimeError, ValueError, TypeError, OverflowError):
        raise HTTPException(status_code=401, detail="Invalid or expired access token") from None

    with database().transaction() as connection:
        customer = identity.authenticate(connection, claims)
        if not customer:
            raise HTTPException(401, "Invalid or expired session")
        # Store the route template, never user-supplied paths or query strings.
        connection.execute("""
            INSERT INTO api_usage(owner_id,method,route) VALUES (?,?,?)
            ON CONFLICT(owner_id,day,method,route) DO UPDATE SET requests=requests+1
        """, (customer["id"], request.method, request.scope["route"].path))
    return customer


# =========================
# Database
# =========================

DATABASE = os.getenv("NEX_DATABASE_PATH") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "workforce.db"
)


def database():
    return Database(DATABASE)


def get_db():
    return database().connect()


def create_access_token(customer_id):
    """Issue a session-bound access token for trusted internal callers."""
    with database().transaction() as conn:
        return identity.start_session(conn, customer_id)["access_token"]


def initialize_storage(db):
    db.initialize()
    with db.transaction() as connection:
        phase4_agent.recover_interrupted(connection)
        return recover_interrupted(connection)


def init_db():
    db = database()
    with db.exclusive():
        return initialize_storage(db)


@contextmanager
def repository(kind, customer, *, write=False):
    db = database()
    try:
        with (db.transaction() if write else db.read()) as connection:
            account = Customers(connection).get(customer["id"])
            if not identity.enabled(account):
                raise HTTPException(401, "Invalid or inactive account")
            if write and "session_id" in customer:
                accounts.recheck(connection, customer)
            yield kind(connection, customer["id"])
    except NotFound as exc:
        raise HTTPException(404, exc.args[0]) from None
    except Conflict as exc:
        raise HTTPException(409, exc.args[0]) from None


# =========================
# Data Models
# =========================

class Employee(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    role: str = Field(min_length=1, max_length=200)
    goal: str = Field(min_length=1, max_length=8000)


class PlanRequest(BaseModel):
    goal: str = Field(max_length=16000)
    project_id: Optional[str] = Field(default=None, max_length=128)


class ProjectCreate(BaseModel):
    name: str = Field(max_length=200)
    goal: str = Field(max_length=16000)


# =========================
# Helper Functions
# =========================

def save_task(task: Task):
    with database().transaction() as connection:
        Tasks(connection, task.owner_id).create(task)


def get_task_from_db_for_owner(task_id: str, owner_id: str):
    with database().read() as connection:
        try:
            return Tasks(connection, owner_id).get(task_id)
        except NotFound:
            return None


def get_agent_memory(
    agent: str,
    owner_id: str,
    limit: int = 5,
):
    with database().read() as connection:
        return Memory(connection, owner_id).recent(agent, limit)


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
    with repository(Agents, customer) as agents:
        employees = agents.list()
    return {
        "total_employees": len(employees),
        "employees": employees
    }


@app.post("/employees")
def create_employee(
    employee: Employee,
    customer: dict = Depends(get_current_customer),
):
    employee.name = employee.name.strip()
    if not all(field.strip() for field in (employee.name, employee.role, employee.goal)):
        raise HTTPException(422, "Employee name, role and goal are required")
    try:
        with repository(Agents, customer, write=True) as agents:
            if len(agents.list()) >= 100:
                raise HTTPException(409, "Workspace agent limit reached")
            agents.create(employee.name, employee.role, employee.goal)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Employee already exists") from None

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
    with repository(Projects, customer, write=True) as projects:
        row = projects.create(project_id, name, goal)

    return {"status": "project_created", "project": row}


@app.get("/projects")
def get_projects(customer: dict = Depends(get_current_customer)):
    with repository(Projects, customer) as repo:
        projects = repo.list()

    return {"total_projects": len(projects), "projects": projects}


@app.get("/projects/{project_id}")
def get_project(
    project_id: str,
    customer: dict = Depends(get_current_customer)
):
    with repository(Projects, customer) as projects:
        row = projects.get(project_id)
        tasks = Tasks(projects.conn, customer["id"]).list(project_id)
    completed = sum(task.status == "completed" for task in tasks)

    return {
        "project": dict(row),
        "total_tasks": len(tasks),
        "completed_tasks": completed,
        "progress_percent": round(completed / len(tasks) * 100) if tasks else 0,
        "tasks": tasks
    }


def persist_plan(customer, items, project_id, label):
    try:
        with repository(Tasks, customer, write=True) as tasks:
            agents = Agents(tasks.conn, tasks.owner_id)
            for item in items:
                agents.ensure_planning_role(item["assigned_to"])
            plan = tasks.create_plan(items, project_id)
            workforce = Workforce(tasks.conn, tasks.owner_id)
            for task in plan:
                workforce.message(task.id, "Planner", task.assigned_to, "assignment", task.title)
            return plan
    except HTTPException:
        raise
    except Exception:
        log.exception("A plan could not be stored")
        raise HTTPException(500, f"Unable to create the {label} plan") from None


@app.post("/research/report-plan")
def create_research_report_plan(
    request: PlanRequest,
    customer: dict = Depends(get_current_customer)
):
    goal = request.goal.strip() if isinstance(request.goal, str) else ""
    if not goal:
        raise HTTPException(status_code=422, detail="Research goal cannot be empty")

    planned_tasks = build_research_task_plan(goal)
    created_tasks = persist_plan(customer, planned_tasks, request.project_id, "research report")

    return {
        "goal": goal,
        "status": "plan_created",
        "workflow": "research_to_report",
        "review_required": True,
        "ai_execution_started": False,
        "plan": {"total_tasks": len(created_tasks), "tasks": created_tasks},
    }


VALID_PLAN_AGENTS = {
    "planner": "Planner",
    "computer agent": "Computer Agent",
    "computer_agent": "Computer Agent",
    "researcher": "Researcher",
    "analyst": "Analyst",
    "writer": "Writer",
    "designer": "Designer",
    "reviewer": "Reviewer",
    "executor": "Executor",
    "developer": "Developer",
    "qa engineer": "QA Engineer",
    "project manager": "Project Manager",
    "marketer": "Marketer",
    "sales": "Sales",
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

    if request.project_id is not None:
        with repository(Projects, customer) as projects:
            projects.get(request.project_id)

    try:
        def observe(info):
            with repository(Workforce, customer, write=True) as repo:
                repo.call("Planner", info)

        with spending.metered(
                database(), customer["id"], "Planner", server_rates(), len(goal) // 4 + 500, 2048) as meter:
            raw_plan = generate_plan(goal, observe=lambda info: observe(meter.observe(info)))
        planned_tasks = json.loads(_strip_json_code_fences(raw_plan))
    except HTTPException:
        raise
    except spending.SpendingLimit as exc:
        return {"goal": goal, "status": "planning_failed", "error": str(exc)}
    except Exception:
        log.exception("AI planning failed")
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
            if type(dep) not in (int, str):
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

    created_tasks = persist_plan(customer, normalized_items, request.project_id, "workforce")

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
    with repository(Tasks, customer) as repo:
        tasks = repo.list()

    return {
        "total_tasks": len(tasks),
        "tasks": tasks
    }


@app.get("/tasks/{task_id}")
def get_task(
    task_id: str,
    customer: dict = Depends(get_current_customer)
):
    with repository(Tasks, customer) as repo:
        return repo.get(task_id)


@app.get("/tasks/{task_id}/history")
def get_task_history(
    task_id: str,
    customer: dict = Depends(get_current_customer)
):
    with repository(History, customer) as history:
        rows = history.for_task(task_id)

    return {
        "task_id": task_id,
        "total_executions": len(rows),
        "history": rows,
    }


@app.get("/agents/{agent}/history")
def get_agent_history(
    agent: str,
    customer: dict = Depends(get_current_customer),
):
    with repository(History, customer) as history:
        rows = history.for_agent(agent)

    return {
        "agent": agent,
        "total_executions": len(rows),
        "history": rows,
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
    with repository(Workforce, customer, write=True) as repo:
        work = repo.start(task_id)
    return Execution(
        database(), customer, work, execute_agent, _agent_connections.connected,
        _workflow_worker.link if _workflow_worker else None,
    ).execute()


# ============================
# Human Approval
# ============================

@app.post("/tasks/{task_id}/approve")
def approve_task(
    task_id: str,
    customer: dict = Depends(get_current_customer),
):
    with repository(Tasks, customer, write=True) as tasks:
        task = tasks.decide(task_id, approve=True)

    return {
        "message": "Task approved",
        "task": task,
    }


@app.post("/tasks/{task_id}/reject")
def reject_task(
    task_id: str,
    customer: dict = Depends(get_current_customer),
):
    with repository(Tasks, customer, write=True) as tasks:
        task = tasks.decide(task_id, approve=False)

    return {
        "message": "Task rejected",
        "task": task,
    }


# Workforce Status
# =========================

@app.get("/workforce")
def workforce_status(
    customer: dict = Depends(get_current_customer),
):

    with repository(Tasks, customer) as tasks:
        counts = tasks.counts()
        employees = Agents(tasks.conn, customer["id"]).list()

    return {
        "employees": len(employees),
        "tasks": counts,
        "database": "SQLite"
    }


@app.post("/workforce/run")
def run_workforce(customer: dict = Depends(get_current_customer), options: workforce_api.Run | None = None):
    return schedule(database(), customer, execute_task, **(options or workforce_api.Run()).model_dump())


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
_automation_store = None
_automation_store_lock = threading.Lock()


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

                try:
                    _device_registry = DeviceRegistry(
                        database=database(),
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
                _computer_agent_service = ComputerAgentService(
                    approval_manager=PersistentApprovalManager(database=database())
                )

    return _computer_agent_service


def get_automation_store():
    global _automation_store
    if _automation_store is None:
        with _automation_store_lock:
            if _automation_store is None:
                _automation_store = AutomationStore(database)
    return _automation_store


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

    except DeviceRegistryError:
        raise HTTPException(401, "Invalid or inactive account") from None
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
    request: Request,
    customer: dict = Depends(get_current_customer),
):
    if phase4_agent.use_phase4_listing(request):
        return phase4_agent.list_agent_devices(customer)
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
        self._online = frozenset()
        self._send_locks = {}
        self._pending = {}
        self._cancelled_before_send = {}
        self._owners = {}
        self._lock = asyncio.Lock()

    def _prune_cancelled_commands(self):
        now = time.monotonic()
        for key, expires_at in tuple(self._cancelled_before_send.items()):
            if expires_at <= now:
                self._cancelled_before_send.pop(key, None)

    def connected(self, device_record_id):
        """Read-only presence snapshot for workers; command dispatch stays on the event loop."""
        return device_record_id in self._online

    @staticmethod
    def _validate_command(command):
        if isinstance(command, dict) and command.get("protocol_version") == 2:
            validate_computer_envelope(
                command,
                owner_id=command.get("customer_id"),
                device_record_id=command.get("device_record_id"),
            )
            return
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
            self._owners[device_record_id] = device["owner_id"]
            self._online = frozenset(self._connections)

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
                    owner_id = self._owners.pop(device_record_id, None)
                    self._online = frozenset(self._connections)
                else:
                    owner_id = None
            else:
                owner_id = None

            self._send_locks.pop(websocket, None)

            for key, pending in list(self._pending.items()):
                future, pending_websocket, _action, _sent = pending

                if (
                    key[0] == device_record_id
                    and pending_websocket is websocket
                ):
                    self._pending.pop(key, None)

                    if not future.done():
                        future.set_exception(
                            ConnectionError("Device disconnected")
                        )
        if owner_id:
            try:
                await asyncio.to_thread(
                    get_device_registry().connection_event,
                    owner_id, device_record_id, "offline",
                )
            except Exception:
                pass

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

        if command.get("protocol_version") == 2:
            owner_id = self._owners.get(device_record_id)
            if owner_id is None or command.get("device_record_id") != device_record_id:
                raise ValueError("Device command is not bound to its authenticated connection")
            validate_computer_envelope(
                command, owner_id=owner_id, device_record_id=device_record_id,
            )

        key = (device_record_id, command["command_id"])

        async with self._lock:
            self._prune_cancelled_commands()
            if key in self._cancelled_before_send:
                self._cancelled_before_send.pop(key, None)
                raise ConnectionError("Computer command was cancelled before dispatch")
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
                False,
            )

        async def send_and_wait():
            async with send_lock:
                async with self._lock:
                    self._prune_cancelled_commands()
                    if key in self._cancelled_before_send:
                        self._cancelled_before_send.pop(key, None)
                        self._pending.pop(key, None)
                        raise ConnectionError(
                            "Computer command was cancelled before dispatch"
                        )
                    pending = self._pending.get(key)
                    if pending is None or pending[0] is not future:
                        raise ConnectionError("Computer command was cancelled")
                    self._pending[key] = (
                        future, websocket, command["action"], True,
                    )
                await websocket.send_json(command)
            return await asyncio.shield(future)

        try:
            return await asyncio.wait_for(
                send_and_wait(),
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

        legacy_fields = {"type", "command_id", "action", "success", "message"}
        command_fields = {
            "type", "command_id", "action", "success", "result", "error",
        }
        if set(message) not in (legacy_fields, command_fields):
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

        if set(message) == legacy_fields:
            result_message = message.get("message")
            if not isinstance(result_message, str) or len(result_message) > 1000:
                return False
        else:
            result = message.get("result")
            error = message.get("error")
            try:
                packed_result = json.dumps(
                    result, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
                )
            except (TypeError, ValueError, RecursionError):
                return False
            if (not isinstance(result, dict)
                    or len(packed_result.encode("utf-8")) > 48 * 1024
                    or (error is not None and (not isinstance(error, str) or len(error) > 500))):
                return False

        key = (device_record_id, command_id)

        async with self._lock:
            pending = self._pending.get(key)

            if pending is None:
                return False

            future, assigned_websocket, action, _sent = pending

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

                future, _websocket, _action, _sent = pending
                self._pending.pop(key, None)

                if not future.done():
                    future.set_exception(ConnectionError(reason))

    async def revoke(self, device_record_id):
        async with self._lock:
            connections = list(
                self._connections.pop(device_record_id, set())
            )
            self._owners.pop(device_record_id, None)
            self._online = frozenset(self._connections)

            for websocket in connections:
                self._send_locks.pop(websocket, None)

            for key, pending in list(self._pending.items()):
                if key[0] == device_record_id:
                    future, _websocket, _action, _sent = pending
                    self._pending.pop(key, None)

                    if not future.done():
                        future.set_exception(
                            ConnectionError("Device revoked")
                        )

        # Network operations happen outside the manager lock.
        for websocket in connections:
            try:
                await self.send_ws_json(websocket, {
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

    async def cancel_command(self, device_record_id, command_id):
        key = (device_record_id, command_id)
        async with self._lock:
            self._prune_cancelled_commands()
            pending = self._pending.get(key)
            if pending is None:
                self._cancelled_before_send[key] = time.monotonic() + 130
                return True
            _future, websocket, _action, sent = pending
            if not sent:
                self._cancelled_before_send[key] = time.monotonic() + 130
                return True
        await self.send_ws_json(websocket, {
            "type": "cancel_command", "command_id": command_id,
        })
        return True

    async def notify_owner(self, owner_id, message):
        async with self._lock:
            targets = [
                websocket
                for device_id, connections in self._connections.items()
                if self._owners.get(device_id) == owner_id
                for websocket in connections
            ]
        for websocket in targets:
            try:
                await self.send_ws_json(websocket, message)
            except Exception:
                pass
        return len(targets)


_agent_connections = AgentConnectionManager()
_computer_commands = CommandDispatcher(
    database, get_automation_store, get_computer_agent_service, _agent_connections,
)
app.include_router(accounts.router(database, get_current_customer, _agent_connections.revoke))
app.include_router(billing_router(database, get_current_customer))
app.include_router(workspace.router(database, get_current_customer))
app.include_router(team.router(database, get_current_customer))
app.include_router(first_task.router(database, get_current_customer))
app.include_router(legal.router(database, get_current_customer))
app.include_router(support.router(database, get_current_customer))
app.include_router(platform_overview.router(database, get_current_customer))
app.include_router(observability.router(lambda: DATABASE, get_current_customer))
app.include_router(workforce_api.router(repository, get_current_customer, database))
app.include_router(model_router(database, get_current_customer, repository))
app.include_router(connection_router(database, get_current_customer, repository))
app.include_router(automation_router(database, get_current_customer, repository))
app.include_router(computer_work_router(
    get_current_customer, repository, lambda device_id: _agent_connections.connected(device_id),
))
app.include_router(knowledge_router(database, get_current_customer))
app.include_router(phase4_agent.router)
app.include_router(computer_agent_router(
    database,
    get_current_customer,
    get_automation_store,
    get_computer_agent_service,
    _agent_connections,
))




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
        log.exception("A computer could not be signed in")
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

        if hello["protocol_version"] not in (1, 2):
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

        await asyncio.to_thread(
            get_device_registry().store_capabilities,
            device["owner_id"], device["id"], hello["capabilities"],
            hello["protocol_version"],
        )
        await asyncio.to_thread(
            get_device_registry().connection_event,
            device["owner_id"], device["id"], "online",
        )

        await _agent_connections.send_ws_json(websocket, {
            "type": "server_status",
            "status": "connected",
            "protocol_version": hello["protocol_version"],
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
        log.exception("The connection of a computer failed")
        try:
            await websocket.close(code=1011)
        except Exception:
            pass

    finally:
        await _agent_connections.unregister(
            device["id"], websocket
        )
