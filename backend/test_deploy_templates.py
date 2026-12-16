"""Regression checks for the tracked reverse-proxy and service boundaries."""

from pathlib import Path
from unittest import TestCase


ROOT = Path(__file__).resolve().parents[1]


class DeploymentTemplateTests(TestCase):
    def test_nginx_terminates_tls_and_proxies_only_to_loopback(self):
        config = (ROOT / "deploy/nginx/nex-ai.conf").read_text()

        self.assertIn("return 301 https://nex-ai.example.com$request_uri;", config)
        self.assertIn("listen 443 ssl;", config)
        self.assertIn("http2 on;", config)
        self.assertNotIn("listen 443 ssl http2;", config)
        self.assertIn("ssl_protocols TLSv1.2 TLSv1.3;", config)
        self.assertIn("server 127.0.0.1:8000;", config)
        self.assertIn("root /var/www/nex-ai;", config)

    def test_public_api_proxy_strips_service_and_device_headers(self):
        config = (ROOT / "deploy/nginx/nex-ai.conf").read_text()

        self.assertIn('proxy_set_header X-API-Key "";', config)
        self.assertIn('proxy_set_header X-Device-Credential "";', config)
        self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", config)
        self.assertIn("proxy_set_header Authorization $http_authorization;", config)

    def test_websocket_and_sse_have_dedicated_bounded_proxy_settings(self):
        config = (ROOT / "deploy/nginx/nex-ai.conf").read_text()

        self.assertIn("location = /computer/agent/ws", config)
        self.assertIn("proxy_set_header Upgrade $http_upgrade;", config)
        self.assertIn('proxy_set_header Connection "upgrade";', config)
        self.assertIn("location ~ ^/workflows/[^/]+/events/stream$", config)
        self.assertIn("proxy_buffering off;", config)
        self.assertIn("proxy_read_timeout 3700s;", config)
        self.assertIn("client_max_body_size 16m;", config)
        self.assertIn("client_header_timeout 10s;", config)
        self.assertIn("client_body_timeout 30s;", config)

    def test_phase4_device_header_is_scoped_to_non_browser_capture_uploads(self):
        config = (ROOT / "deploy/nginx/nex-ai.conf").read_text()
        websocket = config.split("location ~ ^/computer/agent/ws/", 1)[1].split("\n    }", 1)[0]
        upload = config.split("location ~ ^/computer/agent/devices/", 1)[1].split("\n    }", 1)[0]
        for location in (websocket, upload):
            self.assertIn('if ($http_origin != "") { return 403; }', location)
            self.assertIn('proxy_set_header Authorization "";', location)
            self.assertIn('proxy_set_header X-API-Key "";', location)
            self.assertIn("proxy_set_header X-Forwarded-For $remote_addr;", location)
        self.assertIn('proxy_set_header X-Device-Credential "";', websocket)
        self.assertIn('proxy_set_header Connection "upgrade";', websocket)
        self.assertIn("/commands/[a-f0-9-]+/observation$", upload)
        self.assertIn("if ($request_method != POST) { return 405; }", upload)
        self.assertIn("client_max_body_size 5m;", upload)
        self.assertIn("proxy_request_buffering off;", upload)
        self.assertIn("proxy_set_header X-Device-Credential $http_x_device_credential;", upload)
        self.assertEqual(config.count("$http_x_device_credential"), 1)

    def test_systemd_service_has_loopback_frame_and_state_bounds(self):
        service = (ROOT / "deploy/systemd/nex-ai.service").read_text()

        self.assertIn("EnvironmentFile=/etc/nex-ai/nex-ai.env", service)
        self.assertIn("NEX_DATABASE_PATH=/var/lib/nex-ai/workforce.db", service)
        self.assertIn("--host 127.0.0.1 --port 8000 --workers 1", service)
        self.assertIn("--forwarded-allow-ips=127.0.0.1", service)
        self.assertIn("--ws websockets-sansio --ws-max-size 65536", service)
        self.assertIn("--timeout-graceful-shutdown 30", service)
        self.assertIn("TimeoutStopSec=35", service)
        self.assertIn("ProtectHome=read-only", service)
        self.assertIn("StateDirectory=nex-ai", service)
        self.assertIn("ReadWritePaths=/var/lib/nex-ai", service)
        self.assertNotIn("ReadWritePaths=/home/", service)


if __name__ == "__main__":
    import unittest

    unittest.main(verbosity=2)
