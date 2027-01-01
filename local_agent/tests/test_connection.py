import asyncio
import json
import os
import tempfile
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from websockets.exceptions import ConnectionClosed
from websockets.frames import Close

from local_agent.connection import AgentConnection

class FakeWebSocket:
    def __init__(self, incoming_messages):
        self.incoming_messages = incoming_messages
        self.sent_messages = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def send(self, raw):
        self.sent_messages.append(json.loads(raw))

    def __aiter__(self):
        async def iterator():
            for message in self.incoming_messages:
                yield json.dumps(message)

        return iterator()


class FakeConfig:
    websocket_url = "ws://127.0.0.1:8000/computer/agent/ws"
    device_token = "test-device-token"
    reconnect_max_seconds = 2


class ConnectionTests(unittest.IsolatedAsyncioTestCase):

    async def test_execution_command_returns_disabled_result(self):
        command_id = str(uuid.uuid4())

        fake_ws = FakeWebSocket([
            {
                "type": "execute_command",
                "command_id": command_id,
                "action": "open_app",
                "payload": {"app": "firefox"},
            },
            {
                "type": "device_revoked",
            },
        ])

        with patch(
            "local_agent.connection.connect",
            return_value=fake_ws,
        ):
            await self.agent._connect_once()

        self.assertEqual(len(fake_ws.sent_messages), 2)

        hello = fake_ws.sent_messages[0]
        self.assertEqual(hello["type"], "agent_hello")

        result = fake_ws.sent_messages[1]

        self.assertEqual(result["type"], "command_result")
        self.assertEqual(result["command_id"], command_id)
        self.assertEqual(result["action"], "open_app")
        self.assertFalse(result["success"])
        self.assertIn("Execution disabled", result["message"])

        self.assertTrue(self.agent.revoked)

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.env_patch = patch.dict(
            os.environ,
            {"XDG_STATE_HOME": self.temp_dir.name},
        )
        self.env_patch.start()
        self.agent = AgentConnection(FakeConfig())

    def tearDown(self):
        self.env_patch.stop()
        self.temp_dir.cleanup()

    async def test_revocation_message_stops_agent(self):
        async def revoke():
            self.agent.revoked = True

        self.agent._connect_once = AsyncMock(side_effect=revoke)

        with patch("local_agent.connection.asyncio.sleep",
                   new_callable=AsyncMock) as sleep:
            await self.agent.run()

        self.assertTrue(self.agent.revoked)
        self.agent._connect_once.assert_awaited_once()
        sleep.assert_not_awaited()

    async def test_close_code_4410_stops_agent(self):
        close = Close(4410, "Device revoked")
        error = ConnectionClosed(close, None, None)

        self.agent._connect_once = AsyncMock(side_effect=error)

        with patch("local_agent.connection.asyncio.sleep",
                   new_callable=AsyncMock) as sleep:
            await self.agent.run()

        self.assertTrue(self.agent.revoked)
        self.agent._connect_once.assert_awaited_once()
        sleep.assert_not_awaited()

    async def test_disconnect_cancels_active_command_and_closes_executor(self):
        task = asyncio.create_task(asyncio.Event().wait())
        executor = SimpleNamespace(close=AsyncMock())
        self.agent.executor = executor
        self.agent._commands["synthetic-command"] = task
        fake_ws = FakeWebSocket([])

        with patch("local_agent.connection.connect", return_value=fake_ws):
            await self.agent._connect_once()

        self.assertTrue(task.cancelled())
        executor.close.assert_awaited_once()

    async def test_emergency_stop_cancels_active_command_and_closes_executor(self):
        task = asyncio.create_task(asyncio.Event().wait())
        executor = SimpleNamespace(close=AsyncMock())
        self.agent.executor = executor
        self.agent._commands["synthetic-command"] = task
        fake_ws = FakeWebSocket([{
            "type": "emergency_stop",
            "reason": "Synthetic test stop",
        }])

        with patch("local_agent.connection.connect", return_value=fake_ws):
            await self.agent._connect_once()

        self.assertTrue(task.cancelled())
        self.assertTrue(self.agent.stopped)
        executor.close.assert_awaited()

    async def test_normal_network_failure_reconnects(self):
        attempts = 0

        async def simulate_connection():
            nonlocal attempts
            attempts += 1

            if attempts == 1:
                raise OSError("Temporary network failure")

            self.agent.revoked = True

        self.agent._connect_once = AsyncMock(
            side_effect=simulate_connection
        )

        with patch("local_agent.connection.asyncio.sleep",
                   new_callable=AsyncMock) as sleep:
            await self.agent.run()

        self.assertEqual(attempts, 2)
        sleep.assert_awaited_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
