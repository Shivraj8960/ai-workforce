
import asyncio
import unittest
import uuid
from unittest.mock import AsyncMock

import main


class AgentConnectionManagerTests(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.manager = main.AgentConnectionManager()

    async def test_revoke_closes_all_device_connections(self):
        device_id = "device-001"

        ws1 = AsyncMock()
        ws2 = AsyncMock()

        self.manager._connections[device_id] = {ws1, ws2}

        await self.manager.revoke(device_id)

        self.assertEqual(
            ws1.close.await_args.kwargs["code"], 4410
        )
        self.assertEqual(
            ws2.close.await_args.kwargs["code"], 4410
        )

        self.assertNotIn(
            device_id, self.manager._connections
        )

    async def test_revoke_notifies_connections(self):
        device_id = "device-002"
        websocket = AsyncMock()

        self.manager._connections[device_id] = {websocket}

        await self.manager.revoke(device_id)

        message = websocket.send_json.await_args.args[0]

        self.assertEqual(
            message["type"], "device_revoked"
        )

    async def test_unregister_removes_connection(self):
        device_id = "device-003"
        websocket = AsyncMock()

        self.manager._connections[device_id] = {websocket}

        await self.manager.unregister(device_id, websocket)

        self.assertNotIn(
            device_id, self.manager._connections
        )

    async def test_unregister_preserves_other_connections(self):
        device_id = "device-004"

        ws1 = AsyncMock()
        ws2 = AsyncMock()

        self.manager._connections[device_id] = {ws1, ws2}

        await self.manager.unregister(device_id, ws1)

        self.assertEqual(
            self.manager._connections[device_id],
            {ws2},
        )

    async def test_cancel_before_send_lock_is_acquired_prevents_late_dispatch(self):
        device_id = "device-cancel-race"
        command_id = str(uuid.uuid4())
        websocket = AsyncMock()
        send_lock = asyncio.Lock()
        await send_lock.acquire()
        self.manager._connections[device_id] = {websocket}
        self.manager._send_locks[websocket] = send_lock
        command = {
            "type": "execute_command",
            "command_id": command_id,
            "action": "capture_screen",
            "payload": {},
        }

        dispatch = asyncio.create_task(
            self.manager.send_command(device_id, command),
        )
        await asyncio.sleep(0)
        self.assertIn((device_id, command_id), self.manager._pending)

        self.assertTrue(await self.manager.cancel_command(device_id, command_id))
        send_lock.release()
        with self.assertRaisesRegex(ConnectionError, "cancelled before dispatch"):
            await dispatch

        websocket.send_json.assert_not_awaited()
        self.assertNotIn((device_id, command_id), self.manager._pending)
        self.assertNotIn(
            (device_id, command_id), self.manager._cancelled_before_send,
        )

    async def test_cancel_before_pending_registration_prevents_late_dispatch(self):
        device_id = "device-cancel-before-registration"
        command_id = str(uuid.uuid4())
        websocket = AsyncMock()
        self.manager._connections[device_id] = {websocket}
        command = {
            "type": "execute_command",
            "command_id": command_id,
            "action": "capture_screen",
            "payload": {},
        }

        self.assertTrue(await self.manager.cancel_command(device_id, command_id))
        with self.assertRaisesRegex(ConnectionError, "cancelled before dispatch"):
            await self.manager.send_command(device_id, command)

        websocket.send_json.assert_not_awaited()
        self.assertNotIn((device_id, command_id), self.manager._pending)
        self.assertNotIn(
            (device_id, command_id), self.manager._cancelled_before_send,
        )


if __name__ == "__main__":
    unittest.main()
