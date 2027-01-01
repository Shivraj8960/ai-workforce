"""Customer-authenticated Local Agent permissions, commands and controls."""

import sqlite3
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from computer_agent.automation import CAPABILITIES
from computer_agent.dispatch import CommandDispatcher
from computer_agent.permissions import PolicyError
import phase4_agent


class PermissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capability: str = Field(min_length=1, max_length=80)
    scope: dict = Field(default_factory=dict)
    approval_required: StrictBool = True
    expires_at: StrictInt | None = None

class CommandRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(min_length=1, max_length=80)
    parameters: dict = Field(default_factory=dict)
    workflow_id: str | None = Field(default=None, min_length=35, max_length=35,
                                   pattern=r"^WF-[a-f0-9]{32}$")
    task_id: str | None = Field(default=None, min_length=6, max_length=69,
                                pattern=r"^TASK-[A-Za-z0-9_-]{1,64}$")

class EmergencyStopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(
        default="Emergency stop activated by the owner.",
        min_length=1,
        max_length=200,
    )

def create_router(
    database,
    get_current_customer,
    get_automation_store,
    get_computer_agent_service,
    agent_connections,
):
    api = APIRouter()

    commands = CommandDispatcher(
        database, get_automation_store, get_computer_agent_service, agent_connections,
    )
    active_device = commands.active_device
    require_capability = commands.require_capability
    emergency_stopped = commands.emergency_stopped
    dispatch = commands.dispatch

    def owned_device(owner, device_id):
        with database().read() as conn:
            return conn.execute(
                "SELECT 1 FROM devices WHERE owner_id=? AND id=?",
                (owner, device_id),
            ).fetchone() is not None

    @api.get("/computer/agent/status")
    def computer_status(customer: dict = Depends(get_current_customer)):
        return {"emergency_stop": emergency_stopped(customer["id"])}

    def require_bindings(owner, request):
        if request.workflow_id is None and request.task_id is None:
            return
        with database().read() as conn:
            if request.workflow_id and not conn.execute(
                "SELECT 1 FROM workflows WHERE owner_id=? AND id=?",
                (owner, request.workflow_id),
            ).fetchone():
                raise HTTPException(404, "Workflow not found")
            if request.task_id:
                task = conn.execute(
                    "SELECT workflow_id FROM tasks WHERE owner_id=? AND id=?",
                    (owner, request.task_id),
                ).fetchone()
                if not task:
                    raise HTTPException(404, "Task not found")
                if request.workflow_id and task["workflow_id"] != request.workflow_id:
                    raise HTTPException(409, "Task does not belong to the selected workflow")

    @api.get("/computer/agent/devices/{device_record_id}/permissions")
    def list_permissions(
        device_record_id: str,
        customer: dict = Depends(get_current_customer),
    ):
        return {"permissions": get_automation_store().permissions(
            customer["id"], device_record_id,
        )}

    @api.post("/computer/agent/devices/{device_record_id}/permissions", status_code=201)
    def grant_permission(
        device_record_id: str,
        request: PermissionRequest,
        customer: dict = Depends(get_current_customer),
    ):
        return get_automation_store().grant(
            customer["id"], device_record_id, request.capability, request.scope,
            request.approval_required, request.expires_at,
        )

    @api.delete("/computer/agent/devices/{device_record_id}/permissions/{capability}")
    async def revoke_permission(
        device_record_id: str,
        capability: str,
        customer: dict = Depends(get_current_customer),
    ):
        owner = customer["id"]
        result = get_automation_store().revoke(
            owner, device_record_id, capability,
        )
        affected_actions = {
            action for action, definition in CAPABILITIES.items()
            if definition[0] == capability
        }
        with database().read() as conn:
            rows = conn.execute("""
                SELECT id,state,approval_reference FROM computer_commands
                WHERE owner_id=? AND device_record_id=?
                  AND state IN (
                    'awaiting_approval','approved','dispatched','acknowledged','executing'
                  )
            """, (owner, device_record_id)).fetchall()
        store = get_automation_store()
        service = get_computer_agent_service()
        for row in rows:
            command = store.get_command(owner, row["id"])
            if command["action"] not in affected_actions:
                continue
            if row["approval_reference"] and row["state"] == "awaiting_approval":
                try:
                    service.deny_action(owner, row["approval_reference"])
                except PolicyError:
                    pass
            try:
                store.transition(
                    owner, row["id"], "cancelled",
                    detail="Required device permission was revoked",
                )
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
                continue
            try:
                # The connection manager also records cancellation when send
                # registration is racing this revocation, so no late dispatch
                # can arrive after permission removal.
                await agent_connections.cancel_command(device_record_id, row["id"])
            except (ConnectionError, OSError):
                pass
        return result

    @api.post("/computer/agent/devices/{device_record_id}/commands", status_code=201,
              responses={202: {"description": "Phase 4 command pending approval"}})
    async def request_command(
        device_record_id: str,
        request: CommandRequest | phase4_agent.AgentCommandRequest,
        http_request: Request,
        response: Response,
        customer: dict = Depends(get_current_customer),
    ):
        # The schemas forbid extra keys. A mixed envelope can never fall
        # through to the other protocol's authorization or execution path.
        if isinstance(request, phase4_agent.AgentCommandRequest):
            phase4_agent.require_service_key(http_request)
            response.status_code = 202
            return phase4_agent.request_agent_command(device_record_id, request, customer)
        owner = customer["id"]
        store = get_automation_store()
        if emergency_stopped(owner):
            raise HTTPException(423, "Computer-use emergency stop is active")
        if not active_device(owner, device_record_id):
            raise HTTPException(404, "Device not found")
        if not agent_connections.connected(device_record_id):
            raise HTTPException(409, "Local Agent is offline")
        require_bindings(owner, request)

        parameters = dict(request.parameters)
        if request.action == "browser_open" and "session_id" not in parameters:
            parameters["session_id"] = uuid.uuid4().hex
        try:
            normalized, _capability, needs_approval, scope = store.authorize(
                owner, device_record_id, request.action, parameters,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        require_capability(owner, device_record_id, request.action)

        approval_reference = None
        service = get_computer_agent_service()
        if needs_approval:
            category = CAPABILITIES[request.action][1]
            try:
                approval = service.request_action(
                    owner, request.action, category, normalized,
                )
            except PolicyError as exc:
                raise HTTPException(422, str(exc)) from None
            approval_reference = approval.request_id

        try:
            envelope, state = store.create_command(
                owner=owner,
                device_id=device_record_id,
                action=request.action,
                parameters=normalized,
                workflow_id=request.workflow_id,
                task_id=request.task_id,
                approval_reference=approval_reference,
                requires_approval=needs_approval,
                permission_scope=scope,
            )
        except Exception:
            if approval_reference:
                try:
                    service.deny_action(owner, approval_reference)
                except PolicyError:
                    pass
            raise

        if state == "awaiting_approval":
            return {
                "status": state,
                "command_id": envelope["command_id"],
                "approval_reference": approval_reference,
                "action": request.action,
                "expires_at": envelope["expires_at"],
            }
        return await dispatch(owner, envelope["command_id"])

    @api.post("/computer/agent/commands/{command_id}/approve")
    async def approve_command(
        command_id: str,
        customer: dict = Depends(get_current_customer),
    ):
        owner = customer["id"]
        store = get_automation_store()
        command = store.get_command(owner, command_id)
        if command["state"] != "awaiting_approval" or not command["approval_reference"]:
            raise HTTPException(409, "Computer command is not awaiting approval")
        try:
            get_computer_agent_service().approve_action(
                owner, command["approval_reference"],
            )
        except PolicyError as exc:
            raise HTTPException(409, str(exc)) from None
        store.transition(owner, command_id, "approved", detail="Approved by the customer")
        return await dispatch(owner, command_id)

    @api.post("/computer/agent/commands/{command_id}/dispatch")
    async def dispatch_command(
        command_id: str,
        customer: dict = Depends(get_current_customer),
    ):
        return await dispatch(customer["id"], command_id)

    @api.post("/computer/agent/commands/{command_id}/cancel")
    async def cancel_command(
        command_id: str,
        customer: dict = Depends(get_current_customer),
    ):
        owner = customer["id"]
        store = get_automation_store()
        command = store.get_command(owner, command_id)
        if command["state"] in {"completed", "failed", "cancelled", "uncertain", "expired"}:
            raise HTTPException(409, "Computer command is already terminal")
        if command["approval_reference"] and command["state"] == "awaiting_approval":
            try:
                get_computer_agent_service().deny_action(
                    owner, command["approval_reference"],
                )
            except PolicyError:
                pass
        store.transition(owner, command_id, "cancelled", detail="Cancelled by the customer")
        await agent_connections.cancel_command(
            command["device_record_id"], command_id,
        )
        return store.get_command(owner, command_id)

    @api.get("/computer/agent/commands")
    def list_commands(
        request: Request,
        device_record_id: str | None = None,
        limit: int = 50,
        customer: dict = Depends(get_current_customer),
    ):
        if phase4_agent.use_phase4_listing(request):
            return phase4_agent.list_agent_commands(customer)
        owner = customer["id"]
        if device_record_id is not None and not owned_device(owner, device_record_id):
            raise HTTPException(404, "Device not found")
        return {"commands": get_automation_store().list_commands(
            owner, device_id=device_record_id, limit=limit,
        )}

    @api.get("/computer/agent/commands/{command_id}")
    def get_command(
        command_id: str,
        request: Request,
        customer: dict = Depends(get_current_customer),
    ):
        if phase4_agent.use_phase4_listing(request):
            return phase4_agent.get_agent_command(command_id, customer)
        try:
            return get_automation_store().get_command(customer["id"], command_id)
        except HTTPException as exc:
            if exc.status_code != 404 or not phase4_agent.development():
                raise
        return phase4_agent.get_agent_command(command_id, customer)

    @api.get("/computer/agent/automation-events")
    def list_automation_events(
        device_record_id: str | None = None,
        limit: int = 100,
        customer: dict = Depends(get_current_customer),
    ):
        owner = customer["id"]
        if device_record_id is not None and not owned_device(owner, device_record_id):
            raise HTTPException(404, "Device not found")
        return {"events": get_automation_store().events(
            owner, device_id=device_record_id, limit=limit,
        )}

    @api.post("/computer/agent/emergency-stop")
    async def emergency_stop(
        http_request: Request,
        request: EmergencyStopRequest | None = None,
        customer: dict = Depends(get_current_customer),
    ):
        if request is None:
            phase4_agent.require_service_key(http_request)
            request = EmergencyStopRequest()
        owner = customer["id"]

        def stop_automation(conn):
            conn.execute("""
                INSERT INTO account_controls(owner_id,emergency_stop,stopped_at,updated_at)
                VALUES(?,1,unixepoch(),unixepoch())
                ON CONFLICT(owner_id) DO UPDATE SET
                    emergency_stop=1,stopped_at=unixepoch(),updated_at=unixepoch()
            """, (owner,))
            commands = conn.execute("""
                SELECT id,state,approval_reference FROM computer_commands WHERE owner_id=?
                  AND state IN ('awaiting_approval','approved','dispatched','acknowledged','executing')
            """, (owner,)).fetchall()
            for command in commands:
                if command["approval_reference"]:
                    approval = conn.execute("""
                        SELECT status,action FROM approval_requests
                        WHERE owner_id=? AND request_id=?
                    """, (owner, command["approval_reference"])).fetchone()
                    if approval and approval["status"] in {"pending", "approved"}:
                        target = "denied" if approval["status"] == "pending" else "expired"
                        conn.execute("""
                            UPDATE approval_requests SET status=?
                            WHERE owner_id=? AND request_id=? AND status=?
                        """, (target, owner, command["approval_reference"], approval["status"]))
                        conn.execute("""
                            INSERT INTO approval_audit(request_id,owner_id,action,event,created_at)
                            VALUES(?,?,?,?,?)
                        """, (
                            command["approval_reference"], owner, approval["action"],
                            target, time.time(),
                        ))
                conn.execute("""
                    UPDATE computer_commands SET state='cancelled',updated_at=unixepoch(),
                        last_error='Owner emergency stop' WHERE owner_id=? AND id=?
                """, (owner, command["id"]))
                conn.execute("""
                    INSERT INTO computer_command_events(owner_id,command_id,event,detail)
                    VALUES(?,?,'cancelled','Owner emergency stop')
                """, (owner, command["id"]))
                conn.execute("""
                    INSERT INTO automation_audit_events(owner_id,command_id,event,detail)
                    VALUES(?,?,'command.cancelled','Owner emergency stop')
                """, (owner, command["id"]))
            conn.execute("""
                INSERT INTO automation_audit_events(owner_id,event,detail)
                VALUES(?,'emergency_stop',?)
            """, (owner, request.reason))

        stopped = await phase4_agent.emergency_stop(customer, stop_automation=stop_automation)
        notified = await agent_connections.notify_owner(owner, {
            "type": "emergency_stop", "reason": request.reason,
        })
        return {**stopped, "stopped": True, "devices_notified": notified}

    @api.post("/computer/agent/emergency-stop/reset")
    async def reset_stop(customer: dict = Depends(phase4_agent.get_current_customer)):
        await resume(customer["id"], both=True)
        return {"status": "active", "message": "Emergency stop reset; devices must reconnect"}

    @api.post("/computer/agent/emergency-resume")
    async def emergency_resume(customer: dict = Depends(get_current_customer)):
        return await resume(customer["id"], both=False)

    async def resume(owner, *, both):
        with database().transaction() as conn:
            if both:
                phase4_agent.reset_emergency_stop(conn, owner)
            conn.execute("""
                UPDATE account_controls SET emergency_stop=0,stopped_at=NULL,updated_at=unixepoch()
                WHERE owner_id=?
            """, (owner,))
            conn.execute("""
                INSERT INTO automation_audit_events(owner_id,event,detail)
                VALUES(?,'emergency_resume','Owner cleared emergency stop')
            """, (owner,))
        notified = await agent_connections.notify_owner(owner, {"type": "emergency_resume"})
        return {"stopped": False, "devices_notified": notified}

    return api
