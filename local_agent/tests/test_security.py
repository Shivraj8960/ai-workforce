import unittest

from local_agent.security import parse_server_message


class SecurityTests(unittest.TestCase):
    def test_ping_is_accepted(self):
        self.assertEqual(
            parse_server_message('{"type":"ping","id":"abc"}')["type"],
            "ping",
        )

    def test_execution_command_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_server_message('{"type":"execute","command":"anything"}')

    def test_invalid_json_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_server_message("not-json")

    def test_non_object_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_server_message('["ping"]')


if __name__ == "__main__":
    unittest.main()
