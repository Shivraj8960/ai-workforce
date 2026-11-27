import os
import stat
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from computer_agent.device_registry import (
    DeviceRegistry,
    DeviceRegistryError,
)


class DeviceRegistryTests(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "devices.db"
        self.registry = DeviceRegistry(self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def pair(self, owner="customer-A", name="Test Desktop"):
        pairing = self.registry.create_pairing_code(owner)
        result = self.registry.exchange_pairing_code(
            pairing["pairing_code"],
            str(uuid.uuid4()),
            name,
        )
        return pairing, result

    def test_database_permissions_are_restricted(self):
        mode = stat.S_IMODE(self.db_path.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_unsafe_database_permissions_are_rejected(self):
        unsafe_db = Path(self.temp_dir.name) / "unsafe.db"
        unsafe_db.touch(mode=0o644)
        unsafe_db.chmod(0o644)

        with self.assertRaises(PermissionError):
            DeviceRegistry(unsafe_db)

    def test_concurrent_pairing_code_exchange_only_succeeds_once(self):
        pairing = self.registry.create_pairing_code("customer-A")

        def attempt_exchange():
            try:
                return self.registry.exchange_pairing_code(
                    pairing["pairing_code"],
                    str(uuid.uuid4()),
                    "Concurrent Desktop",
                )
            except DeviceRegistryError:
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda _: attempt_exchange(),
                range(2),
            ))

        successful = [result for result in results if result is not None]

        self.assertEqual(len(successful), 1)
        self.assertEqual(
            len(self.registry.list_devices("customer-A")),
            1,
        )

    def test_pairing_code_is_single_use(self):
        pairing = self.registry.create_pairing_code("customer-A")

        self.registry.exchange_pairing_code(
            pairing["pairing_code"], str(uuid.uuid4()), "Desktop"
        )

        with self.assertRaises(DeviceRegistryError):
            self.registry.exchange_pairing_code(
                pairing["pairing_code"], str(uuid.uuid4()), "Second"
            )

    def test_device_token_authentication(self):
        _, device = self.pair()

        authenticated = self.registry.authenticate_device(
            device["device_token"]
        )

        self.assertIsNotNone(authenticated)
        self.assertEqual(authenticated["owner_id"], "customer-A")

    def test_raw_token_is_not_stored(self):
        _, device = self.pair()

        connection = sqlite3.connect(self.db_path)
        try:
            stored = connection.execute(
                "SELECT token_hash FROM devices"
            ).fetchone()[0]
        finally:
            connection.close()

        self.assertNotEqual(stored, device["device_token"])
        self.assertEqual(len(stored), 64)

    def test_revoked_device_cannot_authenticate(self):
        _, device = self.pair()

        self.assertTrue(
            self.registry.revoke_device(
                "customer-A", device["device_record_id"]
            )
        )

        self.assertIsNone(
            self.registry.authenticate_device(device["device_token"])
        )

    def test_customer_cannot_revoke_another_customers_device(self):
        _, device = self.pair("customer-A")

        result = self.registry.revoke_device(
            "customer-B", device["device_record_id"]
        )

        self.assertFalse(result)
        self.assertIsNotNone(
            self.registry.authenticate_device(device["device_token"])
        )

    def test_device_list_is_owner_scoped(self):
        self.pair("customer-A")
        self.pair("customer-B")

        self.assertEqual(len(self.registry.list_devices("customer-A")), 1)
        self.assertEqual(len(self.registry.list_devices("customer-B")), 1)
        self.assertEqual(len(self.registry.list_devices("customer-C")), 0)

    def test_expired_pairing_code_is_rejected(self):
        pairing = self.registry.create_pairing_code("customer-A")

        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                "UPDATE pairing_codes SET expires_at = 0"
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaises(DeviceRegistryError):
            self.registry.exchange_pairing_code(
                pairing["pairing_code"], str(uuid.uuid4()), "Desktop"
            )

    def test_invalid_device_id_is_rejected(self):
        pairing = self.registry.create_pairing_code("customer-A")

        with self.assertRaises(DeviceRegistryError):
            self.registry.exchange_pairing_code(
                pairing["pairing_code"], "not-a-uuid", "Desktop"
            )

    def test_device_name_is_validated(self):
        pairing = self.registry.create_pairing_code("customer-A")

        with self.assertRaises(DeviceRegistryError):
            self.registry.exchange_pairing_code(
                pairing["pairing_code"], str(uuid.uuid4()), ""
            )

    def test_expired_pairing_codes_are_cleaned_automatically(self):
        old_pairing = self.registry.create_pairing_code("customer-A")

        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                "UPDATE pairing_codes SET expires_at = 0"
            )
            connection.commit()
        finally:
            connection.close()

        self.registry.create_pairing_code("customer-A")

        connection = sqlite3.connect(self.db_path)
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM pairing_codes WHERE code_hash = ?",
                (self.registry._hash(old_pairing["pairing_code"]),),
            ).fetchone()[0]
        finally:
            connection.close()

        self.assertEqual(count, 0)

    def test_old_used_pairing_codes_are_cleaned_automatically(self):
        old_pairing = self.registry.create_pairing_code("customer-A")

        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                """
                UPDATE pairing_codes
                SET used_at = 0, expires_at = 9999999999
                """
            )
            connection.commit()
        finally:
            connection.close()

        self.registry.create_pairing_code("customer-A")

        connection = sqlite3.connect(self.db_path)
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM pairing_codes WHERE code_hash = ?",
                (self.registry._hash(old_pairing["pairing_code"]),),
            ).fetchone()[0]
        finally:
            connection.close()

        self.assertEqual(count, 0)

    def test_revoked_device_can_be_repaired(self):
        device_id = str(uuid.uuid4())
        pairing_1 = self.registry.create_pairing_code("customer-A")
        first = self.registry.exchange_pairing_code(
            pairing_1["pairing_code"], device_id, "Desktop"
        )

        self.assertTrue(
            self.registry.revoke_device("customer-A", first["device_record_id"])
        )

        pairing_2 = self.registry.create_pairing_code("customer-A")
        second = self.registry.exchange_pairing_code(
            pairing_2["pairing_code"], device_id, "Desktop Re-paired"
        )

        self.assertEqual(second["device_id"], device_id)
        self.assertNotEqual(second["device_token"], first["device_token"])
        self.assertIsNone(self.registry.authenticate_device(first["device_token"]))
        self.assertIsNotNone(self.registry.authenticate_device(second["device_token"]))

if __name__ == "__main__":
    unittest.main()

