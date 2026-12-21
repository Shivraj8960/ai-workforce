"""Customer-authenticated Local Agent permissions, commands and controls."""

import asyncio
import json
import sqlite3
import time
import uuid
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from computer_agent.automation import (
    CAPABILITIES,
    make_envelope,
)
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

    def active_device(owner, device_id):
        with database().read() as conn:
            return conn.execute("""
                SELECT 1 FROM devices WHERE owner_id=? AND id=? AND status='active'
            """, (owner, device_id)).fetchone() is not None

    def owned_device(owner, device_id):
        with database().read() as conn:
            return conn.execute(
                "SELECT 1 FROM devices WHERE owner_id=? AND id=?",
                (owner, device_id),
            ).fetchone() is not None

    def require_capability(owner, device_id, action):
        feature = (
            "application_launch" if action == "open_app"
            else "browser_automation" if action.startswith("browser_")
            else "file_operations" if action.startswith("file_")
            else "screen_capture" if action == "capture_screen"
            else "active_window" if action == "get_active_window"
            else "window_enumeration" if action == "list_windows"
            else "window_management" if action in {
                "focus_window", "minimize_window", "maximize_window", "resize_window",
            }
            else "mouse_control" if action.startswith("mouse_")
            else "keyboard_text" if action == "keyboard_type"
            else "keyboard_control" if action == "keyboard_shortcut"
            else "scrolling" if action == "scroll"
            else None
        )
        if feature is None:
            return
        with database().read() as conn:
            row = conn.execute("""
            SELECT c.capabilities_json,c.protocol_version FROM device_capabilities c
                JOIN devices d ON d.owner_id=c.owner_id AND d.id=c.device_record_id
                WHERE c.owner_id=? AND c.device_record_id=? AND d.status='active'
            """, (owner, device_id)).fetchone()
        if not row:
            raise HTTPException(409, "Device has not reported its Local Agent capabilities")
        if row["protocol_version"] < 2:
            raise HTTPException(409, "Device Local Agent does not support the Task 6 command protocol")
        try:
            features = json.loads(row["capabilities_json"]).get("features", {})
        except (TypeError, json.JSONDecodeError):
            raise HTTPException(409, "Device capability report is invalid") from None
        if not isinstance(features, dict) or features.get(feature) is not True:
            raise HTTPException(409, "This Local Agent does not currently support that capability")

    def emergency_stopped(owner):
        with database().read() as conn:
            row = conn.execute(
                "SELECT emergency_stop FROM account_controls WHERE owner_id=?",
                (owner,),
            ).fetchone()
        return bool(row and row["emergency_stop"])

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

    async def dispatch(owner, command_id):
        store = get_automation_store()
        command = store.get_command(owner, command_id)
        if command["state"] != "approved":
            raise HTTPException(409, "Computer command is not approved for dispatch")
        if command["expires_at"] <= int(time.time()):
            store.transition(owner, command_id, "expired", detail="Command expired before dispatch")
            raise HTTPException(410, "Computer command expired")
        if emergency_stopped(owner):
            raise HTTPException(423, "Computer-use emergency stop is active")
        if not active_device(owner, command["device_record_id"]):
            store.transition(owner, command_id, "cancelled", detail="Device is revoked or unavailable")
            raise HTTPException(409, "Device is revoked or unavailable")
        if not agent_connections.connected(command["device_record_id"]):
            raise HTTPException(409, "Local Agent is offline")

        try:
            normalized, capability, approval_required, scope = store.authorize(
                owner, command["device_record_id"], command["action"], command["parameters"],
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        expected_permissions = [capability]
        if command["action"] in {"browser_open", "browser_new_tab"}:
            host = urlsplit(command["parameters"]["url"]).hostname.lower().rstrip(".")
            matched_host = next((
                allowed for allowed in scope.get("hosts", [])
                if host == allowed or host.endswith("." + allowed)
            ), None)
            if matched_host is None:
                raise HTTPException(409, "Browser permission changed; create a new command")
            expected_permissions.append("browser.host:" + matched_host)
        expected_permissions.sort()
        if (normalized != command["parameters"]
                or expected_permissions != command["required_permissions"]
                or approval_required != bool(command["approval_reference"])):
            raise HTTPException(409, "Computer permission changed; create a new command")
        require_capability(owner, command["device_record_id"], command["action"])

        if command["approval_reference"]:
            try:
                category = CAPABILITIES[command["action"]][1]
                get_computer_agent_service().approvals.consume(
                    command["approval_reference"],
                    owner,
                    command["action"],
                    category,
                    command["parameters"],
                )
            except PolicyError as exc:
                raise HTTPException(409, str(exc)) from None

        envelope = make_envelope(
            command_id=command["id"],
            owner_id=owner,
            device_record_id=command["device_record_id"],
            workflow_id=command["workflow_id"],
            task_id=command["task_id"],
            action=command["action"],
            parameters=command["parameters"],
            expires_at=command["expires_at"],
            required_permissions=command["required_permissions"],
            approval_reference=command["approval_reference"],
            execution_status="dispatched",
        )
        store.claim_dispatch(owner, command_id)
        try:
            response = await agent_connections.send_command(
                command["device_record_id"], envelope, timeout_seconds=35,
            )
        except asyncio.TimeoutError:
            latest = store.get_command(owner, command_id)
            if latest["state"] in {"cancelled", "uncertain", "expired"}:
                return latest
            store.transition(
                owner, command_id, "uncertain",
                detail="Agent did not return a result before the command deadline",
            )
            raise HTTPException(
                504, "Command outcome is uncertain; do not retry it automatically",
            ) from None
        except (ConnectionError, OSError):
            latest = store.get_command(owner, command_id)
            if latest["state"] in {"cancelled", "uncertain", "expired"}:
                return latest
            store.transition(
                owner, command_id, "uncertain",
                detail="Device connection was lost while the command was in flight",
            )
            raise HTTPException(
                503, "Command outcome is uncertain; check command history before retrying",
            ) from None
        except ValueError:
            latest = store.get_command(owner, command_id)
            if latest["state"] in {"cancelled", "uncertain", "expired"}:
                return latest
            store.transition(
                owner, command_id, "failed",
                detail="Command failed local validation before execution",
            )
            raise HTTPException(422, "Computer command could not be dispatched") from None
        except Exception:
            latest = store.get_command(owner, command_id)
            if latest["state"] in {"cancelled", "uncertain", "expired"}:
                return latest
            store.transition(
                owner, command_id, "uncertain",
                detail="Unexpected transport failure while the command was in flight",
            )
            raise HTTPException(
                503, "Command outcome is uncertain; check command history before retrying",
            ) from None

        latest = store.get_command(owner, command_id)
        if latest["state"] in {"cancelled", "uncertain", "expired"}:
            return latest
        success = response["success"]
        error = response.get("error") or ""
        store.transition(
            owner,
            command_id,
            "completed" if success else "failed",
            progress=100 if success else None,
            result=response.get("result", {}),
            detail=error[:300] if error else "Local Agent completed the approved action",
        )
        return store.get_command(owner, command_id)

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
