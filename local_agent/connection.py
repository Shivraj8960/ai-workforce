import asyncio
import json
import logging
import random

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from .capabilities import detect_capabilities
from .identity import get_device_id
from .security import parse_server_message, validate_execution_command

logger = logging.getLogger("nex.local_agent")


class AgentConnection:
    def __init__(self, config, *, executor=None, replay_journal=None):
        self.config = config
        self.device_id = get_device_id()
        self.device_record_id = getattr(config, "device_record_id", None)
        self.customer_id = getattr(config, "customer_id", None)
        self.device_token = config.device_token
        self.revoked = False
        self.stopped = False
        self.executor = executor
        self.replay_journal = replay_journal
        self._commands = {}
        self._refresh = False

    def _sign_ins(self):
        from .sign_ins import SignIns
        workspace = getattr(self.config, "workspace_directory", None)
        return SignIns.for_workspace(workspace) if workspace else None

    async def _forget_sign_ins(self):
        """A computer that was removed from the account keeps nothing that the account could use."""
        if store := self._sign_ins():
            if self.executor:
                await self.executor.close()
            store.forget_all()

    async def _report_new_sign_ins(self, websocket, reported):
        """A sign-in may be saved or removed while the agent runs. A new hello tells the backend."""
        store = self._sign_ins()
        while store:
            await asyncio.sleep(3)
            browser = getattr(self.executor, "browser", None)
            # Open windows end with the connection, so wait until nobody needs them.
            if store.list() != reported and not self._commands and not getattr(browser, "in_use", False):
                self._refresh = True
                await websocket.close()
                return

    async def run(self):
        delay = 1

        while not self.revoked:
            try:
                await self._connect_once()

                if self.revoked:
                    logger.error("Device revoked. Agent permanently stopped.")
                    return
                if self._refresh:
                    self._refresh = False
                    logger.info("Saved sign-ins changed. Connecting again to report them")
                    await asyncio.sleep(1)
                    continue

                logger.warning("WebSocket connection closed")

            except asyncio.CancelledError:
                raise

            except ConnectionClosed as exc:
                close_code = exc.rcvd.code if exc.rcvd else None
                if close_code == 4410:
                    self.revoked = True
                    await self._forget_sign_ins()
                    logger.error("Device revoked. Fresh pairing required.")
                    return
                logger.warning("WebSocket closed with code %s", close_code)

            except Exception:
                logger.exception("WebSocket connection failed")

            if self.revoked:
                return

            wait = min(delay, self.config.reconnect_max_seconds)
            wait *= random.uniform(0.8, 1.2)
            logger.info("Reconnecting in %.1f seconds", wait)
            await asyncio.sleep(wait)
            delay = min(delay * 2, self.config.reconnect_max_seconds)

    async def _connect_once(self):
        headers = {"Authorization": f"Bearer {self.device_token}"}
        async with connect(
            self.config.websocket_url,
            additional_headers=headers,
            open_timeout=10,
            close_timeout=5,
            ping_interval=20,
            ping_timeout=20,
            max_size=64 * 1024,
        ) as websocket:
            logger.info("Connected to NEX AI backend")
            capabilities = detect_capabilities()
            sign_ins = []
            try:
                from .executor import local_capabilities
                # In a thread of its own: looking for the browser does not work inside a running event loop.
                local = await asyncio.to_thread(
                    local_capabilities, getattr(self.config, "execution_enabled", False))
                capabilities["features"].update(local["features"])
                capabilities["features"]["execution_enabled"] = local["execution_enabled"]
                capabilities["display_server"] = local["display_server"]
                capabilities["desktop_dimensions"] = local["desktop_dimensions"]
                capabilities["coordinate_space"] = local["coordinate_space"]
                capabilities["display_scale"] = local["display_scale"]
                capabilities["portal_consent_required"] = local["portal_consent_required"]
                capabilities["browser_profile"] = local["browser_profile"]
                if local["features"]["browser_sign_ins"] and (store := self._sign_ins()):
                    sign_ins = capabilities["sign_ins"] = store.list()
            except Exception as exc:
                logger.warning("The features of this computer could not be read: %s", type(exc).__name__)

            await self._send(websocket, {
                "type": "agent_hello",
                "protocol_version": 2,
                "device_id": self.device_id,
                "capabilities": capabilities,
            })
            watch = (asyncio.create_task(self._report_new_sign_ins(websocket, sign_ins))
                     if capabilities["features"]["browser_sign_ins"] else None)

            try:
                async for raw in websocket:
                    try:
                        message = parse_server_message(raw)
                    except ValueError as exc:
                        logger.warning("Rejected server message: %s", exc)
                        continue

                    message_type = message["type"]
                    if message_type == "device_revoked":
                        self.revoked = True
                        await self._cancel_commands()
                        await self._forget_sign_ins()
                        logger.error("Device access revoked. Fresh pairing required.")
                        return
                    if message_type == "ping":
                        await self._send(websocket, {
                            "type": "pong", "id": message.get("id"),
                        })
                    elif message_type == "execute_command":
                        await self._accept_command(websocket, message)
                    elif message_type == "cancel_command":
                        task = self._commands.get(message["command_id"])
                        if task and not task.done():
                            task.cancel()
                    elif message_type == "emergency_stop":
                        self.stopped = True
                        await self._cancel_commands()
                        if self.executor:
                            await self.executor.close()
                        logger.warning("Computer-use emergency stop received: %s", message["reason"])
                    elif message_type == "emergency_resume":
                        self.stopped = False
                        logger.info("Computer-use emergency stop cleared by owner")
                    elif message_type == "credential_rotated":
                        from .credentials import replace_token
                        replace_token(message["device_token"])
                        self.device_token = message["device_token"]
                        logger.info("Device credential rotated; reconnecting with the new credential")
                        return
                    elif message_type == "server_status":
                        logger.info("Backend status message received")
            finally:
                if watch:
                    watch.cancel()
                await self._cancel_commands()
                if self.executor:
                    await self.executor.close()

    async def _accept_command(self, websocket, message):
        if set(message) == {"type", "command_id", "action", "payload"}:
            # V1 has no expiry, owner binding or approval reference. It is retained
            # for protocol compatibility, but it is never executable.
            await self._send(websocket, {
                "type": "command_result",
                "command_id": message["command_id"],
                "action": message["action"],
                "success": False,
                "message": "Execution disabled: protocol v1 commands are not executable.",
            })
            return

        try:
            command = validate_execution_command(
                message,
                customer_id=self.customer_id,
                device_record_id=self.device_record_id,
            )
        except ValueError:
            logger.warning("Rejected invalid or unbound execution command")
            raise

        if not getattr(self.config, "execution_enabled", False) or self.stopped:
            await self._send(websocket, {
                "type": "command_result",
                "command_id": command["command_id"],
                "action": command["action"],
                "success": False,
                "result": {},
                "error": (
                    "Execution is disabled on this Local Agent."
                    if not getattr(self.config, "execution_enabled", False)
                    else "Emergency stop is active on this Local Agent."
                ),
            })
            return

        if len(self._commands) >= 1:
            await self._send(websocket, {
                "type": "command_result",
                "command_id": command["command_id"],
                "action": command["action"],
                "success": False,
                "result": {},
                "error": "Local Agent is busy with another approved action.",
            })
            return

        journal = self._get_replay_journal()
        if not journal.start(
            command["command_id"], command["payload_sha256"], command["expires_at"],
        ):
            await self._send(websocket, {
                "type": "command_result",
                "command_id": command["command_id"],
                "action": command["action"],
                "success": False,
                "result": {},
                "error": "Duplicate command rejected; commands are at-most-once.",
            })
            return

        task = asyncio.create_task(self._run_command(websocket, command))
        self._commands[command["command_id"]] = task
        task.add_done_callback(
            lambda finished, command_id=command["command_id"]:
            self._command_finished(command_id, finished)
        )

    def _command_finished(self, command_id, task):
        if self._commands.get(command_id) is task:
            self._commands.pop(command_id, None)
        if task.cancelled():
            try:
                self._get_replay_journal().finish(command_id, "cancelled")
            except Exception:
                logger.exception("Could not finalize a cancelled Local Agent command")

    def _get_replay_journal(self):
        if self.replay_journal is None:
            from .state_store import ReplayJournal
            self.replay_journal = ReplayJournal()
        return self.replay_journal

    def _get_executor(self):
        if self.executor is None:
            from .executor import CommandExecutor
            self.executor = CommandExecutor(self.config)
        return self.executor

    async def _run_command(self, websocket, command):
        command_id = command["command_id"]
        journal = self._get_replay_journal()
        state = "failed"
        try:
            result = await self._get_executor().execute(command)
            state = "completed" if result.get("success") else "failed"
        except asyncio.CancelledError:
            try:
                if self.executor:
                    await self.executor.close()
            except Exception:
                pass
            result = {
                "type": "command_result",
                "command_id": command_id,
                "action": command["action"],
                "success": False,
                "result": {},
                "error": "Action cancelled by the owner.",
            }
            state = "cancelled"
        except Exception:
            logger.exception("Local Agent command failed")
            result = {
                "type": "command_result",
                "command_id": command_id,
                "action": command["action"],
                "success": False,
                "result": {},
                "error": "Local Agent action failed.",
            }
        finally:
            try:
                journal.finish(command_id, state)
            except Exception:
                logger.exception("Could not update the Local Agent command journal")
            self._commands.pop(command_id, None)
        try:
            await self._send(websocket, result)
        except Exception:
            logger.warning("Could not deliver command result")

    async def _cancel_commands(self):
        tasks = list(self._commands.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    async def _send(websocket, value):
        await websocket.send(json.dumps(
            value, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
        ))
