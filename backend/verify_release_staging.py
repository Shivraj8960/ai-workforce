"""Run the disposable loopback-only Nginx/Uvicorn release smoke.

All account data, credentials, TLS material, and database files are synthetic.
The script starts only local child processes and never enables payment or model
provider integrations. It is a release check, not a production deploy tool.
"""

import asyncio
import base64
from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
from unittest.mock import patch
import uuid


ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
ARTIFACT_ROOT = Path(os.environ.get(
    "NEX_RELEASE_ARTIFACT_DIR",
    str(ROOT.parent / "nex-ai-release-artifacts" / "2026-12-15"),
)).resolve()
NGINX = shutil.which("nginx")
OPENSSL = shutil.which("openssl")
NODE = shutil.which("node")


def _free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _three_ports():
    result = []
    while len(result) < 3:
        candidate = _free_port()
        if candidate not in result:
            result.append(candidate)
    return result


def _write_nginx_config(run_dir, ports, cert, key, static_root):
    api_port, http_port, https_port = ports
    source = (ROOT / "deploy/nginx/nex-ai.conf").read_text()
    replacements = (
        ("nex-ai.example.com", "127.0.0.1"),
        ("listen 80;", f"listen 127.0.0.1:{http_port};"),
        ("listen 443 ssl;", f"listen 127.0.0.1:{https_port} ssl;"),
        ("server 127.0.0.1:8000;", f"server 127.0.0.1:{api_port};"),
        ("root /var/www/nex-ai;", f"root {static_root};"),
        (
            "/var/log/nginx/nex-ai.access.log",
            str(run_dir / "nex-ai.access.log"),
        ),
        (
            "/var/log/nginx/nex-ai.error.log",
            str(run_dir / "nex-ai.error.log"),
        ),
        (
            "/etc/letsencrypt/live/127.0.0.1/fullchain.pem",
            str(cert),
        ),
        (
            "/etc/letsencrypt/live/127.0.0.1/privkey.pem",
            str(key),
        ),
        (
            "https://127.0.0.1$request_uri",
            f"https://127.0.0.1:{https_port}$request_uri",
        ),
        (
            "wss://127.0.0.1;",
            f"wss://127.0.0.1:{https_port};",
        ),
    )
    for old, new in replacements:
        source = source.replace(old, new)

    site_file = run_dir / "site.conf"
    site_file.write_text(source)
    config = run_dir / "nginx.conf"
    config.write_text(
        f"worker_processes 1;\n"
        f"pid {run_dir / 'nginx.pid'};\n"
        f"error_log {run_dir / 'nginx-error.log'};\n"
        "events { worker_connections 128; }\n"
        "http {\n"
        "  include /etc/nginx/mime.types;\n"
        "  default_type application/octet-stream;\n"
        "  access_log off;\n"
        f"  include {site_file};\n"
        "}\n"
    )
    return config


