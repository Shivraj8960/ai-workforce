import tempfile
import unittest
from pathlib import Path

from computer_agent.permissions import (
    ActionCategory,
    ApprovalManager,
    PermissionEngine,
    PolicyError,
)


class PermissionEngineTests(unittest.TestCase):
    def setUp(self):
        self.policy = PermissionEngine()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.approvals = ApprovalManager(ttl_seconds=120, db_path=Path(directory.name) / "local.db")

    def test_read_action_allowed_without_approval(self):
        result = self.policy.check(
            "capture_screen", ActionCategory.READ
        )
        self.assertTrue(result.allowed)
        self.assertFalse(result.requires_approval)

    def test_local_action_requires_approval(self):
        result = self.policy.check(
            "mouse_click", ActionCategory.LOCAL
        )
        self.assertTrue(result.allowed)
        self.assertTrue(result.requires_approval)

    def test_external_action_requires_approval(self):
        result = self.policy.check(
            "publish_post", ActionCategory.EXTERNAL
        )
        self.assertTrue(result.allowed)
        self.assertTrue(result.requires_approval)

    def test_unknown_action_blocked(self):
        result = self.policy.check(
            "run_arbitrary_shell", ActionCategory.LOCAL
        )
        self.assertFalse(result.allowed)

    def test_unapproved_action_cannot_be_consumed(self):
        payload = {"text": "Hello"}
        decision = self.policy.check(
            "keyboard_type", ActionCategory.LOCAL
        )
        request = self.approvals.create_request(
            "keyboard_type", ActionCategory.LOCAL, payload, decision
        )

        with self.assertRaises(PolicyError):
            self.approvals.consume(
                request.request_id, "keyboard_type", payload
            )

    def test_approved_exact_action_can_be_consumed_once(self):
        payload = {"text": "Hello"}
        decision = self.policy.check(
            "keyboard_type", ActionCategory.LOCAL
        )
        request = self.approvals.create_request(
            "keyboard_type", ActionCategory.LOCAL, payload, decision
        )

        self.approvals.approve(request.request_id)

        self.assertTrue(
            self.approvals.consume(
                request.request_id, "keyboard_type", payload
            )
        )

        with self.assertRaises(PolicyError):
            self.approvals.consume(
                request.request_id, "keyboard_type", payload
            )

    def test_changed_payload_is_rejected(self):
        payload = {"text": "Hello"}
        decision = self.policy.check(
            "keyboard_type", ActionCategory.LOCAL
        )
        request = self.approvals.create_request(
            "keyboard_type", ActionCategory.LOCAL, payload, decision
        )

        self.approvals.approve(request.request_id)

        with self.assertRaises(PolicyError):
            self.approvals.consume(
                request.request_id,
                "keyboard_type",
                {"text": "Different text"},
            )

    def test_denied_request_cannot_be_consumed(self):
        payload = {"url": "https://example.com"}
        decision = self.policy.check(
            "publish_post", ActionCategory.EXTERNAL
        )
        request = self.approvals.create_request(
            "publish_post", ActionCategory.EXTERNAL, payload, decision
        )

        self.approvals.deny(request.request_id)

        with self.assertRaises(PolicyError):
            self.approvals.consume(
                request.request_id, "publish_post", payload
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
