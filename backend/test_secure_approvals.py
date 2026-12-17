import tempfile
import threading
from pathlib import Path
import time
import unittest

from computer_agent.permissions import (
    ActionCategory,
    PermissionEngine,
    PolicyError,
)
from computer_agent.secure_approvals import SecureApprovalManager


class SecureApprovalTests(unittest.TestCase):

    def setUp(self):
        self.policy = PermissionEngine()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "approvals.db"
        self.manager = SecureApprovalManager(ttl_seconds=120, db_path=self.db_path)
        self.owner = "customer-A"
        self.category = ActionCategory.LOCAL
        self.action = "keyboard_type"
        self.payload = {"text": "Hello"}

    def create(self, owner=None, payload=None):
        owner = self.owner if owner is None else owner
        payload = self.payload if payload is None else payload

        decision = self.policy.check(self.action, self.category)

        return self.manager.create_request(
            owner, self.action, self.category, payload, decision
        )

    def test_customer_can_approve_own_request(self):
        request = self.create()
        self.manager.approve(request.request_id, self.owner)

    def test_other_customer_cannot_approve(self):
        request = self.create()

        with self.assertRaises(PolicyError):
            self.manager.approve(request.request_id, "customer-B")

    def test_other_customer_cannot_consume(self):
        request = self.create()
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
        request = self.create()
        self.manager.approve(request.request_id, self.owner)

        with self.assertRaises(PolicyError):
            self.manager.consume(
                request.request_id,
                self.owner,
                self.action,
                self.category,
                {"text": "Changed"},
            )

    def test_approved_action_consumed_once(self):
        request = self.create()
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

    def test_expired_request_rejected(self):
        manager = SecureApprovalManager(ttl_seconds=1, db_path=self.db_path)
        decision = self.policy.check(self.action, self.category)

        request = manager.create_request(
            self.owner, self.action, self.category,
            self.payload, decision
        )

        time.sleep(1.1)

        with self.assertRaises(PolicyError):
            manager.approve(request.request_id, self.owner)

    def test_audit_events_are_customer_isolated(self):
        self.create(owner="customer-A")
        self.create(owner="customer-B")

        events_a = self.manager.audit_events("customer-A")
        events_b = self.manager.audit_events("customer-B")

        self.assertEqual(len(events_a), 1)
        self.assertEqual(len(events_b), 1)
        self.assertEqual(events_a[0]["owner_id"], "customer-A")

    def test_concurrent_consumption_only_succeeds_once(self):
        request = self.create()
        self.manager.approve(request.request_id, self.owner)

        results = []

        def consume():
            try:
                result = self.manager.consume(
                    request.request_id,
                    self.owner,
                    self.action,
                    self.category,
                    self.payload,
                )
                results.append(result)
            except PolicyError:
                results.append(False)

        threads = [threading.Thread(target=consume) for _ in range(10)]

        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join()

        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 9)

    def test_missing_customer_identity_rejected(self):
        with self.assertRaises(PolicyError):
            self.create(owner="")

    def test_non_serializable_payload_rejected(self):
        with self.assertRaises(PolicyError):
            self.create(payload={"invalid": object()})


if __name__ == "__main__":
    unittest.main(verbosity=2)