def _check_storage(run_dir, db_path, check):
    """Rehearse each supported staging upgrade on a separate synthetic snapshot."""
    from database import Database, atomic, schema
    from database.maintenance import backup, migrate, restore, verify

    baseline = 9  # Last revision before the synthetic payment ledger.
    current = schema.VERSION
    # A version stamp alone is not proof of migration. Require a concrete
    # postcondition for each new revision before the release check can pass.
    introduced = {
        10: "name='billing_synthetic_provider_intents'",
        11: "name='agent_devices'",
        12: "name='billing_provider_operation_events'",
        13: "name='workflow_deliverables' AND instr(sql,'html')>0",
        14: "name='agents' AND instr(sql,'GLOB')>0",
        15: "name='customer_files' AND instr(sql,'10485760')>0",
        16: "name='app_connections'",
        17: "name='automation_runs'",
        18: "name='computer_proposals'",
        19: "name='computer_rules'",
        20: "name='customers' AND instr(sql,'deleted_at')>0",
        21: "name='ai_spending'",
        22: "name='email_updates'",
        23: "name='two_step_sign_in'",
        24: "name='team_shares'",
        25: "name='legal_acceptances'",
        26: "name='support_requests'",
        27: "name='task_ratings'",
    }
    check(
        current == len(schema.REVISIONS)
        and set(introduced) == set(range(baseline + 1, current + 1)),
        f"migration assertions cover every revision through {current}",
    )

    def check_revision(path, version, step):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            schema.verify_integrity(conn)
            present = {
                revision: conn.execute(
                    f"SELECT 1 FROM sqlite_schema WHERE type='table' AND {condition}"
                ).fetchone() is not None
                for revision, condition in introduced.items()
            }
            check(
                conn.execute("PRAGMA application_id").fetchone()[0] == schema.APP_ID
                and conn.execute("PRAGMA user_version").fetchone()[0] == version
                and all(found == (revision <= version) for revision, found in present.items()),
                step,
            )

    check_revision(db_path, current, f"fresh revision-{current} initialization and integrity")
    with Database(db_path).read() as conn:
        check(
            conn.execute("SELECT count(*) FROM billing_synthetic_provider_intents").fetchone()[0] == 0,
            "payment intent ledger remains empty after disabled checkout",
        )
        check(
            conn.execute("SELECT count(*) FROM billing_provider_operation_events").fetchone()[0] == 0,
            "provider operation event ledger remains empty after disabled checkout",
        )

    for previous in range(baseline, current):
        source = run_dir / f"synthetic-revision-{previous}.db"
        snapshot = source.with_suffix(".snapshot")
        upgrade = f"revision-{previous} to revision-{current}"
        migrated = run_dir / f"synthetic-{previous}-to-{current}.db"
        owner = f"synthetic-migration-owner-{previous}"
        with closing(sqlite3.connect(source)) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            with atomic(conn), patch.object(schema, "REVISIONS", schema.REVISIONS[:previous]):
                schema.install(conn)
                conn.execute("""
                    INSERT INTO customers(id,email,password_hash)
                    VALUES(?, 'migrate@test.invalid', 'synthetic-hash')
                """, (owner,))
        backup(source, snapshot)
        verify(snapshot)
        check_revision(snapshot, previous, f"verified revision-{previous} source backup")
        migrate(snapshot, migrated, approved=True)
        check_revision(migrated, current, f"synthetic {upgrade} migration")
        with Database(migrated).transaction() as conn:
            check(
                conn.execute("SELECT count(*) FROM billing_synthetic_provider_intents").fetchone()[0] == 0,
                f"{upgrade}: empty payment intent ledger",
            )
            check(
                conn.execute("SELECT count(*) FROM billing_provider_operation_events").fetchone()[0] == 0,
                f"{upgrade}: empty provider operation event ledger",
            )
            conn.execute("""
                INSERT INTO agent_devices(id,owner_id,name,credential_hash,status)
                VALUES('probe', ?, 'Synthetic recovery probe', 'unused', 'paired')
            """, (owner,))

        candidate = migrated.with_suffix(".snapshot")
        backup(migrated, candidate)
        verify(candidate)
        check_revision(candidate, current, f"{upgrade}: verified revision-{current} backup")
        restored = run_dir / f"synthetic-restored-from-{previous}.db"
        restore(candidate, restored)
        check_revision(restored, current, f"{upgrade}: revision-{current} restore integrity")
        with Database(restored).read() as conn:
            check(
                conn.execute("""
                    SELECT 1 FROM customers c JOIN agent_devices d ON d.owner_id=c.id
                    WHERE c.id=? AND c.email='migrate@test.invalid'
                      AND d.id='probe' AND d.status='revoked'
                """, (owner,)).fetchone() is not None,
                f"{upgrade}: recovery preserves the owner and revokes the device",
            )


