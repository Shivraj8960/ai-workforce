import hashlib
import json
import time
import unittest
import uuid

from local_agent.security import parse_server_message, validate_execution_command


def v2_command(action="file_list", parameters=None, permissions=None, approval=None):
    parameters = {"path": "."} if parameters is None else parameters
    permissions = ["file.read"] if permissions is None else permissions
    envelope = {
        "type": "execute_command",
        "protocol_version": 2,
        "command_id": str(uuid.uuid4()),
        "customer_id": "synthetic-owner",
        "device_record_id": str(uuid.uuid4()),
        "workflow_id": None,
        "task_id": None,
        "action": action,
        "parameters": parameters,
        "expires_at": int(time.time()) + 60,
        "required_permissions": sorted(permissions),
        "approval_reference": approval,
        "execution_status": "dispatched",
    }
    unsigned = {
        key: value for key, value in envelope.items()
        if key not in {"payload_sha256", "execution_status"}
    }
    packed = json.dumps(
        unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False,
    )
    envelope["payload_sha256"] = hashlib.sha256(packed.encode()).hexdigest()
    return envelope


class Task6SecurityTests(unittest.TestCase):
    def test_valid_v2_envelope_is_bound_to_owner_and_device(self):
        command = v2_command()
        self.assertIs(
            validate_execution_command(
                command,
                customer_id=command["customer_id"],
                device_record_id=command["device_record_id"],
            ),
            command,
        )

    def test_owner_device_expiry_and_payload_tampering_are_rejected(self):
        original = v2_command()
        cases = []
        wrong_owner = dict(original, customer_id="other-owner")
        cases.append((wrong_owner, {"customer_id": "synthetic-owner"}))
        wrong_device = dict(original, device_record_id=str(uuid.uuid4()))
        cases.append((wrong_device, {"device_record_id": original["device_record_id"]}))
        expired = dict(original, expires_at=int(time.time()) - 1)
        cases.append((expired, {}))
        tampered = dict(original, parameters={"path": "changed.txt"})
        cases.append((tampered, {}))
        for command, binding in cases:
            with self.subTest(command=command):
                with self.assertRaises(ValueError):
                    validate_execution_command(command, **binding)

    def test_browser_navigation_requires_matching_public_host_scope_and_approval(self):
        command = v2_command(
            "browser_open",
            {"url": "https://docs.example.com", "session_id": "a" * 32},
            ["browser.host:example.com", "browser.navigate"],
            approval="synthetic-approval-reference",
        )
        self.assertIs(validate_execution_command(command), command)

        bad_scope = v2_command(
            "browser_open",
            {"url": "https://docs.example.com", "session_id": "b" * 32},
            ["browser.host:other.test", "browser.navigate"],
            approval="synthetic-approval-reference",
        )
        with self.assertRaises(ValueError):
            validate_execution_command(bad_scope)

        no_approval = v2_command(
            "browser_open",
            {"url": "https://docs.example.com", "session_id": "c" * 32},
            ["browser.host:example.com", "browser.navigate"],
        )
        with self.assertRaises(ValueError):
            validate_execution_command(no_approval)

    def test_malformed_types_and_nonstandard_browser_ports_fail_closed(self):
        malformed_action = v2_command(action=["file_list"])
        malformed_button = v2_command(
            "mouse_click",
            {"x": 1, "y": 2, "button": [], "clicks": 1},
            ["desktop.pointer"],
            "synthetic-approval-reference",
        )
        unsafe_port = v2_command(
            "browser_open",
            {"url": "https://example.com:8443", "session_id": "d" * 32},
            ["browser.host:example.com", "browser.navigate"],
            "synthetic-approval-reference",
        )
        for command in (malformed_action, malformed_button, unsafe_port):
            with self.subTest(action=command["action"]):
                with self.assertRaises(ValueError):
                    validate_execution_command(command)

    def test_linux_desktop_actions_keep_capability_binding_and_one_time_approval(self):
        for action, parameters, permission in (
            (
                "mouse_drag",
                {"from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4, "duration_ms": 250},
                "desktop.pointer",
            ),
            ("keyboard_shortcut", {"keys": ["CTRL", "L"]}, "desktop.keyboard"),
            ("focus_window", {"window_id": "0x1234"}, "desktop.window"),
            (
                "resize_window",
                {"window_id": "0x1234", "width": 1024, "height": 768},
                "desktop.window",
            ),
        ):
            with self.subTest(action=action):
                command = v2_command(
                    action, parameters, [permission], "synthetic-approval",
                )
                self.assertIs(validate_execution_command(command), command)
                without_approval = dict(command, approval_reference=None)
                unsigned = {
                    key: value for key, value in without_approval.items()
                    if key not in {"payload_sha256", "execution_status"}
                }
                packed = json.dumps(
                    unsigned, sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False, allow_nan=False,
                )
                without_approval["payload_sha256"] = hashlib.sha256(packed.encode()).hexdigest()
                with self.assertRaises(ValueError):
                    validate_execution_command(without_approval)

    def test_linux_desktop_malformed_coordinates_keys_and_window_ids_fail_closed(self):
        cases = (
            ("mouse_drag", {
                "from_x": True, "from_y": 2, "to_x": 3, "to_y": 4, "duration_ms": 250,
            }, ["desktop.pointer"], "synthetic-approval"),
            ("mouse_drag", {
                "from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4, "duration_ms": 2501,
            }, ["desktop.pointer"], "synthetic-approval"),
            ("keyboard_shortcut", {"keys": ["CTRL", "V"]},
             ["desktop.keyboard"], "synthetic-approval"),
            ("keyboard_type", {"text": "password: synthetic"},
             ["desktop.keyboard"], "synthetic-approval"),
            ("resize_window", {
                "window_id": "0x1234;rm", "width": 1024, "height": 768,
            }, ["desktop.window"], "synthetic-approval"),
        )
        for action, parameters, permissions, approval in cases:
            with self.subTest(action=action, parameters=parameters):
                with self.assertRaises(ValueError):
                    validate_execution_command(v2_command(
                        action, parameters, permissions, approval,
                    ))

        read_only = v2_command("list_windows", {}, ["screen.observe"])
        self.assertIs(validate_execution_command(read_only), read_only)

    def test_json_duplicate_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            parse_server_message('{"type":"ping","id":"a","id":"b"}')

    def test_server_command_parser_accepts_v2_envelope(self):
        command = v2_command()
        self.assertEqual(
            parse_server_message(json.dumps(command))["command_id"],
            command["command_id"],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
