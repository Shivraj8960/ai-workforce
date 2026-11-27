
import asyncio
import unittest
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


if __name__ == "__main__":
    unittest.main()
