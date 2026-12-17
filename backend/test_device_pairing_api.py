import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

_BOOTSTRAP_DIR = tempfile.TemporaryDirectory()
_BOOTSTRAP_DB = str(Path(_BOOTSTRAP_DIR.name) / "bootstrap.db")
_original_connect = sqlite3.connect

def _isolated_connect(*args, **kwargs):
    return _original_connect(_BOOTSTRAP_DB, **kwargs)

os.environ["NEX_ENV"] = "development"
os.environ["NEX_JWT_SECRET"] = (
    "test-secret-key-for-nex-ai-api-tests-only-123456"
)

with patch("sqlite3.connect", side_effect=_isolated_connect):
    import main

from fastapi.testclient import TestClient
from computer_agent.device_registry import DeviceRegistry


TEST_RATE_SECRET = "test-secret-for-rate-limiter-32-bytes"


class DevicePairingAPITests(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)

        self.old_database = main.DATABASE
        self.old_registry = main._device_registry

        main.DATABASE = str(root / "workforce-test.db")
        main.init_db()

        connection = main.get_db()

        for customer_id, email in (
            ("customer-A", "a@test.local"),
            ("customer-B", "b@test.local"),
        ):
            connection.execute(
                """
                INSERT INTO customers
                    (id, email, password_hash, role, is_active)
                VALUES (?, ?, ?, ?, ?)
                """,
                (customer_id, email, "not-used", "customer", 1),
            )

        connection.commit()
        connection.close()

        self.registry = DeviceRegistry(
            db_path=str(root / "devices.db"),
            rate_limit_secret=TEST_RATE_SECRET,
        )
        main._device_registry = self.registry

        self.client = TestClient(main.app)

        self.token_a = main.create_access_token("customer-A")
        self.token_b = main.create_access_token("customer-B")

        self.headers_a = {"Authorization": f"Bearer {self.token_a}"}
        self.headers_b = {"Authorization": f"Bearer {self.token_b}"}

    def tearDown(self):
        self.client.close()
        main.DATABASE = self.old_database
        main._device_registry = self.old_registry
        self.temp_dir.cleanup()

    def create_code(self, headers=None):
        response = self.client.post(
            "/computer/agent/pairing-codes",
            headers=headers or self.headers_a,
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["pairing_code"]

    def pair_device(self, code, device_id=None, headers=None):
        import uuid

        return self.client.post(
            "/computer/agent/pair",
            json={
                "pairing_code": code,
                "device_id": device_id or str(uuid.uuid4()),
                "device_name": "Test Linux Desktop",
            },
            headers=headers,
        )

    def test_pairing_code_requires_customer_authentication(self):
        response = self.client.post("/computer/agent/pairing-codes")
        self.assertEqual(response.status_code, 401)

    def test_pairing_and_device_listing(self):
        code = self.create_code()
        response = self.pair_device(code)

        self.assertEqual(response.status_code, 201, response.text)

        data = response.json()
        self.assertEqual(data["status"], "active")
        self.assertTrue(data["device_token"])

        listing = self.client.get(
            "/computer/agent/devices",
            headers=self.headers_a,
        )

        self.assertEqual(listing.status_code, 200, listing.text)
        devices = listing.json()["devices"]

        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["device_id"], data["device_id"])

        # Listing must never expose credentials or token hashes.
        serialized = str(listing.json()).lower()
        self.assertNotIn("device_token", serialized)
        self.assertNotIn("token_hash", serialized)
        self.assertNotIn(data["device_token"], serialized)

    def test_invalid_pairing_code_is_rejected(self):
        response = self.pair_device("x" * 40)
        self.assertEqual(response.status_code, 401)

    def test_pairing_code_cannot_be_replayed(self):
        code = self.create_code()

        first = self.pair_device(code)
        second = self.pair_device(code)

        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(second.status_code, 401)

    def test_customer_devices_are_isolated(self):
        code_a = self.create_code(self.headers_a)
        code_b = self.create_code(self.headers_b)

        paired_a = self.pair_device(code_a)
        paired_b = self.pair_device(code_b)

        self.assertEqual(paired_a.status_code, 201, paired_a.text)
        self.assertEqual(paired_b.status_code, 201, paired_b.text)

        devices_a = self.client.get(
            "/computer/agent/devices",
            headers=self.headers_a,
        ).json()["devices"]

        devices_b = self.client.get(
            "/computer/agent/devices",
            headers=self.headers_b,
        ).json()["devices"]

        self.assertEqual(len(devices_a), 1)
        self.assertEqual(len(devices_b), 1)
        self.assertNotEqual(
            devices_a[0]["device_record_id"]
            if "device_record_id" in devices_a[0]
            else devices_a[0]["id"],
            devices_b[0]["id"],
        )

    def test_customer_cannot_revoke_another_customers_device(self):
        code = self.create_code(self.headers_a)
        paired = self.pair_device(code)
        self.assertEqual(paired.status_code, 201, paired.text)

        record_id = paired.json()["device_record_id"]

        response = self.client.delete(
            f"/computer/agent/devices/{record_id}",
            headers=self.headers_b,
        )

        self.assertEqual(response.status_code, 404)
        self.assertIsNotNone(
            self.registry.authenticate_device(paired.json()["device_token"])
        )

    def test_owner_can_revoke_device(self):
        code = self.create_code()
        paired = self.pair_device(code)
        self.assertEqual(paired.status_code, 201, paired.text)

        data = paired.json()

        response = self.client.delete(
            f"/computer/agent/devices/{data['device_record_id']}",
            headers=self.headers_a,
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNone(
            self.registry.authenticate_device(data["device_token"])
        )

    def test_owner_revocation_disconnects_active_connections(self):
        paired = self.pair_device(self.create_code())
        self.assertEqual(paired.status_code, 201, paired.text)

        record_id = paired.json()["device_record_id"]

        with patch.object(
            main._agent_connections,
            "revoke",
            new_callable=AsyncMock,
        ) as revoke_mock:
            response = self.client.delete(
                f"/computer/agent/devices/{record_id}",
                headers=self.headers_a,
            )

        self.assertEqual(response.status_code, 200, response.text)
        revoke_mock.assert_awaited_once_with(record_id)

    def test_unauthorized_revocation_does_not_disconnect_device(self):
        paired = self.pair_device(self.create_code())
        self.assertEqual(paired.status_code, 201, paired.text)

        record_id = paired.json()["device_record_id"]

        with patch.object(
            main._agent_connections,
            "revoke",
            new_callable=AsyncMock,
        ) as revoke_mock:
            response = self.client.delete(
                f"/computer/agent/devices/{record_id}",
                headers=self.headers_b,
            )

        self.assertEqual(response.status_code, 404)
        revoke_mock.assert_not_awaited()

    def test_duplicate_device_registration_returns_conflict(self):
        import uuid

        device_id = str(uuid.uuid4())

        first = self.pair_device(self.create_code(), device_id)
        self.assertEqual(first.status_code, 201, first.text)

        second = self.pair_device(self.create_code(), device_id)
        self.assertEqual(second.status_code, 409, second.text)

    def test_pairing_creation_rate_limit(self):
        with patch.object(
            self.registry, "check_rate_limit", return_value=False
        ):
            response = self.client.post(
                "/computer/agent/pairing-codes",
                headers=self.headers_a,
            )

        self.assertEqual(response.status_code, 429)

    def test_pairing_exchange_rate_limit(self):
        with patch.object(
            self.registry, "check_rate_limit", return_value=False
        ):
            response = self.pair_device("x" * 40)

        self.assertEqual(response.status_code, 429)

    def test_pair_endpoint_does_not_require_global_api_key(self):
        # Production middleware must exempt only the pairing exchange route.
        with patch.dict(
            os.environ,
            {
                "NEX_ENV": "production",
                "NEX_API_KEY": "test-global-api-key",
            },
        ):
            response = self.pair_device("x" * 40)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.json()["detail"],
            "Invalid or expired pairing code",
        )

    def test_device_listing_requires_customer_authentication(self):
        response = self.client.get("/computer/agent/devices")
        self.assertEqual(response.status_code, 401)

    def test_revoked_device_can_be_repaired_via_api(self):
        import uuid

        device_id = str(uuid.uuid4())
        first = self.pair_device(self.create_code(), device_id)
        self.assertEqual(first.status_code, 201, first.text)
        first_data = first.json()

        revoked = self.client.delete(
            f"/computer/agent/devices/{first_data['device_record_id']}",
            headers=self.headers_a,
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)

        second = self.pair_device(self.create_code(), device_id)
        self.assertEqual(second.status_code, 201, second.text)
        second_data = second.json()
        self.assertEqual(second_data["device_id"], device_id)
        self.assertNotEqual(second_data["device_token"], first_data["device_token"])
        self.assertIsNone(self.registry.authenticate_device(first_data["device_token"]))
        self.assertIsNotNone(self.registry.authenticate_device(second_data["device_token"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
