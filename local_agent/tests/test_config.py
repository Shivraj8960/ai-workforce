import unittest
from unittest.mock import patch

from local_agent.config import AgentConfig


class ConfigTests(unittest.TestCase):
    def test_local_websocket_is_allowed(self):
        with patch.dict("os.environ", {
            "NEX_AGENT_WS_URL": "ws://127.0.0.1:8000/computer/agent/ws",
            "NEX_AGENT_DEVICE_TOKEN": "x" * 40,
        }, clear=True):
            config = AgentConfig.from_environment()
            self.assertEqual(config.websocket_url,
                             "ws://127.0.0.1:8000/computer/agent/ws")

    def test_plain_websocket_remote_is_rejected(self):
        with patch.dict("os.environ", {
            "NEX_AGENT_WS_URL": "ws://example.com/agent",
            "NEX_AGENT_DEVICE_TOKEN": "x" * 40,
        }, clear=True):
            with self.assertRaises(ValueError):
                AgentConfig.from_environment()

    def test_missing_token_is_rejected(self):
        with patch.dict("os.environ", {
            "NEX_AGENT_WS_URL": "ws://localhost:8000/agent",
        }, clear=True):
            with self.assertRaises(ValueError):
                AgentConfig.from_environment()


if __name__ == "__main__":
    unittest.main()
