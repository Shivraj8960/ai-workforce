import unittest

from local_agent.capabilities import detect_capabilities


class CapabilityTests(unittest.TestCase):
    def test_capabilities_are_reported_safely(self):
        result = detect_capabilities()
        self.assertIn("os", result)
        self.assertIn("features", result)
        self.assertFalse(result["features"]["keyboard_control"])
        self.assertFalse(result["features"]["mouse_control"])
        self.assertFalse(result["features"]["application_launch"])


if __name__ == "__main__":
    unittest.main()