def main():
    if not all((NGINX, OPENSSL, NODE)):
        raise RuntimeError("nginx, openssl, and node are required for staging")
    ARTIFACT_ROOT.mkdir(parents=True, exist_ok=True)
    run_dir = ARTIFACT_ROOT / f"isolated-staging-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    run_dir.mkdir(mode=0o700)
    home = run_dir / "home"
    home.mkdir(mode=0o700)
    static_root = run_dir / "www"
    shutil.copytree(ROOT / "frontend", static_root)

    ports = _three_ports()
    api_port, http_port, https_port = ports
    origin = f"https://127.0.0.1:{https_port}"
    host = f"127.0.0.1:{https_port}"
    db_path = run_dir / "synthetic-staging.db"
    cert, key = run_dir / "staging.crt", run_dir / "staging.key"
    subprocess.run([
        OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(key), "-out", str(cert), "-days", "1",
        "-subj", "/CN=127.0.0.1",
        "-addext", "subjectAltName=IP:127.0.0.1",
    ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    key.chmod(0o600)

    site_config = _write_nginx_config(run_dir, ports, cert, key, static_root)
    nginx_test = subprocess.run(
        [NGINX, "-t", "-p", str(run_dir) + "/", "-c", str(site_config)],
        capture_output=True, text=True, timeout=10,
    )
    (run_dir / "nginx-config-test.txt").write_text(
        nginx_test.stdout + nginx_test.stderr,
    )
    if nginx_test.returncode != 0 or "[warn]" in nginx_test.stderr:
        raise RuntimeError("temporary Nginx config failed or emitted a warning")

    env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "PYTHON_DOTENV_DISABLED": "1",
        "NEX_ENV": "staging",
        "NEX_JWT_SECRET": secrets.token_urlsafe(48),
        "NEX_API_KEY": secrets.token_urlsafe(48),
        "NEX_RATE_LIMIT_SECRET": secrets.token_urlsafe(48),
        "NEX_AI_CREDENTIAL_ENCRYPTION_KEY": base64.b64encode(
            os.urandom(32),
        ).decode("ascii"),
        "NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION": "1",
        "NEX_PUBLIC_ORIGIN": origin,
        "NEX_CORS_ORIGINS": origin,
        "NEX_TRUSTED_HOSTS": "127.0.0.1",
        "NEX_SMTP_HOST": "smtp.test.invalid",
        "NEX_SMTP_PORT": "587",
        "NEX_SMTP_SECURITY": "starttls",
        "NEX_SMTP_FROM": "nex@test.invalid",
        "NEX_DATABASE_PATH": str(db_path),
        "NEX_BILLING_PROVIDER": "disabled",
        "NEX_BILLING_LIVE_ENABLED": "false",
        "NEX_ALLOW_PUBLIC_REGISTRATION": "true",
        "NEX_REQUIRE_EMAIL_VERIFICATION": "false",
        "NEX_WORKFLOW_CONCURRENCY": "1",
        "NEX_MAX_CONCURRENT_WORKFLOWS": "1",
    }
    backend_command = [
        sys.executable, "-m", "uvicorn", "main:app",
        "--host", "127.0.0.1", "--port", str(api_port),
        "--workers", "1", "--proxy-headers",
        "--forwarded-allow-ips=127.0.0.1",
        "--ws", "websockets-sansio", "--ws-max-size", "65536",
        "--ws-max-queue", "8", "--ws-ping-interval", "20",
        "--ws-ping-timeout", "45", "--ws-per-message-deflate", "false",
        "--timeout-keep-alive", "5", "--timeout-graceful-shutdown", "30",
        "--no-server-header", "--no-access-log", "--log-level", "info",
    ]
    backend_log_path = run_dir / "uvicorn.log"
    nginx_log_path = run_dir / "nginx.log"
    backend_log = backend_log_path.open("wb")
    nginx_log = nginx_log_path.open("wb")
    backend_proc = nginx_proc = None
    checks = []

    def check(condition, name):
        if not condition:
            raise AssertionError(f"staging check failed: {name}")
        checks.append(name)

    def request(method, path, body=None, headers=None):
        connection = http.client.HTTPSConnection(
            "127.0.0.1",
            https_port,
            context=ssl.create_default_context(cafile=str(cert)),
            timeout=8,
        )
        request_headers = {"Host": host, "Origin": origin}
        if body is not None:
            request_headers["Content-Type"] = "application/json"
            body = json.dumps(body).encode("utf-8")
        if headers:
            request_headers.update(headers)
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        result = response.status, response.headers, response.read()
        connection.close()
        return result

    def check_http2():
        script = r"""
const fs = require("node:fs");
const http2 = require("node:http2");
const client = http2.connect(process.env.NEX_H2_ORIGIN, {
  ca: fs.readFileSync(process.env.NEX_H2_CERT),
});
const request = client.request({ ":method": "GET", ":path": "/health" });
const chunks = [];
let status = 0;
request.on("response", (headers) => { status = headers[":status"]; });
request.on("data", (chunk) => chunks.push(chunk));
request.on("end", () => {
  const body = Buffer.concat(chunks).toString("utf8");
  client.close();
  if (status !== 200 || body !== "{\"status\":\"healthy\"}") process.exitCode = 1;
});
request.on("error", () => { client.destroy(); process.exitCode = 1; });
client.setTimeout(6000, () => { client.destroy(); process.exitCode = 1; });
request.end();
"""
        result = subprocess.run(
            [NODE, "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
            env={
                **env,
                "NEX_H2_ORIGIN": origin,
                "NEX_H2_CERT": str(cert),
            },
        )
        if result.returncode != 0:
            raise AssertionError("HTTP/2 TLS health request failed")

    try:
        backend_proc = subprocess.Popen(
            backend_command,
            cwd=BACKEND,
            env=env,
            stdout=backend_log,
            stderr=subprocess.STDOUT,
        )
        ready = False
        last_readiness = "no response"
        for _ in range(600):
            if backend_proc.poll() is not None:
                raise RuntimeError("synthetic Uvicorn exited before readiness")
            try:
                connection = http.client.HTTPConnection(
                    "127.0.0.1", api_port, timeout=0.5,
                )
                connection.request(
                    "GET", "/health", headers={"Host": "127.0.0.1"},
                )
                response = connection.getresponse()
                response_body = response.read(1024)
                last_readiness = (
                    f"HTTP {response.status}: "
                    f"{response_body.decode('utf-8', errors='replace')[:200]}"
                )
                connection.close()
                if response.status == 200:
                    ready = True
                    break
            except OSError:
                time.sleep(0.1)
        if not ready:
            raise RuntimeError(
                f"synthetic Uvicorn readiness failed ({last_readiness}); "
                f"see {backend_log_path}",
            )
        check(ready, "loopback Uvicorn startup")

        nginx_proc = subprocess.Popen(
            [
                NGINX, "-p", str(run_dir) + "/", "-c", str(site_config),
                "-g", "daemon off;",
            ],
            stdout=nginx_log,
            stderr=subprocess.STDOUT,
        )
        time.sleep(0.25)
        check(nginx_proc.poll() is None, "isolated Nginx startup")
        rendered_site = (run_dir / "site.conf").read_text()
        check(
            "proxy_buffering off;" in rendered_site
            and "proxy_read_timeout 3700s;" in rendered_site,
            "Nginx SSE buffering and read timeout bounds",
        )

        check_http2()
        checks.append("HTTPS HTTP/2 negotiation and proxied health")

        http_connection = http.client.HTTPConnection(
            "127.0.0.1", http_port, timeout=4,
        )
        http_connection.request("GET", "/", headers={"Host": host})
        redirect = http_connection.getresponse()
        redirect.read()
        check(
            redirect.status == 301
            and redirect.getheader("Location") == origin + "/",
            "HTTP to HTTPS redirect",
        )
        http_connection.close()

        status, headers, html = request("GET", "/")
        check(status == 200 and b"NEX AI" in html.upper(), "HTTPS frontend")
        check(
            "strict-transport-security" in {name.lower() for name in headers},
            "HSTS response header",
        )
        check(
            f"wss://127.0.0.1:{https_port}" in
            headers.get("Content-Security-Policy", ""),
            "same-origin secure WebSocket CSP",
        )
        status, _headers, javascript = request("GET", "/app.js")
        check(
            status == 200 and b"loadDashboard" in javascript,
            "frontend JavaScript static asset",
        )
        status, _headers, raw = request("GET", "/health")
        check(
            status == 200 and json.loads(raw) == {"status": "healthy"},
            "proxied public health endpoint",
        )
        status, _headers, _raw = request(
            "GET", "/openapi.json",
            headers={"X-API-Key": env["NEX_API_KEY"]},
        )
        check(status == 401, "public proxy strips service API key")

        email = "stage-user@test.invalid"
        status, _headers, raw = request(
            "POST", "/auth/register",
            {
                "email": email,
                "password": "Synthetic-Staging-Password-2026",
            },
        )
        registration = json.loads(raw)
        check(
            status == 201 and registration.get("status") == "registered",
            "synthetic customer registration",
        )
        token = registration["access_token"]
        customer_auth = {"Authorization": f"Bearer {token}"}
        status, _headers, raw = request(
            "GET", "/auth/me", headers=customer_auth,
        )
        customer = json.loads(raw)
        owner_id = customer["id"]
        check(
            status == 200 and customer["email"] == email,
            "customer JWT authentication",
        )
        status, _headers, raw = request(
            "GET", "/agents", headers=customer_auth,
        )
        check(
            status == 200 and len(json.loads(raw)["agents"]) == 11,
            "owner-scoped agent listing",
        )
        status, _headers, raw = request("GET", "/billing/plans")
        check(
            status == 200
            and any(item["slug"] == "free" for item in json.loads(raw)["plans"]),
            "public billing catalog",
        )
        status, _headers, _raw = request(
            "POST", "/billing/onboarding",
            {"name": "Synthetic Staging Organization"},
            customer_auth,
        )
        check(status == 201, "synthetic billing onboarding")

        with sqlite3.connect(db_path) as connection:
            connection.execute("""
                INSERT INTO billing_plans(
                    id,slug,name,amount_minor,currency,billing_interval,seat_limit
                ) VALUES(
                    'plan_staging_paid','staging-paid','Synthetic Paid Plan',
                    1000,'USD','month',5
                )
            """)
        status, _headers, raw = request(
            "POST", "/billing/checkout",
            {"plan_id": "plan_staging_paid"},
            customer_auth,
        )
        check(
            status == 503
            and json.loads(raw).get("detail") == "Payment processing is disabled",
            "paid checkout fails closed",
        )

        status, _headers, raw = request(
            "POST", "/workflows/analyze",
            {"objective": "Create a synthetic staging workflow for proxy verification."},
            customer_auth,
        )
        check(status == 201, "local workflow planning API")
        workflow_id = json.loads(raw)["workflow"]["id"]

        sys.path.insert(0, str(BACKEND))
        from database import Database
        from database.tasks import Tasks
        from models import Task

        content = b"Synthetic staging deliverable; no customer data.\n"
        file_id = uuid.uuid4().hex
        deliverable_id = uuid.uuid4().hex
        task_id = "TASK-STAGING-001"
        with Database(db_path).transaction() as connection:
            Tasks(connection, owner_id).create(
                Task(
                    id=task_id,
                    title="Synthetic staging deliverable",
                    assigned_to="Writer",
                    owner_id=owner_id,
                ),
                workflow_id=workflow_id,
            )
            connection.execute(
                "INSERT INTO customer_files(id,owner_id,name,content) VALUES(?,?,?,?)",
                (file_id, owner_id, "staging.txt", content),
            )
            connection.execute("""
                INSERT INTO workflow_deliverables(
                    id,owner_id,workflow_id,task_id,file_id,agent,format,
                    content_type,size,sha256,criteria_json,qa_json,accepted
                ) VALUES(
                    ?,?,?,?,?, 'Writer','txt','text/plain',?,?,
                    '[]','[]',1
                )
            """, (
                deliverable_id, owner_id, workflow_id, task_id, file_id,
                len(content), hashlib.sha256(content).hexdigest(),
            ))

        status, _headers, raw = request(
            "GET", f"/workflows/{workflow_id}/deliverables",
            headers=customer_auth,
        )
        deliverables = json.loads(raw).get("deliverables", [])
        check(
            status == 200 and len(deliverables) == 1
            and deliverables[0]["accepted"],
            "owner-scoped deliverables listing",
        )
        status, headers, raw = request(
            "GET", deliverables[0]["download"], headers=customer_auth,
        )
        check(
            status == 200 and raw == content
            and "attachment" in headers.get("Content-Disposition", ""),
            "integrity-checked deliverable download",
        )

        stream = http.client.HTTPSConnection(
            "127.0.0.1",
            https_port,
            context=ssl.create_default_context(cafile=str(cert)),
            timeout=6,
        )
        stream.request(
            "GET",
            f"/workflows/{workflow_id}/events/stream?after=0",
            headers={
                "Host": host,
                "Origin": origin,
                "Authorization": f"Bearer {token}",
            },
        )
        stream_response = stream.getresponse()
        stream.sock.settimeout(4)
        event_bytes = bytearray()
        event_deadline = time.monotonic() + 4
        while b"event: plan.generated" not in event_bytes:
            if time.monotonic() >= event_deadline:
                break
            chunk = stream_response.read1(2048)
            if not chunk:
                break
            event_bytes.extend(chunk)
        check(
            stream_response.status == 200
            and stream_response.getheader("Content-Type", "").startswith(
                "text/event-stream",
            ),
            "authenticated workflow SSE response",
        )
        check(
            b"event: plan.generated" in event_bytes,
            "unbuffered resumable plan.generated SSE event delivery",
        )
        stream.close()

        second_status, _headers, raw = request(
            "POST", "/auth/register",
            {
                "email": "second-user@test.invalid",
                "password": "Synthetic-Second-Password-2026",
            },
        )
        second_token = json.loads(raw)["access_token"]
        status, _headers, _raw = request(
            "GET", f"/workflows/{workflow_id}",
            headers={"Authorization": f"Bearer {second_token}"},
        )
        check(
            second_status == 201 and status == 404,
            "cross-tenant workflow access denied",
        )

        status, _headers, raw = request(
            "POST", "/computer/agent/pairing-codes",
            headers=customer_auth,
        )
        pairing_code = json.loads(raw)["pairing_code"]
        device_id = str(uuid.uuid4())
        status, _headers, raw = request(
            "POST", "/computer/agent/pair",
            {
                "pairing_code": pairing_code,
                "device_id": device_id,
                "device_name": "Synthetic Staging Device",
            },
        )
        paired = json.loads(raw)
        check(
            status == 201 and bool(paired.get("device_token")),
            "synthetic device pairing",
        )

        async def websocket_check():
            import websockets
            from websockets.exceptions import ConnectionClosed

            async with websockets.connect(
                f"wss://127.0.0.1:{https_port}/computer/agent/ws",
                additional_headers={
                    "Authorization": f"Bearer {paired['device_token']}",
                },
                origin=origin,
                ssl=ssl.create_default_context(cafile=str(cert)),
                proxy=None,
                max_size=131072,
                ping_interval=None,
                open_timeout=5,
            ) as websocket:
                await websocket.send(json.dumps({
                    "type": "agent_hello",
                    "protocol_version": 1,
                    "device_id": device_id,
                    "capabilities": {"websocket": True, "heartbeat": True},
                }))
                state = json.loads(await asyncio.wait_for(websocket.recv(), 5))
                ping = json.loads(await asyncio.wait_for(websocket.recv(), 5))
                if state.get("status") != "connected" or ping.get("type") != "ping":
                    raise AssertionError("WebSocket authentication/heartbeat failed")
                await websocket.send(json.dumps({
                    "type": "pong",
                    "id": ping["id"],
                }))
                await websocket.send("x" * 65537)
                try:
                    await asyncio.wait_for(websocket.recv(), 5)
                except ConnectionClosed as error:
                    # Uvicorn's SansIO protocol enforces max_size in its
                    # parser and may close the transport immediately (1006)
                    # rather than completing a 1009 close handshake. The app
                    # can also reject the payload itself (4409).
                    if error.code not in (1006, 1009, 4409):
                        raise AssertionError(
                            f"unexpected oversized-frame close code {error.code}",
                        ) from None
                else:
                    raise AssertionError("oversized WebSocket frame was accepted")

        asyncio.run(websocket_check())
        checks.extend([
            "WSS device bearer authentication and heartbeat",
            "Uvicorn transport rejects frames above 64 KiB",
        ])

        _check_storage(run_dir, db_path, check)

        nginx_proc.send_signal(signal.SIGTERM)
        nginx_proc.wait(timeout=8)
        nginx_proc = None
        backend_proc.send_signal(signal.SIGTERM)
        backend_status = backend_proc.wait(timeout=35)
        backend_proc = None
        backend_log.flush()
        backend_log.close()
        backend_log = None
        shutdown_log = backend_log_path.read_text(errors="replace")
        check(
            backend_status in (0, -signal.SIGTERM)
            and "Application shutdown complete" in shutdown_log,
            "Uvicorn graceful SIGTERM shutdown",
        )

        (run_dir / "checks.txt").write_text(
            "\n".join(f"PASS {name}" for name in checks) + "\n",
        )
        print(f"Isolated staging verification passed ({len(checks)} checks).")
        print(f"Artifacts: {run_dir}")
        for name in checks:
            print(f"- {name}")
    except Exception:
        (run_dir / "failed-checks.txt").write_text(
            "\n".join(f"PASS {name}" for name in checks) + "\n",
        )
        raise
    finally:
        for process in (nginx_proc, backend_proc):
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        if backend_log is not None:
            backend_log.close()
        if nginx_log is not None:
            nginx_log.close()


if __name__ == "__main__":
    main()
