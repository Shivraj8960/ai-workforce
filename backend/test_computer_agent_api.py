import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# Isolated bootstrap DB: importing main.py must never touch production DB.
_BOOTSTRAP_DIR = tempfile.TemporaryDirectory()
_BOOTSTRAP_DB = str(Path(_BOOTSTRAP_DIR.name) / "bootstrap.db")

_original_connect = sqlite3.connect


def _isolated_connect(*args, **kwargs):
    return _original_connect(_BOOTSTRAP_DB, **kwargs)


os.environ["NEX_ENV"] = "development"
os.environ["NEX_JWT_SECRET"] = "test-secret-key-for-nex-ai-api-tests-only-123456"

with patch("sqlite3.connect", side_effect=_isolated_connect):
    import main

from fastapi.testclient import TestClient

from computer_agent.approval_store import PersistentApprovalManager
from computer_agent.permissions import ActionCategory
from computer_agent.runtime.adapter import AdapterResult
from computer_agent.service import ComputerAgentService


class FakeDesktopAdapter:
    """Never launches a real application."""

    def __init__(self):
        self.executed = []

    async def execute_action(self, action, payload):
        self.executed.append((action, dict(payload)))
        return AdapterResult(
            success=True,
            action=action,
            message="Mock application launch successful",
            data={"app": payload["app"], "mocked": True},
        )


class ComputerAgentAPITests(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "workforce-test.db")
        self.old_database = main.DATABASE
        self.old_service = main._computer_agent_service

        # All application DB operations are redirected to this test DB.
        main.DATABASE = self.db_path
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
        connection.execute(
            """
            INSERT INTO customers
                (id, email, password_hash, role, is_active)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("customer-B", "b@test.local", "not-used", "customer", 1),
        )
        connection.commit()
        connection.close()

        self.adapter = FakeDesktopAdapter()
        manager = PersistentApprovalManager(
            db_path=Path(self.temp_dir.name) / "approvals-test.db"
        )
        self.service = ComputerAgentService(
            approval_manager=manager,
            adapter=self.adapter,
        )
        main._computer_agent_service = self.service

        self.client = TestClient(main.app)

        self.token_a = main.create_access_token("customer-A")
        self.token_b = main.create_access_token("customer-B")

        self.headers_a = {"Authorization": f"Bearer {self.token_a}"}
        self.headers_b = {"Authorization": f"Bearer {self.token_b}"}

    def tearDown(self):
        self.client.close()
        main.DATABASE = self.old_database
        main._computer_agent_service = self.old_service
        self.temp_dir.cleanup()

    def create_request(self, headers=None, app="firefox"):
        response = self.client.post(
            "/computer/actions/request",
            json={"app": app},
            headers=headers or self.headers_a,
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["request_id"]

    def test_unauthenticated_request_is_rejected(self):
        response = self.client.get("/computer/audit")
        self.assertEqual(response.status_code, 401)

    def test_customer_b_cannot_approve_customer_a_request(self):
        request_id = self.create_request()

        response = self.client.post(
            f"/computer/actions/{request_id}/approve",
            headers=self.headers_b,
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.adapter.executed, [])

    def test_execution_without_approval_is_rejected(self):
        request_id = self.create_request()

        response = self.client.post(
            f"/computer/actions/{request_id}/execute",
            json={"app": "firefox"},
            headers=self.headers_a,
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.adapter.executed, [])

    def test_modified_payload_is_rejected(self):
        request_id = self.create_request(app="firefox")

        approved = self.client.post(
            f"/computer/actions/{request_id}/approve",
            headers=self.headers_a,
        )
        self.assertEqual(approved.status_code, 200)

        response = self.client.post(
            f"/computer/actions/{request_id}/execute",
            json={"app": "chromium"},
            headers=self.headers_a,
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.adapter.executed, [])

    def test_consumed_approval_cannot_be_replayed(self):
        request_id = self.create_request()

        approved = self.client.post(
            f"/computer/actions/{request_id}/approve",
            headers=self.headers_a,
        )
        self.assertEqual(approved.status_code, 200)

        first = self.client.post(
            f"/computer/actions/{request_id}/execute",
            json={"app": "firefox"},
            headers=self.headers_a,
        )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["status"], "executed")

        second = self.client.post(
            f"/computer/actions/{request_id}/execute",
            json={"app": "firefox"},
            headers=self.headers_a,
        )

        self.assertEqual(second.status_code, 409)
        self.assertEqual(len(self.adapter.executed), 1)

    def test_audit_events_are_customer_isolated(self):
        self.create_request(headers=self.headers_a)

        response_a = self.client.get(
            "/computer/audit", headers=self.headers_a
        )
        response_b = self.client.get(
            "/computer/audit", headers=self.headers_b
        )

        self.assertEqual(response_a.status_code, 200)
        self.assertEqual(response_b.status_code, 200)
        self.assertGreater(len(response_a.json()["events"]), 0)
        self.assertEqual(response_b.json()["events"], [])

    def test_valid_approval_executes_mock_adapter(self):
        request_id = self.create_request(app="firefox")

        approved = self.client.post(
            f"/computer/actions/{request_id}/approve",
            headers=self.headers_a,
        )
        self.assertEqual(approved.status_code, 200)

        response = self.client.post(
            f"/computer/actions/{request_id}/execute",
            json={"app": "firefox"},
            headers=self.headers_a,
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "executed")
        self.assertEqual(len(self.adapter.executed), 1)
        self.assertEqual(self.adapter.executed[0][1], {"app": "firefox"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
