import datetime as dt
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from audit_dependencies import EXPIRES, permitted


class AuditPolicyTests(unittest.TestCase):
    def test_only_exact_finding_before_expiry(self):
        vuln = {"id": "CVE-2026-137940", "aliases": ["GHSA-rr9w-vmjp-9cg9"]}
        before = EXPIRES - dt.timedelta(days=1)
        self.assertTrue(permitted("pillow", "13.0.0", vuln, before))
        self.assertFalse(permitted("pillow", "13.0.0", vuln, EXPIRES))
        self.assertFalse(permitted("pillow", "12.0.0", vuln, before))
        self.assertFalse(permitted("other", "13.0.0", vuln, before))
        self.assertFalse(permitted("pillow", "13.0.0", {"id": "OTHER"}, before))

    def test_every_runtime_package_is_locked(self):
        backend = Path(__file__).resolve().parents[2] / "backend"

        def names(file, pattern):
            return {name.lower() for name in re.findall(pattern, (backend / file).read_text())}
        wanted = names("requirements.txt", r"(?m)^(\w[\w.-]*)")
        self.assertTrue(wanted)
        self.assertEqual(wanted - names("requirements.lock", r"(?m)^([\w.-]+)=="), set())


if __name__ == "__main__":
    unittest.main()
