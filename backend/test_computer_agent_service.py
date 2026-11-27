import tempfile
import unittest
from pathlib import Path

from computer_agent.approval_store import PersistentApprovalManager
from computer_agent.permissions import ActionCategory, PolicyError
from computer_agent.service import ComputerAgentService


class ComputerAgentServiceTests(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        manager = PersistentApprovalManager(
            db_path=Path(self.temp_dir.name) / "approvals.db"
        )
        self.service = ComputerAgentService(approval_manager=manager)
        self.owner = "customer-A"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_local_action_creates_owner_bound_approval(self):
        request = self.service.request_action(
            self.owner,
            "keyboard_type",
            ActionCategory.LOCAL,
            {"text": "Hello"},
        )
        self.assertEqual(request.owner_id, self.owner)
        self.assertEqual(request.action, "keyboard_type")

    def test_owner_can_approve_own_request(self):
        request = self.service.request_action(
            self.owner,
            "keyboard_type",
            ActionCategory.LOCAL,
            {"text": "Hello"},
        )
        self.service.approve_action(self.owner, request.request_id)
        events = self.service.audit_events(self.owner)
        self.assertEqual(events[-1]["event"], "approved")

    def test_other_owner_cannot_approve_request(self):
        request = self.service.request_action(
            self.owner,
            "keyboard_type",
            ActionCategory.LOCAL,
            {"text": "Hello"},
        )
        with self.assertRaises(PolicyError):
            self.service.approve_action("customer-B", request.request_id)

    def test_unknown_action_is_rejected(self):
        with self.assertRaises(PolicyError):
            self.service.request_action(
                self.owner,
                "run_arbitrary_shell",
                ActionCategory.LOCAL,
                {},
            )

    def test_read_action_does_not_create_approval(self):
        with self.assertRaises(PolicyError):
            self.service.request_action(
                self.owner,
                "capture_screen",
                ActionCategory.READ,
                {},
            )

    def test_emergency_stop_blocks_new_requests(self):
        self.service.emergency_stop("Test stop")
        self.assertTrue(self.service.stopped)

        with self.assertRaises(PolicyError):
            self.service.request_action(
                self.owner,
                "keyboard_type",
                ActionCategory.LOCAL,
                {"text": "Hello"},
            )

    def test_emergency_stop_blocks_approval(self):
        request = self.service.request_action(
            self.owner,
            "keyboard_type",
            ActionCategory.LOCAL,
            {"text": "Hello"},
        )
        self.service.emergency_stop()

        with self.assertRaises(PolicyError):
            self.service.approve_action(self.owner, request.request_id)

    def test_invalid_payload_is_rejected(self):
        with self.assertRaises(PolicyError):
            self.service.request_action(
                self.owner,
                "keyboard_type",
                ActionCategory.LOCAL,
                "not-a-dictionary",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)


class ComputerAgentExecutionSafetyTests(unittest.TestCase):

    def setUp(self):
        import tempfile
        from pathlib import Path
        from computer_agent.approval_store import PersistentApprovalManager
        from computer_agent.service import ComputerAgentService

        self.temp_dir = tempfile.TemporaryDirectory()
        manager = PersistentApprovalManager(
            db_path=Path(self.temp_dir.name) / "approvals.db"
        )
        self.service = ComputerAgentService(approval_manager=manager)
        self.owner = "customer-A"

    def tearDown(self):
        self.temp_dir.cleanup()

    def create_approved_request(self):
        request = self.service.request_action(
            self.owner,
            "open_app",
            ActionCategory.LOCAL,
            {"app": "firefox"},
        )
        self.service.approve_action(self.owner, request.request_id)
        return request.request_id

    def test_adapter_failure_does_not_restore_consumed_approval(self):
        import asyncio
        from computer_agent.runtime.adapter import AdapterResult

        class FailingAdapter:
            def __init__(self):
                self.calls = 0

            async def execute_action(self, action, payload):
                self.calls += 1
                return AdapterResult(
                    success=False,
                    action=action,
                    message="Simulated adapter failure",
                    data={},
                )

        adapter = FailingAdapter()
        self.service.adapter = adapter
        request_id = self.create_approved_request()

        async def run_test():
            with self.assertRaises(PolicyError):
                await self.service.execute_approved_action(
                    self.owner, request_id, "open_app",
                    ActionCategory.LOCAL, {"app": "firefox"}
                )

            with self.assertRaises(PolicyError):
                await self.service.execute_approved_action(
                    self.owner, request_id, "open_app",
                    ActionCategory.LOCAL, {"app": "firefox"}
                )

        asyncio.run(run_test())

        self.assertEqual(adapter.calls, 1)
        events = self.service.audit_events(self.owner)
        self.assertEqual(events[-1]["event"], "consumed")

    def test_concurrent_execution_uses_approval_only_once(self):
        import asyncio
        from computer_agent.runtime.adapter import AdapterResult

        class SlowAdapter:
            def __init__(self):
                self.calls = 0

            async def execute_action(self, action, payload):
                self.calls += 1
                await asyncio.sleep(0.05)
                return AdapterResult(
                    success=True,
                    action=action,
                    message="Mock launch successful",
                    data={},
                )

        adapter = SlowAdapter()
        self.service.adapter = adapter
        request_id = self.create_approved_request()

        async def run_test():
            async def execute():
                return await self.service.execute_approved_action(
                    self.owner, request_id, "open_app",
                    ActionCategory.LOCAL, {"app": "firefox"}
                )

            results = await asyncio.gather(
                execute(), execute(), return_exceptions=True
            )
            return results

        results = asyncio.run(run_test())

        self.assertEqual(adapter.calls, 1)
        self.assertEqual(sum(isinstance(r, PolicyError) for r in results), 1)
        self.assertEqual(sum(not isinstance(r, Exception) for r in results), 1)

    def test_emergency_stop_during_execution_blocks_success_response(self):
        import asyncio
        from computer_agent.runtime.adapter import AdapterResult

        class WaitingAdapter:
            def __init__(self):
                self.started = asyncio.Event()
                self.release = asyncio.Event()
                self.calls = 0

            async def execute_action(self, action, payload):
                self.calls += 1
                self.started.set()
                await self.release.wait()
                return AdapterResult(
                    success=True,
                    action=action,
                    message="Mock launch completed",
                    data={},
                )

        adapter = WaitingAdapter()
        self.service.adapter = adapter
        request_id = self.create_approved_request()

        async def run_test():
            operation = asyncio.create_task(
                self.service.execute_approved_action(
                    self.owner, request_id, "open_app",
                    ActionCategory.LOCAL, {"app": "firefox"}
                )
            )

            await adapter.started.wait()
            self.service.emergency_stop("Test emergency stop")
            adapter.release.set()

            with self.assertRaises(PolicyError):
                await operation

        asyncio.run(run_test())
        self.assertEqual(adapter.calls, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
