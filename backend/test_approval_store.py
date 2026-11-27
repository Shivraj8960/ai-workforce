import os
import tempfile
import threading
import time
import unittest

from pathlib import Path

from computer_agent.permissions import (
    ActionCategory,
    PermissionEngine,
    PolicyError,
)
from computer_agent.approval_store import PersistentApprovalManager


class PersistentApprovalTests(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "approvals.db"
        self.manager = PersistentApprovalManager(
            db_path=self.db_path,
            ttl_seconds=120,
        )
        self.policy = PermissionEngine()
        self.owner = "customer-A"
        self.action = "keyboard_type"
        self.category = ActionCategory.LOCAL
        self.payload = {"text": "Hello"}
        self.decision = self.policy.check(
            self.action, self.category
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def create_request(self, owner=None, payload=None):
        return self.manager.create_request(
            owner if owner is not None else self.owner,
            self.action,
            self.category,
            payload if payload is not None else self.payload,
            self.decision,
        )

    def test_request_survives_manager_restart(self):
        request = self.create_request()
        self.manager.approve(request.request_id, self.owner)

        restarted = PersistentApprovalManager(
            db_path=self.db_path,
            ttl_seconds=120,
        )

        self.assertTrue(restarted.consume(
            request.request_id,
            self.owner,
            self.action,
            self.category,
            self.payload,
        ))

    def test_other_customer_cannot_approve(self):
        request = self.create_request()

        with self.assertRaises(PolicyError):
            self.manager.approve(request.request_id, "customer-B")

    def test_other_customer_cannot_consume(self):
        request = self.create_request()
        self.manager.approve(request.request_id, self.owner)

        with self.assertRaises(PolicyError):
            self.manager.consume(
                request.request_id,
                "customer-B",
                self.action,
                self.category,
                self.payload,
            )

    def test_changed_payload_rejected(self):
        request = self.create_request()
        self.manager.approve(request.request_id, self.owner)

        with self.assertRaises(PolicyError):
            self.manager.consume(
                request.request_id,
                self.owner,
                self.action,
                self.category,
                {"text": "Different"},
            )

    def test_consumption_is_single_use(self):
        request = self.create_request()
        self.manager.approve(request.request_id, self.owner)

        self.assertTrue(self.manager.consume(
            request.request_id,
            self.owner,
            self.action,
            self.category,
            self.payload,
        ))

        with self.assertRaises(PolicyError):
            self.manager.consume(
                request.request_id,
                self.owner,
                self.action,
                self.category,
                self.payload,
            )

    def test_concurrent_consumption_succeeds_once(self):
        request = self.create_request()
        self.manager.approve(request.request_id, self.owner)

        results = []

        def consume():
            try:
                results.append(self.manager.consume(
                    request.request_id,
                    self.owner,
                    self.action,
                    self.category,
                    self.payload,
                ))
            except PolicyError:
                results.append(False)

        threads = [
            threading.Thread(target=consume)
            for _ in range(10)
        ]

        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join()

        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 9)

    def test_expiry_is_persisted(self):
        manager = PersistentApprovalManager(
            db_path=self.db_path,
            ttl_seconds=1,
        )
        request = manager.create_request(
            self.owner,
            self.action,
            self.category,
            self.payload,
            self.decision,
        )

        time.sleep(1.1)

        with self.assertRaises(PolicyError):
            manager.approve(request.request_id, self.owner)

        events = manager.audit_events(self.owner)
        self.assertEqual(events[-1]["event"], "expired")

    def test_audit_history_survives_restart(self):
        request = self.create_request()
        self.manager.approve(request.request_id, self.owner)

        restarted = PersistentApprovalManager(db_path=self.db_path)
        events = restarted.audit_events(self.owner)

        self.assertEqual(
            [event["event"] for event in events],
            ["pending", "approved"],
        )

    def test_audit_is_customer_isolated(self):
        self.create_request(owner="customer-A")
        self.create_request(owner="customer-B")

        events_a = self.manager.audit_events("customer-A")
        events_b = self.manager.audit_events("customer-B")

        self.assertEqual(len(events_a), 1)
        self.assertEqual(len(events_b), 1)

    def test_database_file_permissions(self):
        mode = os.stat(self.db_path).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_invalid_payload_rejected(self):
        with self.assertRaises(PolicyError):
            self.create_request(payload={"bad": object()})


if __name__ == "__main__":
    unittest.main(verbosity=2)
