import unittest
import uuid

from local_agent.security import validate_execution_command


class CommandProtocolTests(unittest.TestCase):

    def command(self, action="open_app", payload=None):
        return {
            "type": "execute_command",
            "command_id": str(uuid.uuid4()),
            "action": action,
            "payload": {"app": "firefox"} if payload is None else payload,
        }

    def test_valid_application_command(self):
        command = self.command()
        self.assertEqual(
            validate_execution_command(command), command
        )

    def test_valid_screen_capture_command(self):
        command = self.command("capture_screen", {})
        self.assertEqual(
            validate_execution_command(command), command
        )

    def test_shell_execution_rejected(self):
        with self.assertRaises(ValueError):
            validate_execution_command(
                self.command("shell_exec", {"command": "id"})
            )

    def test_unknown_application_rejected(self):
        with self.assertRaises(ValueError):
            validate_execution_command(
                self.command(payload={"app": "bash"})
            )

    def test_extra_fields_rejected(self):
        command = self.command()
        command["shell"] = "anything"

        with self.assertRaises(ValueError):
            validate_execution_command(command)

    def test_invalid_uuid_rejected(self):
        command = self.command()
        command["command_id"] = "invalid"

        with self.assertRaises(ValueError):
            validate_execution_command(command)

    def test_invalid_capture_payload_rejected(self):
        with self.assertRaises(ValueError):
            validate_execution_command(
                self.command("capture_screen", {"path": "capture.png"})
            )

    def test_parser_accepts_valid_execution_command(self):
        from local_agent.security import parse_server_message
        import json

        command = self.command()
        parsed = parse_server_message(json.dumps(command))
        self.assertEqual(parsed, command)

    def test_parser_rejects_invalid_execution_command(self):
        from local_agent.security import parse_server_message

        with self.assertRaises(ValueError):
            parse_server_message(
                '{"type":"execute_command","command_id":"invalid",'
                '"action":"shell_exec","payload":{}}'
            )


if __name__ == "__main__":
    unittest.main()
