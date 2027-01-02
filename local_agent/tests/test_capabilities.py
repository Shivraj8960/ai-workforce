import unittest
from unittest.mock import patch

from local_agent.capabilities import detect_capabilities


class CapabilityTests(unittest.TestCase):
    def test_capabilities_are_reported_safely(self):
        result = detect_capabilities()
        self.assertIn("os", result)
        self.assertIn("features", result)
        self.assertFalse(result["features"]["keyboard_control"])
        self.assertFalse(result["features"]["mouse_control"])
        self.assertFalse(result["features"]["application_launch"])

    def test_wayland_session_takes_precedence_over_xwayland_display(self):
        with patch.dict("os.environ", {
            "WAYLAND_DISPLAY": "wayland-synthetic",
            "XDG_SESSION_TYPE": "wayland",
            "DISPLAY": ":xwayland-synthetic",
        }, clear=True), patch("platform.system", return_value="Linux"):
            result = detect_capabilities()
        self.assertEqual(result["display_server"], "wayland")
        self.assertFalse(result["features"]["keyboard_control"])
        self.assertFalse(result["features"]["mouse_control"])


if __name__ == "__main__":
    unittest.main()
