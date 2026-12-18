from pathlib import Path
import tempfile
import unittest

from deploy.cloud import render


class CloudTests(unittest.TestCase):
    def test_firewall_and_domain_inputs_are_not_shell_or_nginx_fragments(self):
        for network in ("0.0.0.0/0", "::/0", "any", "10.0.0.1/8", "10.1.1.0/24; id"):
            with self.assertRaises(ValueError):
                render.admin_network(network)
        self.assertEqual(render.admin_network("192.0.2.1/32"), "192.0.2.1/32")
        for name in ("nex-ai.example.com", "a.b;", "test.org\nroot /etc;", "*.org", "../test.org"):
            with self.assertRaises(ValueError):
                render.site(name)

    def test_only_acme_is_served_before_tls(self):
        temp = render.site("app.test.invalid", bootstrap=True)
        self.assertIn("return 404;", temp)
        self.assertNotIn("proxy_pass", temp)
        site = render.site("app.test.invalid")
        self.assertIn("root /opt/nex-ai/current/frontend;", site)
        self.assertIn("wss://app.test.invalid;", site)
        self.assertIn('proxy_set_header X-API-Key "";', site)
        self.assertNotIn("nex-ai.example.com", site)
        self.assertIn("/.well-known/acme-challenge/", site)

    def test_cloud_service_keeps_state_separate_and_requires_a_real_sandbox(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work)
            render.units(directory)
            for unit in directory.glob("*.service"):
                text = unit.read_text()
                self.assertNotIn("/home/shiva", text)
                self.assertTrue("User=nex-ai" in text or "DynamicUser=yes" in text)
                self.assertNotIn("LoadCredential=", text)
            service = (directory / "nex-ai.service").read_text()
            for expected in ("--workers 1", "NoNewPrivileges=true", "MemoryMax=3G",
                             "RestrictNamespaces=user pid net", "renderer.py", "preflight.py",
                             "ReadWritePaths=/var/lib/nex-ai", "--no-access-log"):
                self.assertIn(expected, service)
