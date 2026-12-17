"""Integration probe safety tests; all network boundaries are mocked."""

import io
from contextlib import redirect_stdout
from unittest import TestCase
from unittest.mock import patch

import verify_integrations


class FakeSMTP:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.started_tls = False
        self.login_args = None
        self.sent = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def ehlo(self):
        return 250, b"synthetic SMTP ready"

    def starttls(self, *, context):
        self.started_tls = context is not None
        return 220, b"synthetic TLS ready"

    def login(self, username, password):
        self.login_args = username, password

    def send_message(self, *_args, **_kwargs):
        self.sent = True
        raise AssertionError("verification must never send email")


class IntegrationProbeTests(TestCase):
    def capture_main(self, args):
        output = io.StringIO()
        with redirect_stdout(output):
            result = verify_integrations.main(args)
        return result, output.getvalue()

    def test_provider_probe_requires_explicit_network_consent(self):
        with patch.object(verify_integrations.providers, "discover_models") as probe:
            result, output = self.capture_main(["--provider", "openai"])
        self.assertEqual(result, 2)
        self.assertIn("not run", output)
        probe.assert_not_called()

    def test_provider_probe_suppresses_model_response_and_credentials(self):
        synthetic_secret = "synthetic-provider-secret-never-display"
        with patch.object(
            verify_integrations.providers,
            "discover_models",
            return_value=["synthetic-model-one", "synthetic-model-two"],
        ) as probe:
            result, output = self.capture_main([
                "--provider", "openai", "--timeout", "3", "--confirm-network",
            ])
        self.assertEqual(result, 0)
        self.assertIn("2 model identifiers", output)
        self.assertNotIn("synthetic-model-one", output)
        self.assertNotIn(synthetic_secret, output)
        probe.assert_called_once_with("openai", timeout=3)

    def test_smtp_probe_uses_tls_auth_and_never_sends(self):
        client = FakeSMTP()
        env = {
            "NEX_ENV": "staging",
            "NEX_SMTP_HOST": "smtp.test.invalid",
            "NEX_SMTP_PORT": "587",
            "NEX_SMTP_SECURITY": "starttls",
            "NEX_SMTP_USER": "synthetic-user",
            "NEX_SMTP_PASSWORD": "synthetic-password-never-display",
        }
        with patch.object(verify_integrations.smtplib, "SMTP", return_value=client) as factory:
            verify_integrations.verify_smtp(env)
        factory.assert_called_once_with("smtp.test.invalid", 587, timeout=10)
        self.assertTrue(client.started_tls)
        self.assertEqual(
            client.login_args,
            ("synthetic-user", "synthetic-password-never-display"),
        )
        self.assertFalse(client.sent)

    def test_smtp_probe_rejects_plaintext_and_unsafe_local_targets(self):
        with patch.object(verify_integrations.smtplib, "SMTP") as factory:
            with self.assertRaisesRegex(ValueError, "configuration is invalid"):
                verify_integrations.verify_smtp({
                    "NEX_ENV": "staging",
                    "NEX_SMTP_HOST": "smtp.test.invalid",
                    "NEX_SMTP_SECURITY": "plain",
                })
            with self.assertRaisesRegex(ValueError, "development loopback"):
                verify_integrations.verify_smtp({
                    "NEX_ENV": "staging",
                    "NEX_SMTP_HOST": "127.0.0.1",
                    "NEX_SMTP_SECURITY": "local",
                })
        factory.assert_not_called()

    def test_smtp_cli_requires_opt_in_and_suppresses_transport_errors(self):
        with patch.object(verify_integrations, "verify_smtp") as probe:
            result, output = self.capture_main(["--smtp"])
        self.assertEqual(result, 2)
        probe.assert_not_called()

        with patch.object(
            verify_integrations, "verify_smtp",
            side_effect=RuntimeError("synthetic-password-never-display"),
        ) as probe:
            result, output = self.capture_main(["--smtp", "--timeout", "3", "--confirm-network"])
        self.assertEqual(result, 1)
        self.assertIn("probe failed", output)
        self.assertNotIn("synthetic-password-never-display", output)
        probe.assert_called_once_with(timeout=3)


if __name__ == "__main__":
    import unittest

    unittest.main(verbosity=2)
