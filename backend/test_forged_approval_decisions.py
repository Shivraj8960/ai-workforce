import tempfile
import unittest
from pathlib import Path

from computer_agent.permissions import (
    ActionCategory,
    PermissionEngine,
    PolicyDecision,
    PolicyError,
)
from computer_agent.secure_approvals import SecureApprovalManager
from computer_agent.approval_store import PersistentApprovalManager


class ForgedDecisionTests(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "approvals.db"
        self.owner = "customer-A"
        self.payload = {"text": "Hello"}
        self.forged = PolicyDecision(
            True, True, "Fake approval decision"
        )

    def test_secure_manager_rejects_unknown_action(self):
        manager = SecureApprovalManager(db_path=self.db_path)

        with self.assertRaises(PolicyError):
            manager.create_request(
                self.owner,
                "run_arbitrary_shell",
                ActionCategory.LOCAL,
                self.payload,
                self.forged,
            )

    def test_secure_manager_rejects_read_approval(self):
        manager = SecureApprovalManager(db_path=self.db_path)

        with self.assertRaises(PolicyError):
            manager.create_request(
                self.owner,
                "capture_screen",
                ActionCategory.READ,
                self.payload,
                self.forged,
            )

    def test_persistent_manager_rejects_unknown_action(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = PersistentApprovalManager(
                db_path=Path(directory) / "approvals.db"
            )

            with self.assertRaises(PolicyError):
                manager.create_request(
                    self.owner,
                    "run_arbitrary_shell",
                    ActionCategory.LOCAL,
                    self.payload,
                    self.forged,
                )

    def test_persistent_manager_rejects_read_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            manager = PersistentApprovalManager(
                db_path=Path(directory) / "approvals.db"
            )

            with self.assertRaises(PolicyError):
                manager.create_request(
                    self.owner,
                    "capture_screen",
                    ActionCategory.READ,
                    self.payload,
                    self.forged,
                )

    def test_policy_rejects_invalid_category(self):
        decision = PermissionEngine().check(
            "keyboard_type", "external"
        )
        self.assertFalse(decision.allowed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
