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
    def __init__(self, config):
        self.config = config
        self.device_id = get_device_id()
        self.revoked = False

    async def run(self):
        delay = 1

        while not self.revoked:
            try:
                await self._connect_once()

                if self.revoked:
                    logger.error(
                        "Device revoked. Agent permanently stopped."
                    )
                    return

                logger.warning("WebSocket connection closed")

            except asyncio.CancelledError:
                raise

            except ConnectionClosed as exc:
                close_code = (
                    exc.rcvd.code if exc.rcvd else None
                )

                if close_code == 4410:
                    self.revoked = True
                    logger.error(
                        "Device revoked. Fresh pairing required."
                    )
                    return

                logger.warning(
                    "WebSocket closed with code %s",
                    close_code,
                )

            except Exception:
                logger.exception("WebSocket connection failed")

            if self.revoked:
                return

            wait = min(
                delay,
                self.config.reconnect_max_seconds,
            )
            wait *= random.uniform(0.8, 1.2)

            logger.info("Reconnecting in %.1f seconds", wait)
            await asyncio.sleep(wait)

            delay = min(
                delay * 2,
                self.config.reconnect_max_seconds,
            )

    async def _connect_once(self):
        headers = {
            "Authorization": f"Bearer {self.config.device_token}",
        }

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

            await websocket.send(json.dumps({
                "type": "agent_hello",
                "protocol_version": 1,
                "device_id": self.device_id,
                "capabilities": detect_capabilities(),
            }))

            async for raw in websocket:
                try:
                    message = parse_server_message(raw)
                except ValueError as exc:
                    logger.warning(
                        "Rejected server message: %s", exc
                    )
                    continue

                if message["type"] == "device_revoked":
                    self.revoked = True
                    logger.error(
                        "Device access revoked by owner. "
                        "Fresh pairing required."
                    )
                    return

                elif message["type"] == "ping":
                    await websocket.send(json.dumps({
                        "type": "pong",
                        "id": message.get("id"),
                    }))

                elif message["type"] == "execute_command":
                    # Protocol-only phase: validate, but never execute.
                    try:
                        command = validate_execution_command(message)
                        result = {
                            "type": "command_result",
                            "command_id": command["command_id"],
                            "action": command["action"],
                            "success": False,
                            "message": (
                                "Execution disabled: local execution "
                                "is not enabled."
                            ),
                        }
                        await websocket.send(json.dumps(result))
                    except ValueError:
                        logger.warning("Rejected invalid execution command")
                        raise

                elif message["type"] == "server_status":
                    logger.info(
                        "Backend status message received"
                    )
