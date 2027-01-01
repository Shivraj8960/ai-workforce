import os
import re
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch


# Import the application only after redirecting its import-time SQLite use to
# a synthetic file. All API tests below use a different fresh synthetic DB.
_BOOTSTRAP_DIR = tempfile.TemporaryDirectory()
_BOOTSTRAP_DB = str(Path(_BOOTSTRAP_DIR.name) / "bootstrap.db")
_original_connect = sqlite3.connect


def _isolated_connect(*args, **kwargs):
    return _original_connect(_BOOTSTRAP_DB, **kwargs)


os.environ["NEX_ENV"] = "development"
os.environ["NEX_JWT_SECRET"] = "test-only-jwt-secret-for-task6-regressions-0001"
with patch("sqlite3.connect", side_effect=_isolated_connect):
    import main

from fastapi.testclient import TestClient

from computer_agent.approval_store import PersistentApprovalManager
from computer_agent.automation import AutomationStore, make_envelope
from computer_agent.device_registry import DeviceRegistry
from computer_agent.service import ComputerAgentService
from database import Database, schema


TEST_RATE_SECRET = "test-only-rate-limit-secret-32-bytes"


class Task6SyntheticSchemaTests(unittest.TestCase):
    def test_fresh_synthetic_database_installs_current_revision(self):
        with tempfile.TemporaryDirectory() as root:
            db = Database(Path(root) / "synthetic.db")
            db.initialize()
            with db.read() as conn:
                self.assertEqual(
                    conn.execute("PRAGMA user_version").fetchone()[0], schema.VERSION
                )
                self.assertIsNotNone(conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='computer_commands'"
                ).fetchone())
                self.assertIsNotNone(conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='device_capabilities'"
                ).fetchone())
                self.assertIsNone(conn.execute("PRAGMA foreign_key_check").fetchone())
                self.assertIsNotNone(conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='ai_models'"
                ).fetchone())


