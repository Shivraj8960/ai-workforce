import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from computer_agent.device_registry import DeviceRegistry


class RateLimiterTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "devices.db"
        self.registry = DeviceRegistry(
            self.db_path,
            rate_limit_secret="test-secret-for-rate-limiter-32-bytes",
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_allows_requests_within_limit(self):
        for _ in range(5):
            self.assertTrue(
                self.registry.check_rate_limit(
                    "pairing_create", "customer-1", 5, 900
                )
            )

    def test_blocks_requests_after_limit(self):
        for _ in range(5):
            self.registry.check_rate_limit(
                "pairing_create", "customer-1", 5, 900
            )

        self.assertFalse(
            self.registry.check_rate_limit(
                "pairing_create", "customer-1", 5, 900
            )
        )

    def test_customer_counters_are_isolated(self):
        for _ in range(5):
            self.registry.check_rate_limit(
                "pairing_create", "customer-1", 5, 900
            )

        self.assertTrue(
            self.registry.check_rate_limit(
                "pairing_create", "customer-2", 5, 900
            )
        )

    def test_ip_exchange_counters_are_isolated(self):
        for _ in range(10):
            self.registry.check_rate_limit(
                "pairing_exchange", "192.0.2.1", 10, 900
            )

        self.assertFalse(
            self.registry.check_rate_limit(
                "pairing_exchange", "192.0.2.1", 10, 900
            )
        )

        self.assertTrue(
            self.registry.check_rate_limit(
                "pairing_exchange", "192.0.2.2", 10, 900
            )
        )

    def test_scopes_are_isolated(self):
        self.assertTrue(
            self.registry.check_rate_limit(
                "pairing_create", "same-id", 1, 900
            )
        )

        self.assertTrue(
            self.registry.check_rate_limit(
                "pairing_exchange", "same-id", 1, 900
            )
        )

    def test_missing_secret_fails_closed(self):
        registry = DeviceRegistry(
            Path(self.temp_dir.name) / "without-secret.db",
            rate_limit_secret="",
        ) if False else DeviceRegistry(
            Path(self.temp_dir.name) / "without-secret.db",
            rate_limit_secret=None,
        )

        with patch.dict(
            "os.environ", {}, clear=True
        ):
            registry._rate_limit_secret = None

            with self.assertRaises(RuntimeError):
                registry.check_rate_limit(
                    "pairing_create", "customer-1", 5, 900
                )

    def test_raw_identifier_is_not_stored(self):
        identifier = "customer-private-identifier"

        self.registry.check_rate_limit(
            "pairing_create", identifier, 5, 900
        )

        with sqlite3.connect(self.db_path) as connection:
            rows = connection.execute(
                "SELECT identifier_hash FROM rate_limit_events"
            ).fetchall()

        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0][0], identifier)
        self.assertEqual(len(rows[0][0]), 64)

    def test_invalid_scope_is_rejected(self):
        with self.assertRaises(ValueError):
            self.registry.check_rate_limit(
                "unknown_scope", "customer-1", 5, 900
            )

    def test_cleanup_removes_old_events(self):
        self.registry.check_rate_limit(
            "pairing_create", "customer-1", 5, 900
        )

        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                "UPDATE rate_limit_events SET attempted_at = 1"
            )

        deleted = self.registry.cleanup_rate_limits(86400)

        self.assertEqual(deleted, 1)

    def test_concurrent_requests_respect_limit(self):
        from concurrent.futures import ThreadPoolExecutor

        def attempt(_):
            return self.registry.check_rate_limit(
                "pairing_create", "customer-concurrent", 5, 900
            )

        with ThreadPoolExecutor(max_workers=10) as executor:
            results = list(executor.map(attempt, range(20)))

        self.assertEqual(sum(results), 5)


if __name__ == "__main__":
    unittest.main()
