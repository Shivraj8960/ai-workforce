from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from deploy import offsite, operations
from database import Database


class OperationsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "configuration.json"
        self.config.touch(mode=0o600)

    def test_systemd_credential_acl_is_not_an_ordinary_group_grant(self):
        self.config.write_text('{"enabled":false}')
        self.config.chmod(0o440)
        with self.assertRaises(PermissionError):
            operations.private_json(self.config)
        self.config.chmod(0o400)
        subprocess.run(["setfacl", "-m", f"u:{os.geteuid()}:r", self.config], check=True)
        self.assertEqual(operations.private_json(self.config), {"enabled": False})
        for extra in ("g::r", f"g:{os.getegid()}:r", f"u:{os.geteuid()+1}:r"):
            subprocess.run(["setfacl", "-m", extra, self.config], check=True)
            with self.assertRaises(PermissionError):
                operations.private_json(self.config)
            subprocess.run(["setfacl", "--set", f"u::r,u:{os.geteuid()}:r,g::-,o::-", self.config],
                           check=True)

    @patch("deploy.operations.http.client.HTTPSConnection")
    def test_strict_opt_in_and_bounded_alert_payload(self, transport):
        settings = {"enabled": False, "url": "https://alerts.invalid/receive",
                    "token": secrets.token_hex(24)}
        unit = "nex-ai.service"
        self.config.write_text(json.dumps(settings))
        self.assertFalse(operations.notify(self.config, unit))
        for url in ("http://alerts.invalid", "https://bad@alerts.invalid", "https://host/?secret"):
            self.config.write_text(json.dumps(dict(settings, enabled=True, url=url)))
            with self.assertRaises(ValueError):
                operations.notify(self.config, unit)
        self.config.write_text(json.dumps(dict(settings, enabled=True)))
        self.config.chmod(0o644)
        with self.assertRaises(PermissionError):
            operations.notify(self.config, unit)
        self.config.chmod(0o600)
        with self.assertRaises(ValueError):
            operations.notify(self.config, "unknown.service")
        transport.assert_not_called()
        connection = transport.return_value
        connection.getresponse.return_value.status = 204
        self.assertTrue(operations.notify(self.config, unit))
        self.assertEqual(json.loads(connection.request.call_args.args[2]),
                         {"event": "service_failure", "unit": unit})
        connection.getresponse.return_value.status = 302
        with self.assertRaises(RuntimeError):
            operations.notify(self.config, unit)
        self.assertEqual(connection.request.call_count, 2)

    def test_loopback_alert_requires_a_trusted_certificate_and_bearer(self):
        cert, key = self.root / "cert.pem", self.root / "key.pem"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-keyout", key, "-out", cert, "-subj", "/CN=localhost",
            "-addext", "subjectAltName=IP:127.0.0.1",
        ], check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        received = []
        token = secrets.token_hex(32)

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path != "/notify" or self.headers["Authorization"] != "Bearer " + token:
                    self.send_error(403)
                    return
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *_args):
                pass

        with HTTPServer(("127.0.0.1", 0), Receiver) as server:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            self.config.write_text(json.dumps({
                "enabled": True, "url": f"https://127.0.0.1:{server.server_port}/notify",
                "token": token,
            }))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with self.assertRaises(ssl.SSLCertVerificationError):
                    operations.notify(self.config, "nex-ai-backup.service")
                with patch.dict(os.environ, SSL_CERT_FILE=str(cert)):
                    self.assertTrue(operations.notify(self.config, "nex-ai-backup.service"))
            finally:
                server.shutdown()
                thread.join(timeout=5)
        self.assertEqual(received, [{"event": "service_failure", "unit": "nex-ai-backup.service"}])

    def test_backup_configuration_fails_closed(self):
        settings = {"enabled": True, "repository": "s3:https://s3.example.org/bucket/nex",
                    "password": secrets.token_hex(32), "access_key": "synthetic",
                    "secret_key": "synthetic", "keep_last": 3}
        self.config.write_text(json.dumps(settings))
        self.assertEqual(offsite.configuration(self.config)[1], 3)
        for invalid in ({"enabled": False}, {"repository": "/tmp"}, {"keep_last": 1},
                        {"repository": "s3:http://s3.example.org/bucket/nex"}, {"password": ""}):
            self.config.write_text(json.dumps({**settings, **invalid}))
            with self.assertRaises(ValueError):
                offsite.configuration(self.config)

    def test_real_encrypted_repository_roundtrip_and_retention(self):
        restic = shutil.which("restic")
        self.assertIsNotNone(restic, "Install restic to run this integration test")
        env = {"RESTIC_REPOSITORY": str(self.root / "repo"), "RESTIC_PASSWORD": secrets.token_hex(32)}
        db = Database(self.root / "synthetic.db")
        db.initialize()
        with db.transaction() as conn:
            conn.execute("INSERT INTO customers(id,email,password_hash) VALUES('1','s@test.invalid','x')")
        with patch.object(offsite, "RESTIC", restic):
            offsite.restic(env, "init")
            with self.assertRaises(subprocess.CalledProcessError):
                offsite.restic(dict(env, RESTIC_PASSWORD="wrong"), "snapshots")
            with patch.object(offsite, "recover", side_effect=ValueError("unverified")):
                with self.assertRaisesRegex(ValueError, "unverified"):
                    offsite.publish(env, db.path, self.root, 2)
            offsite.publish(env, db.path, self.root, 2)
            snapshot = offsite.publish(env, db.path, self.root, 2)
            self.assertEqual(len(json.loads(offsite.restic(env, "snapshots", "--json"))), 2)
            restored = self.root / "recovery.db"
            offsite.recover(env, snapshot, restored)
            with Database(restored).read() as conn:
                self.assertEqual(conn.execute("SELECT id FROM customers").fetchone()[0], "1")
            with self.assertRaises(FileExistsError):
                offsite.recover(env, snapshot, restored)
            with self.assertRaisesRegex(ValueError, "match"):
                offsite.recover(env, snapshot, self.root / "other.db", "0" * 64)
            self.assertFalse((self.root / "other.db").exists())
