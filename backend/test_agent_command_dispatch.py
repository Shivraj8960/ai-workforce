import asyncio
import unittest
import uuid
from unittest.mock import AsyncMock

import main


class AgentCommandDispatchTests(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.manager = main.AgentConnectionManager()
        self.device_id = "device-test-001"
        self.websocket = AsyncMock()
        self.manager._connections[self.device_id] = {
            self.websocket
        }

    def make_command(self):
        return {
            "type": "execute_command",
            "command_id": str(uuid.uuid4()),
            "action": "open_app",
            "payload": {"app": "firefox"},
        }

    async def test_command_is_sent_to_device(self):
        command = self.make_command()

        task = asyncio.create_task(
            self.manager.send_command(self.device_id, command)
        )

        await asyncio.sleep(0)

        self.websocket.send_json.assert_awaited_once_with(command)

        result = {
            "type": "command_result",
            "command_id": command["command_id"],
            "action": "open_app",
            "success": True,
            "message": "Accepted",
        }

        resolved = await self.manager.resolve_command(
            self.device_id, self.websocket, result
        )

        self.assertTrue(resolved)
        self.assertEqual(await task, result)

    async def test_unknown_command_result_is_rejected(self):
        result = {
            "type": "command_result",
            "command_id": str(uuid.uuid4()),
            "action": "open_app",
            "success": True,
            "message": "Unknown",
        }

        self.assertFalse(
            await self.manager.resolve_command(
                self.device_id, self.websocket, result
            )
        )

    async def test_result_from_wrong_device_is_rejected(self):
        command = self.make_command()

        task = asyncio.create_task(
            self.manager.send_command(self.device_id, command)
        )
        await asyncio.sleep(0)

        result = {
            "type": "command_result",
            "command_id": command["command_id"],
            "action": "open_app",
            "success": True,
            "message": "Forged",
        }

        self.assertFalse(
            await self.manager.resolve_command("other-device", self.websocket, result)
        )

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_duplicate_pending_command_is_rejected(self):
        command = self.make_command()

        task = asyncio.create_task(
            self.manager.send_command(self.device_id, command)
        )
        await asyncio.sleep(0)

        with self.assertRaises(ValueError):
            await self.manager.send_command(self.device_id, command)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_multiple_connections_block_dispatch(self):
        self.manager._connections[self.device_id].add(AsyncMock())

        with self.assertRaises(ConnectionError):
            await self.manager.send_command(
                self.device_id, self.make_command()
            )

    async def test_invalid_action_is_rejected(self):
        command = self.make_command()
        command["action"] = "shell_exec"

        with self.assertRaises(ValueError):
            await self.manager.send_command(
                self.device_id, command
            )

    async def test_timeout_cleans_pending_command(self):
        command = self.make_command()

        with self.assertRaises(asyncio.TimeoutError):
            await self.manager.send_command(
                self.device_id, command, timeout_seconds=0.01
            )

        self.assertNotIn(
            (self.device_id, command["command_id"]),
            self.manager._pending,
        )

    async def test_unregister_fails_pending_command(self):
        command = self.make_command()

        task = asyncio.create_task(
            self.manager.send_command(self.device_id, command)
        )
        await asyncio.sleep(0)

        await self.manager.unregister(
            self.device_id, self.websocket
        )

        with self.assertRaises(ConnectionError):
            await task

    async def test_revocation_fails_pending_command(self):
        command = self.make_command()

        task = asyncio.create_task(
            self.manager.send_command(self.device_id, command)
        )
        await asyncio.sleep(0)

        await self.manager.revoke(self.device_id)

        with self.assertRaises(ConnectionError):
            await task


if __name__ == "__main__":
    unittest.main(verbosity=2)


class ForgedConnectionResultTests(unittest.IsolatedAsyncioTestCase):

    async def test_other_connection_cannot_resolve_command(self):
        manager = main.AgentConnectionManager()
        device_id = "device-forged-test"
        assigned = AsyncMock()
        attacker = AsyncMock()
        manager._connections[device_id] = {assigned, attacker}

        command = {
            "type": "execute_command",
            "command_id": str(uuid.uuid4()),
            "action": "open_app",
            "payload": {"app": "firefox"},
        }

        # Multiple connections must fail closed for dispatch.
        with self.assertRaises(ConnectionError):
            await manager.send_command(device_id, command)

        # Test exact connection binding with one assigned connection.
        manager._connections[device_id] = {assigned}
        task = asyncio.create_task(
            manager.send_command(device_id, command)
        )
        await asyncio.sleep(0)

        manager._connections[device_id].add(attacker)

        result = {
            "type": "command_result",
            "command_id": command["command_id"],
            "action": "open_app",
            "success": True,
            "message": "Forged result",
        }

        self.assertFalse(
            await manager.resolve_command(device_id, attacker, result)
        )

        self.assertTrue(
            await manager.resolve_command(device_id, assigned, result)
        )

        self.assertEqual(await task, result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
