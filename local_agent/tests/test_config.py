import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from local_agent.config import AgentConfig
from local_agent.private_files import is_private, make_private


class ConfigTests(unittest.TestCase):
    def load_with_environment(self, values):
        with tempfile.TemporaryDirectory() as state:
            environment = {"XDG_STATE_HOME": state, **values}
            with patch.dict(os.environ, environment, clear=True):
                return AgentConfig.from_environment()

    def test_local_websocket_is_allowed(self):
        config = self.load_with_environment({
            "NEX_AGENT_WS_URL": "ws://127.0.0.1:8000/computer/agent/ws",
            "NEX_AGENT_DEVICE_TOKEN": "x" * 40,
        })
        self.assertEqual(config.websocket_url,
                         "ws://127.0.0.1:8000/computer/agent/ws")

    def test_plain_websocket_remote_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load_with_environment({
            "NEX_AGENT_WS_URL": "ws://example.com/agent",
            "NEX_AGENT_DEVICE_TOKEN": "x" * 40,
            })

    def test_missing_token_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load_with_environment({
                "NEX_AGENT_WS_URL": "ws://localhost:8000/agent",
            })

    def test_safe_reverse_proxy_prefix_is_supported(self):
        config = self.load_with_environment({
            "NEX_AGENT_WS_URL": "wss://nex.test.invalid/tenant/app/computer/agent/ws",
            "NEX_AGENT_DEVICE_TOKEN": "x" * 40,
        })
        self.assertEqual(
            config.websocket_url,
            "wss://nex.test.invalid/tenant/app/computer/agent/ws",
        )

    def test_unsafe_reverse_proxy_path_is_rejected(self):
        with self.assertRaises(ValueError):
            self.load_with_environment({
            "NEX_AGENT_WS_URL": "wss://nex.test.invalid/tenant/%2e%2e/computer/agent/ws",
            "NEX_AGENT_DEVICE_TOKEN": "x" * 40,
            })

    def test_paired_workspaces_are_private_and_customer_device_scoped(self):
        with tempfile.TemporaryDirectory() as state:
            metadata_dir = Path(state) / "nex-ai-agent"
            metadata_dir.mkdir(mode=0o700)
            device_a, device_b = str(uuid.uuid4()), str(uuid.uuid4())
            metadata_path = metadata_dir / "agent.json"

            def configure(customer_id, device_record_id):
                metadata_path.write_text(json.dumps({
                    "device_id": str(uuid.uuid4()),
                    "device_record_id": device_record_id,
                    "customer_id": customer_id,
                    "device_token": "synthetic-device-token-" * 2,
                    "api_base_url": "https://nex.test.invalid",
                }), encoding="utf-8")
                make_private(metadata_path)
                with patch("local_agent.credentials._keyring", return_value=None):
                    with patch.dict(os.environ, {
                        "XDG_STATE_HOME": state,
                        "NEX_AGENT_WS_URL": "wss://nex.test.invalid/computer/agent/ws",
                    }, clear=True):
                        return AgentConfig.from_environment().workspace_directory

            owner_a = configure("synthetic-owner-a", device_a)
            owner_b = configure("synthetic-owner-b", device_a)
            device_b_workspace = configure("synthetic-owner-a", device_b)
            self.assertNotEqual(owner_a, owner_b)
            self.assertNotEqual(owner_a, device_b_workspace)
            for workspace in (owner_a, owner_b, device_b_workspace):
                self.assertTrue(is_private(workspace))


if __name__ == "__main__":
    unittest.main()
