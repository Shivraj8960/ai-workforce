import os
import sqlite3
import tempfile
import unittest
import uuid

from pathlib import Path
from unittest.mock import AsyncMock, patch

_BOOTSTRAP_DIR = tempfile.TemporaryDirectory()
_BOOTSTRAP_DB = str(Path(_BOOTSTRAP_DIR.name) / "bootstrap.db")
_original_connect = sqlite3.connect


def _isolated_connect(*args, **kwargs):
    return _original_connect(_BOOTSTRAP_DB, **kwargs)


os.environ["NEX_ENV"] = "development"
os.environ["NEX_JWT_SECRET"] = (
    "test-secret-key-for-nex-ai-api-tests-only-123456"
)

with patch("sqlite3.connect", side_effect=_isolated_connect):
    import main

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from computer_agent.device_registry import DeviceRegistry


TEST_RATE_SECRET = "test-secret-for-rate-limiter-32-bytes"


class ComputerAgentWebSocketTests(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)

        self.old_database = main.DATABASE
        self.old_registry = main._device_registry

        main.DATABASE = str(root / "workforce-test.db")
        main.init_db()

        connection = main.get_db()

        connection.execute(
            """
            INSERT INTO customers
                (id, email, password_hash, role, is_active)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("customer-A", "a@test.local", "not-used", "customer", 1),
        )

        connection.commit()
        connection.close()

        self.registry = DeviceRegistry(
            db_path=str(root / "devices.db"),
            rate_limit_secret=TEST_RATE_SECRET,
        )
        main._device_registry = self.registry

        self.client = TestClient(main.app)
        self.customer_token = main.create_access_token("customer-A")
        self.customer_headers = {
            "Authorization": f"Bearer {self.customer_token}"
        }

        self.device = self.pair_device()

    def tearDown(self):
        self.client.close()
        main.DATABASE = self.old_database
        main._device_registry = self.old_registry
        self.temp_dir.cleanup()

    def pair_device(self):
        code_response = self.client.post(
            "/computer/agent/pairing-codes",
            headers=self.customer_headers,
        )
        self.assertEqual(
            code_response.status_code, 201, code_response.text
        )

        device_id = str(uuid.uuid4())

        pair_response = self.client.post(
            "/computer/agent/pair",
            json={
                "pairing_code": code_response.json()["pairing_code"],
                "device_id": device_id,
                "device_name": "WebSocket Test Desktop",
            },
        )

        self.assertEqual(
            pair_response.status_code, 201, pair_response.text
        )

        return pair_response.json()

    def ws_headers(self, token=None):
        if token is None:
            token = self.device["device_token"]

        return {"Authorization": f"Bearer {token}"}

    def send_hello(self, websocket, device_id=None, version=1):
        websocket.send_json({
            "type": "agent_hello",
            "protocol_version": version,
            "device_id": device_id or self.device["device_id"],
            "capabilities": {
                "websocket": True,
                "heartbeat": True,
            },
        })

    def assert_close_code(self, websocket, expected_code):
        with self.assertRaises(WebSocketDisconnect) as context:
            websocket.receive_json()

        self.assertEqual(context.exception.code, expected_code)

    def test_missing_authorization_is_rejected(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(
                "/computer/agent/ws"
            ):
                pass

    def test_invalid_device_token_is_rejected(self):
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(
                "/computer/agent/ws",
                headers=self.ws_headers("invalid-token-value"),
            ):
                pass

    def test_revoked_device_token_is_rejected(self):
        revoked = self.registry.revoke_device(
            "customer-A",
            self.device["device_record_id"],
        )
        self.assertTrue(revoked)

        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(
                "/computer/agent/ws",
                headers=self.ws_headers(),
            ):
                pass

    def test_valid_device_connects_and_completes_heartbeat(self):
        with patch.object(
            main, "AGENT_WS_HEARTBEAT_INTERVAL", 0
        ):
            with self.client.websocket_connect(
                "/computer/agent/ws",
                headers=self.ws_headers(),
            ) as websocket:

                self.send_hello(websocket)

                status = websocket.receive_json()
                self.assertEqual(status["type"], "server_status")
                self.assertEqual(status["status"], "connected")

                ping = websocket.receive_json()
                self.assertEqual(ping["type"], "ping")

                websocket.send_json({
                    "type": "pong",
                    "id": ping["id"],
                })

                next_ping = websocket.receive_json()
                self.assertEqual(next_ping["type"], "ping")
              
    
    def test_valid_command_result_is_accepted_during_heartbeat(self):
        with patch.object(
            main,
            "AGENT_WS_HEARTBEAT_INTERVAL",
            0,
        ):
            with patch.object(
                main._agent_connections,
                "resolve_command",
                new_callable=AsyncMock,
                return_value=True,
            ) as resolve_command:
                with self.client.websocket_connect(
                    "/computer/agent/ws",
                    headers=self.ws_headers(),
                ) as websocket:

                    self.send_hello(websocket)

                    status = websocket.receive_json()
                    self.assertEqual(status["status"], "connected")

                    ping = websocket.receive_json()
                    self.assertEqual(ping["type"], "ping")

                    result = {
                        "type": "command_result",
                        "command_id": str(uuid.uuid4()),
                        "action": "open_app",
                        "success": True,
                        "message": "Application opened",
                    }

                    websocket.send_json(result)

                    # Acknowledge the outstanding heartbeat.
                    websocket.send_json({
                        "type": "pong",
                        "id": ping["id"],
                    })

                    next_ping = websocket.receive_json()
                    self.assertEqual(next_ping["type"], "ping")

                    resolve_command.assert_awaited_once()

                    call_args = resolve_command.await_args.args

                    self.assertEqual(
                        call_args[0],
                        self.device["device_record_id"],
                    )

                    self.assertEqual(
                        call_args[2],
                        result,
                    )

                    self.assertEqual(
                        type(call_args[1]).__name__,
                        "WebSocket",
                    )

    def test_unresolved_command_result_closes_websocket(self):
        with patch.object(
            main._agent_connections,
            "resolve_command",
            new_callable=AsyncMock,
            return_value=False,
        ):
            with self.client.websocket_connect(
                "/computer/agent/ws",
                headers=self.ws_headers(),
            ) as websocket:

                self.send_hello(websocket)

                status = websocket.receive_json()
                self.assertEqual(status["status"], "connected")

                ping = websocket.receive_json()
                self.assertEqual(ping["type"], "ping")

                websocket.send_json({
                    "type": "command_result",
                    "command_id": str(uuid.uuid4()),
                    "action": "open_app",
                    "success": True,
                    "message": "Application opened",
                })

                self.assert_close_code(websocket, 4403)
            

    def test_forged_device_id_is_rejected(self):
        with self.client.websocket_connect(
            "/computer/agent/ws",
            headers=self.ws_headers(),
        ) as websocket:

            self.send_hello(
                websocket,
                device_id=str(uuid.uuid4()),
            )

            self.assert_close_code(websocket, 4403)

    def test_invalid_protocol_version_is_rejected(self):
        with self.client.websocket_connect(
            "/computer/agent/ws",
            headers=self.ws_headers(),
        ) as websocket:

            self.send_hello(websocket, version=99)
            self.assert_close_code(websocket, 4406)

    def test_malformed_json_is_rejected(self):
        with self.client.websocket_connect(
            "/computer/agent/ws",
            headers=self.ws_headers(),
        ) as websocket:

            websocket.send_text("{invalid-json")
            self.assert_close_code(websocket, 4400)

    def test_oversized_hello_message_is_rejected(self):
        with self.client.websocket_connect(
            "/computer/agent/ws",
            headers=self.ws_headers(),
        ) as websocket:

            websocket.send_text(
                " " * (main.AGENT_WS_MAX_MESSAGE_BYTES + 1)
            )
            self.assert_close_code(websocket, 4409)

    def test_binary_hello_message_is_rejected(self):
        with self.client.websocket_connect(
            "/computer/agent/ws",
            headers=self.ws_headers(),
        ) as websocket:

            websocket.send_bytes(b"binary-data")
            self.assert_close_code(websocket, 4400)

    def test_unauthorized_message_during_heartbeat_is_rejected(self):
        with self.client.websocket_connect(
            "/computer/agent/ws",
            headers=self.ws_headers(),
        ) as websocket:

            self.send_hello(websocket)

            status = websocket.receive_json()
            self.assertEqual(status["status"], "connected")

            ping = websocket.receive_json()
            self.assertEqual(ping["type"], "ping")

            websocket.send_json({
                "type": "execute_command",
                "command": "unauthorized",
            })

            self.assert_close_code(websocket, 4400)

    def test_mismatched_heartbeat_id_is_rejected(self):
        with self.client.websocket_connect(
            "/computer/agent/ws",
            headers=self.ws_headers(),
        ) as websocket:

            self.send_hello(websocket)
            websocket.receive_json()

            ping = websocket.receive_json()
            self.assertEqual(ping["type"], "ping")

            websocket.send_json({
                "type": "pong",
                "id": "forged-heartbeat-id",
            })

            self.assert_close_code(websocket, 4403)
    
    
    
    
    def test_owner_revocation_closes_active_websocket(self):
        with self.client.websocket_connect(
            "/computer/agent/ws",
            headers=self.ws_headers(),
        ) as websocket:

            # Complete device handshake.
            self.send_hello(websocket)

            status = websocket.receive_json()
            self.assertEqual(status["type"], "server_status")
            self.assertEqual(status["status"], "connected")

            # Receive the first heartbeat ping.
            ping = websocket.receive_json()
            self.assertEqual(ping["type"], "ping")

            # Owner revokes the device through the real API.
            response = self.client.delete(
                f"/computer/agent/devices/{self.device['device_record_id']}",
                headers=self.customer_headers,
            )

            self.assertEqual(response.status_code, 200, response.text)

            # Agent must receive the revocation notification.
            notification = websocket.receive_json()
            self.assertEqual(notification["type"], "device_revoked")

            # Server must close the active WebSocket.
            self.assert_close_code(websocket, 4410)

        # Revoked device token must no longer authenticate.
        self.assertIsNone(
            self.registry.authenticate_device(
                self.device["device_token"]
            )
        )
         


if __name__ == "__main__":
    unittest.main(verbosity=2)
