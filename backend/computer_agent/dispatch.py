"""Checks and delivery of one approved command to one paired device.

The customer routes and the workflow worker share this path, so both are bound by the same
device permissions, one-time approvals, emergency stop and rule against repeating a command
whose outcome is unknown.
"""

import asyncio
import json
import logging
import time
from urllib.parse import urlsplit

from fastapi import HTTPException

from computer_agent.automation import CAPABILITIES, make_envelope
from computer_agent.permissions import PolicyError

log = logging.getLogger("nex.computer")


LIVE = ("awaiting_approval", "approved", "dispatched", "acknowledged", "executing")


class CommandDispatcher:
    def __init__(self, database, get_store, get_service, connections):
        self.database = database
        self.get_store = get_store
        self.get_service = get_service
        self.connections = connections

    def active_device(self, owner, device_id):
        with self.database().read() as conn:
            return conn.execute("""
                SELECT 1 FROM devices WHERE owner_id=? AND id=? AND status='active'
            """, (owner, device_id)).fetchone() is not None

    def require_capability(self, owner, device_id, action):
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
        with self.database().read() as conn:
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

    def emergency_stopped(self, owner):
        with self.database().read() as conn:
            row = conn.execute(
                "SELECT emergency_stop FROM account_controls WHERE owner_id=?",
                (owner,),
            ).fetchone()
        return bool(row and row["emergency_stop"])

    async def dispatch(self, owner, command_id):
        store = self.get_store()
        command = store.get_command(owner, command_id)
        if command["state"] != "approved":
            raise HTTPException(409, "Computer command is not approved for dispatch")
        if command["expires_at"] <= int(time.time()):
            store.transition(owner, command_id, "expired", detail="Command expired before dispatch")
            raise HTTPException(410, "Computer command expired")
        if self.emergency_stopped(owner):
            raise HTTPException(423, "Computer-use emergency stop is active")
        if not self.active_device(owner, command["device_record_id"]):
            store.transition(owner, command_id, "cancelled", detail="Device is revoked or unavailable")
            raise HTTPException(409, "Device is revoked or unavailable")
        if not self.connections.connected(command["device_record_id"]):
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
        self.require_capability(owner, command["device_record_id"], command["action"])

        if command["approval_reference"]:
            try:
                category = CAPABILITIES[command["action"]][1]
                self.get_service().approvals.consume(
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
            response = await self.connections.send_command(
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
            log.exception("A command to a computer failed inside the server")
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

    async def perform(self, owner, device_id, action, parameters, *, workflow_id, task_id):
        """Run one step of a list that the customer approved as a whole.

        The caller proves that approval. Everything else is checked again here, for every step.
        Returns the finished command, or state "refused" when nothing was sent.
        """
        store, service, command_id = self.get_store(), self.get_service(), None
        try:
            if self.emergency_stopped(owner):
                raise HTTPException(423, "Computer-use emergency stop is active")
            if not self.active_device(owner, device_id):
                raise HTTPException(409, "Device is revoked or unavailable")
            if not self.connections.connected(device_id):
                raise HTTPException(409, "Local Agent is offline")
            normalized, _capability, needs_approval, scope = store.authorize(
                owner, device_id, action, parameters)
            self.require_capability(owner, device_id, action)
            reference = None
            if needs_approval:
                reference = service.request_action(
                    owner, action, CAPABILITIES[action][1], normalized).request_id
            envelope, state = store.create_command(
                owner=owner, device_id=device_id, action=action, parameters=normalized,
                workflow_id=workflow_id, task_id=task_id, approval_reference=reference,
                requires_approval=needs_approval, permission_scope=scope)
            command_id = envelope["command_id"]
            if state == "awaiting_approval":
                service.approve_action(owner, reference)
                store.transition(owner, command_id, "approved", detail="Part of an approved list of steps")
            return await self.dispatch(owner, command_id)
        except (HTTPException, PolicyError, ValueError) as exc:
            reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
            if command_id:
                command = store.get_command(owner, command_id)
                if command["state"] not in ("awaiting_approval", "approved"):
                    return command
                store.transition(owner, command_id, "cancelled", detail="Not sent")
            return {"state": "refused", "result": None, "last_error": str(reason)[:200]}

    async def cancel_task(self, owner, task_id):
        """Withdraw whatever a stopped workflow task still has under way."""
        store = self.get_store()
        with self.database().read() as conn:
            rows = conn.execute(f"""
                SELECT id,device_record_id FROM computer_commands WHERE owner_id=? AND task_id=?
                  AND state IN ({",".join("?" for _ in LIVE)})
            """, (owner, task_id, *LIVE)).fetchall()
        for row in rows:
            try:
                store.transition(owner, row["id"], "cancelled", detail="The workflow task was stopped")
                await self.connections.cancel_command(row["device_record_id"], row["id"])
            except (HTTPException, ConnectionError, OSError):
                continue