class ComputerAutomationTask6APITests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.old_values = (
            main.DATABASE,
            main._device_registry,
            main._automation_store,
            main._computer_agent_service,
        )
        main.DATABASE = str(root / "synthetic-workforce.db")
        main.init_db()
        with main.database().transaction() as conn:
            for owner, email in (
                ("owner-A", "owner-a@task6.test"),
                ("owner-B", "owner-b@task6.test"),
            ):
                conn.execute("""
                    INSERT INTO customers(id,email,password_hash,role,is_active)
                    VALUES(?,?,?,'customer',1)
                """, (owner, email, "synthetic-not-used"))

        self.registry = DeviceRegistry(
            database=main.database(),
            rate_limit_secret=TEST_RATE_SECRET,
        )
        main._device_registry = self.registry
        main._automation_store = AutomationStore(main.database)
        approvals = PersistentApprovalManager(database=main.database())
        main._computer_agent_service = ComputerAgentService(
            approval_manager=approvals,
        )
        self.client = TestClient(main.app)
        self.headers_a = {
            "Authorization": f"Bearer {main.create_access_token('owner-A')}",
        }
        self.headers_b = {
            "Authorization": f"Bearer {main.create_access_token('owner-B')}",
        }
        self.device = self._pair_device()
        self.registry.store_capabilities(
            "owner-A",
            self.device["device_record_id"],
            {
                "os": "Linux",
                "features": {
                    "application_launch": False,
                    "browser_automation": False,
                    "file_operations": True,
                    "screen_capture": False,
                    "active_window": False,
                    "mouse_control": False,
                    "keyboard_control": False,
                },
            },
            protocol_version=2,
        )
        self.manager = main._agent_connections
        self.connected_patch = patch.object(self.manager, "connected", return_value=True)
        self.send_patch = patch.object(
            self.manager,
            "send_command",
            new_callable=AsyncMock,
            side_effect=self._send_command,
        )
        self.notify_patch = patch.object(
            self.manager,
            "notify_owner",
            new_callable=AsyncMock,
            return_value=1,
        )
        self.connected_patch.start()
        self.send_patch.start()
        self.notify_patch.start()
        self.sent_commands = []

    def tearDown(self):
        self.notify_patch.stop()
        self.send_patch.stop()
        self.connected_patch.stop()
        self.client.close()
        (
            main.DATABASE,
            main._device_registry,
            main._automation_store,
            main._computer_agent_service,
        ) = self.old_values
        self.temp_dir.cleanup()

    def _pair_device(self):
        pairing = self.client.post(
            "/computer/agent/pairing-codes",
            headers=self.headers_a,
        )
        self.assertEqual(pairing.status_code, 201, pairing.text)
        paired = self.client.post("/computer/agent/pair", json={
            "pairing_code": pairing.json()["pairing_code"],
            "device_id": str(uuid.uuid4()),
            "device_name": "Synthetic Task 6 Device",
        })
        self.assertEqual(paired.status_code, 201, paired.text)
        return paired.json()

    async def _send_command(self, device_record_id, envelope, timeout_seconds=35):
        self.sent_commands.append((device_record_id, envelope, timeout_seconds))
        return {
            "success": True,
            "result": {"synthetic": True},
            "error": None,
        }

    def _grant(self, capability):
        response = self.client.post(
            f"/computer/agent/devices/{self.device['device_record_id']}/permissions",
            headers=self.headers_a,
            json={
                "capability": capability,
                "scope": {},
                "approval_required": False,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)

    def test_read_action_requires_owner_grant_and_protocol_capability(self):
        path = f"/computer/agent/devices/{self.device['device_record_id']}/commands"
        without_grant = self.client.post(
            path,
            headers=self.headers_a,
            json={"action": "file_list", "parameters": {"path": "."}},
        )
        self.assertEqual(without_grant.status_code, 403)

        unsupported_approval = self.client.post(
            f"/computer/agent/devices/{self.device['device_record_id']}/permissions",
            headers=self.headers_a,
            json={
                "capability": "file.read",
                "scope": {},
                "approval_required": True,
            },
        )
        self.assertEqual(unsupported_approval.status_code, 422)

        self._grant("file.read")
        response = self.client.post(
            path,
            headers=self.headers_a,
            json={"action": "file_list", "parameters": {"path": "."}},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["state"], "completed")
        self.assertEqual(len(self.sent_commands), 1)
        sent = self.sent_commands[0][1]
        self.assertEqual(sent["customer_id"], "owner-A")
        self.assertEqual(sent["device_record_id"], self.device["device_record_id"])
        self.assertEqual(sent["execution_status"], "dispatched")
        self.assertEqual(response.json()["result"], {"synthetic": True})
        listed = self.client.get(
            "/computer/agent/commands",
            headers=self.headers_a,
        ).json()["commands"]
        self.assertEqual(listed[0]["result"], {"synthetic": True})

    def test_browser_navigation_is_scoped_and_waits_for_approval(self):
        with main.database().transaction() as conn:
            conn.execute("""
                UPDATE device_capabilities SET capabilities_json=?
                WHERE owner_id=? AND device_record_id=?
            """, (
                '{"features":{"browser_automation":true}}',
                "owner-A",
                self.device["device_record_id"],
            ))
        response = self.client.post(
            f"/computer/agent/devices/{self.device['device_record_id']}/permissions",
            headers=self.headers_a,
            json={
                "capability": "browser.navigate",
                "scope": {"hosts": ["example.com"]},
                "approval_required": False,
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        path = f"/computer/agent/devices/{self.device['device_record_id']}/commands"
        blocked = self.client.post(
            path,
            headers=self.headers_a,
            json={
                "action": "browser_open",
                "parameters": {"url": "https://outside.test"},
            },
        )
        self.assertEqual(blocked.status_code, 403)

        allowed = self.client.post(
            path,
            headers=self.headers_a,
            json={
                "action": "browser_open",
                "parameters": {"url": "https://docs.example.com"},
            },
        )
        self.assertEqual(allowed.status_code, 201, allowed.text)
        self.assertEqual(allowed.json()["status"], "awaiting_approval")
        command = self.client.get(
            f"/computer/agent/commands/{allowed.json()['command_id']}",
            headers=self.headers_a,
        ).json()
        self.assertEqual(command["required_permissions"], [
            "browser.host:example.com", "browser.navigate",
        ])
        self.assertRegex(command["parameters"]["session_id"], re.compile(r"^[0-9a-f]{32}$"))
        narrowed = self.client.post(
            f"/computer/agent/devices/{self.device['device_record_id']}/permissions",
            headers=self.headers_a,
            json={
                "capability": "browser.navigate",
                "scope": {"hosts": ["docs.example.com"]},
                "approval_required": False,
            },
        )
        self.assertEqual(narrowed.status_code, 201, narrowed.text)
        approved = self.client.post(
            f"/computer/agent/commands/{allowed.json()['command_id']}/approve",
            headers=self.headers_a,
        )
        self.assertEqual(approved.status_code, 409)
        self.assertEqual(self.sent_commands, [])

    def test_sensitive_file_write_waits_for_owner_approval_and_is_one_time(self):
        self._grant("file.write")
        path = f"/computer/agent/devices/{self.device['device_record_id']}/commands"
        requested = self.client.post(
            path,
            headers=self.headers_a,
            json={
                "action": "file_write",
                "parameters": {"path": "notes.txt", "content": "synthetic"},
            },
        )
        self.assertEqual(requested.status_code, 201, requested.text)
        self.assertEqual(requested.json()["status"], "awaiting_approval")
        command_id = requested.json()["command_id"]
        self.assertEqual(self.sent_commands, [])

        approved = self.client.post(
            f"/computer/agent/commands/{command_id}/approve",
            headers=self.headers_a,
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["state"], "completed")
        self.assertEqual(len(self.sent_commands), 1)
        self.assertEqual(
            self.sent_commands[0][1]["approval_reference"],
            requested.json()["approval_reference"],
        )

        replay = self.client.post(
            f"/computer/agent/commands/{command_id}/dispatch",
            headers=self.headers_a,
        )
        self.assertEqual(replay.status_code, 409)
        self.assertEqual(len(self.sent_commands), 1)

    def test_window_observation_uses_owner_grant_and_window_capability(self):
        with main.database().transaction() as conn:
            conn.execute("""
                UPDATE device_capabilities SET capabilities_json=?
                WHERE owner_id=? AND device_record_id=?
            """, (
                '{"features":{"window_enumeration":true}}',
                "owner-A",
                self.device["device_record_id"],
            ))
        self._grant("screen.observe")
        response = self.client.post(
            f"/computer/agent/devices/{self.device['device_record_id']}/commands",
            headers=self.headers_a,
            json={"action": "list_windows", "parameters": {}},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["state"], "completed")
        self.assertEqual(self.sent_commands[0][1]["action"], "list_windows")
        self.assertIsNone(self.sent_commands[0][1]["approval_reference"])

    def test_drag_requires_one_time_approval_and_permission_revocation_cancels_it(self):
        with main.database().transaction() as conn:
            conn.execute("""
                UPDATE device_capabilities SET capabilities_json=?
                WHERE owner_id=? AND device_record_id=?
            """, (
                '{"features":{"mouse_control":true}}',
                "owner-A",
                self.device["device_record_id"],
            ))
        self._grant("desktop.pointer")
        path = f"/computer/agent/devices/{self.device['device_record_id']}/commands"
        requested = self.client.post(
            path,
            headers=self.headers_a,
            json={
                "action": "mouse_drag",
                "parameters": {
                    "from_x": 1, "from_y": 2, "to_x": 10, "to_y": 20,
                    "duration_ms": 100,
                },
            },
        )
        self.assertEqual(requested.status_code, 201, requested.text)
        self.assertEqual(requested.json()["status"], "awaiting_approval")
        self.assertEqual(self.sent_commands, [])

        with patch.object(
            self.manager, "cancel_command", new_callable=AsyncMock,
            return_value=True,
        ) as cancel:
            revoked = self.client.delete(
                f"/computer/agent/devices/{self.device['device_record_id']}"
                "/permissions/desktop.pointer",
                headers=self.headers_a,
            )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        cancel.assert_awaited_once_with(
            self.device["device_record_id"], requested.json()["command_id"],
        )
        command = self.client.get(
            f"/computer/agent/commands/{requested.json()['command_id']}",
            headers=self.headers_a,
        )
        self.assertEqual(command.status_code, 200)
        self.assertEqual(command.json()["state"], "cancelled")
        approval = self.client.post(
            f"/computer/agent/commands/{requested.json()['command_id']}/approve",
            headers=self.headers_a,
        )
        self.assertEqual(approval.status_code, 409)
        self.assertEqual(self.sent_commands, [])

    def test_permission_revocation_sends_cancel_for_dispatched_command(self):
        with main.database().transaction() as conn:
            conn.execute("""
                UPDATE device_capabilities SET capabilities_json=?
                WHERE owner_id=? AND device_record_id=?
            """, (
                '{"features":{"keyboard_control":true}}',
                "owner-A",
                self.device["device_record_id"],
            ))
        self._grant("desktop.keyboard")
        requested = self.client.post(
            f"/computer/agent/devices/{self.device['device_record_id']}/commands",
            headers=self.headers_a,
            json={
                "action": "keyboard_shortcut",
                "parameters": {"keys": ["CTRL", "L"]},
            },
        )
        self.assertEqual(requested.status_code, 201, requested.text)
        command_id = requested.json()["command_id"]
        approval_reference = requested.json()["approval_reference"]
        store = main.get_automation_store()
        main.get_computer_agent_service().approve_action(
            "owner-A", approval_reference,
        )
        store.transition("owner-A", command_id, "approved", detail="Synthetic approval")
        store.claim_dispatch("owner-A", command_id)

        with patch.object(
            self.manager, "cancel_command", new_callable=AsyncMock,
            return_value=True,
        ) as cancel:
            revoked = self.client.delete(
                f"/computer/agent/devices/{self.device['device_record_id']}"
                "/permissions/desktop.keyboard",
                headers=self.headers_a,
            )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        cancel.assert_awaited_once_with(self.device["device_record_id"], command_id)
        self.assertEqual(store.get_command("owner-A", command_id)["state"], "cancelled")

    def test_shortcuts_and_window_geometry_reject_malformed_parameters(self):
        from computer_agent.automation import validate_parameters

        self.assertEqual(
            validate_parameters("keyboard_shortcut", {"keys": ["CTRL", "L"]})[1:],
            ("desktop.keyboard", True),
        )
        self.assertEqual(
            validate_parameters(
                "resize_window",
                {"window_id": "0x1234", "width": 1024, "height": 768},
            )[1:],
            ("desktop.window", True),
        )
        for action, parameters in (
            ("keyboard_shortcut", {"keys": ["CTRL", "V"]}),
            ("keyboard_shortcut", {"keys": ["CTRL", "L", "ENTER"]}),
            ("keyboard_type", {"text": "password: synthetic"}),
            ("resize_window", {"window_id": "0x1234", "width": True, "height": 768}),
            ("focus_window", {"window_id": "0x1234;rm"}),
        ):
            with self.subTest(action=action, parameters=parameters):
                with self.assertRaises(ValueError):
                    validate_parameters(action, parameters)

    def test_unexpected_dispatch_transport_failure_is_uncertain_and_sanitized(self):
        self._grant("file.read")
        self.manager.send_command.side_effect = RuntimeError(
            "synthetic private transport detail",
        )
        response = self.client.post(
            f"/computer/agent/devices/{self.device['device_record_id']}/commands",
            headers=self.headers_a,
            json={"action": "file_list", "parameters": {"path": "."}},
        )
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("synthetic private transport detail", response.text)
        command = self.client.get(
            "/computer/agent/commands",
            headers=self.headers_a,
        ).json()["commands"][0]
        self.assertEqual(command["state"], "uncertain")
        self.assertIn("transport failure", command["last_error"])

    def test_owner_isolation_for_device_permissions_and_commands(self):
        self._grant("file.read")
        requested = self.client.post(
            f"/computer/agent/devices/{self.device['device_record_id']}/commands",
            headers=self.headers_a,
            json={"action": "file_list", "parameters": {"path": "."}},
        )
        self.assertEqual(requested.status_code, 201, requested.text)
        command_id = requested.json()["id"]
        device_id = self.device["device_record_id"]

        foreign_permissions = self.client.get(
            f"/computer/agent/devices/{device_id}/permissions",
            headers=self.headers_b,
        )
        foreign_command = self.client.get(
            f"/computer/agent/commands/{command_id}",
            headers=self.headers_b,
        )
        self.assertEqual(foreign_permissions.status_code, 404)
        self.assertEqual(foreign_command.status_code, 404)
        self.assertEqual(
            self.client.get("/computer/agent/commands", headers=self.headers_b)
            .json()["commands"],
            [],
        )

    def test_unsupported_reported_feature_is_rejected(self):
        self._grant("screen.capture")
        response = self.client.post(
            f"/computer/agent/devices/{self.device['device_record_id']}/commands",
            headers=self.headers_a,
            json={"action": "capture_screen", "parameters": {}},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.sent_commands, [])

    def test_cancel_and_emergency_stop_revoke_pending_approval(self):
        self._grant("file.write")
        path = f"/computer/agent/devices/{self.device['device_record_id']}/commands"
        requested = self.client.post(
            path,
            headers=self.headers_a,
            json={
                "action": "file_write",
                "parameters": {"path": "pending.txt", "content": "synthetic"},
            },
        )
        command_id = requested.json()["command_id"]

        cancelled = self.client.post(
            f"/computer/agent/commands/{command_id}/cancel",
            headers=self.headers_a,
        )
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.assertEqual(cancelled.json()["state"], "cancelled")
        self.assertEqual(self.sent_commands, [])

        pending = self.client.post(
            path,
            headers=self.headers_a,
            json={
                "action": "file_write",
                "parameters": {"path": "stopped.txt", "content": "synthetic"},
            },
        )
        pending_id = pending.json()["command_id"]
        stopped = self.client.post(
            "/computer/agent/emergency-stop",
            headers=self.headers_a,
            json={"reason": "Synthetic regression stop"},
        )
        self.assertEqual(stopped.status_code, 200, stopped.text)
        self.assertTrue(stopped.json()["stopped"])
        self.assertEqual(self.client.get(
            f"/computer/agent/commands/{pending_id}",
            headers=self.headers_a,
        ).json()["state"], "cancelled")
        self.assertEqual(self.client.get(
            "/computer/agent/status",
            headers=self.headers_a,
        ).json()["emergency_stop"], True)

        blocked = self.client.post(
            path,
            headers=self.headers_a,
            json={"action": "file_list", "parameters": {"path": "."}},
        )
        self.assertEqual(blocked.status_code, 423)
        self.assertEqual(self.sent_commands, [])

        resumed = self.client.post(
            "/computer/agent/emergency-resume",
            headers=self.headers_a,
        )
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertFalse(resumed.json()["stopped"])


class ComputerEnvelopeValidationTests(unittest.TestCase):
    def test_browser_download_path_is_validated_before_dispatch(self):
        from computer_agent.automation import validate_parameters

        with self.assertRaises(ValueError):
            validate_parameters("browser_download", {
                "session_id": "a" * 32,
                "selector": "text:Download",
                "path": "../outside.txt",
            })

    def test_malformed_action_parameters_raise_validation_errors(self):
        from computer_agent.automation import validate_parameters

        for action, params in (
            ([], {}),
            ("mouse_click", {"x": 1, "y": 1, "button": [], "clicks": 1}),
            ("open_app", {"app": []}),
            ("browser_read", {"session_id": "a" * 32, "mode": []}),
        ):
            with self.subTest(action=action):
                with self.assertRaises(ValueError):
                    validate_parameters(action, params)

    def test_envelope_rejects_unexpected_permission_scopes(self):
        now = __import__("time").time()
        envelope = make_envelope(
            command_id=str(uuid.uuid4()),
            owner_id="owner-A",
            device_record_id=str(uuid.uuid4()),
            workflow_id=None,
            task_id=None,
            action="file_list",
            parameters={"path": "."},
            expires_at=int(now) + 30,
            required_permissions=["file.read", "unexpected.scope"],
            approval_reference=None,
        )
        with self.assertRaises(ValueError):
            from computer_agent.automation import validate_envelope
            validate_envelope(
                {**envelope, "execution_status": "dispatched"},
                owner_id="owner-A",
                device_record_id=envelope["device_record_id"],
                now=int(now),
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
