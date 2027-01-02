"""Bounded loopback load against a private, disposable single-worker backend."""

import argparse
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import http.client
import json
import math
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time


BACKEND = Path(__file__).resolve().parents[1] / "backend"
ROUTES = ("/auth/me", "/agents", "/files", "/billing/plans", "/health")


def metrics(pid):
    proc = Path("/proc") / str(pid)
    fields = (proc / "stat").read_text().split()
    cpu = (int(fields[13]) + int(fields[14])) / os.sysconf("SC_CLK_TCK")
    rss = int((proc / "statm").read_text().split()[1]) * os.sysconf("SC_PAGESIZE")
    return cpu, rss


def request(conn, path, email, token):
    try:
        conn.request("GET", path, headers={"Authorization": "Bearer " + token})
        response = conn.getresponse()
        data = response.read()
        if response.status != 200:
            return str(response.status)
        body = json.loads(data)
        if path == "/auth/me" and body.get("email") != email:
            return "owner mismatch"
        if path == "/agents" and len(body["agents"]) != 11:
            return "missing agents"
        if path == "/files" and body["files"] != []:
            return "unexpected files"
        if path == "/billing/plans" and not body["plans"]:
            return "empty plan catalog"
        if path == "/health" and body != {"status": "healthy"}:
            return "unhealthy"
        return "ok"
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as error:
        conn.close()
        return type(error).__name__


def register(port, count):
    users = []
    for index in range(count):
        # Like customers in different places: each address may register only a few times.
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10,
                                          source_address=(f"127.0.1.{index + 1}", 0))
        try:
            email = f"bench-{index}@test.invalid"
            conn.request("POST", "/auth/register", json.dumps({
                "email": email, "password": "A9!" + secrets.token_urlsafe(24),
            }), {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 201:
                raise RuntimeError("Synthetic setup failed")
            token = json.loads(response.read())["access_token"]
            users.append((email, token))
        finally:
            conn.close()
    return users


def measure(pid, port, users, rounds):
    ready = threading.Barrier(len(users) + 1, timeout=20)
    go = threading.Event()

    def client(user):
        email, token = user
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        results = []
        try:
            if request(conn, "/auth/me", email, token) != "ok":
                raise RuntimeError("Warm-up failed")
            ready.wait()
            go.wait(timeout=20)
            for _ in range(rounds):
                for route in ROUTES:
                    start = time.perf_counter()
                    status = request(conn, route, email, token)
                    results.append(((time.perf_counter() - start) * 1000, status))
        finally:
            conn.close()
        return results

    with ThreadPoolExecutor(max_workers=len(users)) as pool:
        futures = [pool.submit(client, user) for user in users]
        ready.wait()
        initial, peak = metrics(pid)
        start = time.perf_counter()
        go.set()
        while not all(f.done() for f in futures):
            peak = max(peak, metrics(pid)[1])
            time.sleep(0.01)
        elapsed = time.perf_counter() - start
        cpu, rss = metrics(pid)
        results = [entry for future in futures for entry in future.result()]
    latencies = sorted(delay for delay, _ in results)
    errors = Counter(status for _, status in results if status != "ok")
    total = len(results)
    return {
        "clients": len(users), "requests": total, "seconds": round(elapsed, 3),
        "requests_per_second": round(total / elapsed, 2),
        "latency_ms": {f"p{p}": round(latencies[math.ceil(p / 100 * total) - 1], 2)
                       for p in (50, 95, 99)},
        "peak_sampled_rss_mib": round(max(peak, rss) / 2**20, 2),
        "cpu_percent_one_core": round(100 * (cpu - initial) / elapsed, 2),
        "errors": errors, "error_percent": round(100 * sum(errors.values()) / total, 3),
    }


@contextmanager
def server(home, settings=()):
    """A backend of its own in this folder: the process and its port."""
    # Never accept a target URL, a database path, or inherited credentials.
    env = {
        "HOME": home, "TMPDIR": home, "PATH": os.defpath, "LANG": "C.UTF-8",
        "PYTHON_DOTENV_DISABLED": "1", "PYTHONDONTWRITEBYTECODE": "1",
        "NEX_ENV": "staging", "NEX_DATABASE_PATH": str(Path(home) / "bench.db"),
        "NEX_JWT_SECRET": secrets.token_hex(32), "NEX_API_KEY": secrets.token_hex(32),
        "NEX_RATE_LIMIT_SECRET": secrets.token_hex(32),
        "NEX_AI_CREDENTIAL_ENCRYPTION_KEY": base64.urlsafe_b64encode(os.urandom(32)).decode(),
        "NEX_AI_CREDENTIAL_ACTIVE_KEY_VERSION": "1", "NEX_TRUSTED_HOSTS": "127.0.0.1",
        "NEX_PUBLIC_ORIGIN": "https://127.0.0.1", "NEX_CORS_ORIGINS": "https://127.0.0.1",
        "NEX_SMTP_HOST": "smtp.test.invalid", "NEX_SMTP_FROM": "nex@test.invalid",
        "NEX_ALLOW_PUBLIC_REGISTRATION": "true", "NEX_REQUIRE_EMAIL_VERIFICATION": "false",
        "NEX_BILLING_PROVIDER": "disabled", "NEX_BILLING_LIVE_ENABLED": "false",
        **dict(settings),
    }
    with socket.socket() as listener:
        # Uvicorn's --fd path wraps even TCP sockets as AF_UNIX, so asyncio
        # misses the TCP_NODELAY it normally sets for --host 127.0.0.1.
        listener.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        fd = listener.fileno()
        proc = subprocess.Popen([
            sys.executable, "-B", "-m", "uvicorn", "main:app", "--fd", str(fd),
            "--workers", "1", "--no-access-log", "--log-level", "warning",
        ], env=env, cwd=BACKEND, pass_fds=(fd,))
    try:
        # Bound only the worker, not the clients. CPU affinity approximates
        # the service's two-core budget, without requiring privileged cgroups.
        os.sched_setaffinity(proc.pid, sorted(os.sched_getaffinity(0))[:2])
        for _ in range(200):
            if proc.poll() is not None:
                raise RuntimeError("Worker exited")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            raise RuntimeError("Startup timed out")
        yield proc, port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=35)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def run(home, rounds):
    with server(home) as (proc, port):
        users = register(port, 8)
        return [measure(proc.pid, port, users[:size], rounds) for size in (1, 4, 8)]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=40)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 200:
        parser.error("Specify between 1 and 200 rounds per client")
    with tempfile.TemporaryDirectory() as home:
        report = run(home, args.rounds)
    print(json.dumps({"routes": ROUTES, "worker_cpus": min(2, len(os.sched_getaffinity(0))),
                      "results": report}, indent=2))
    if any(result["errors"] for result in report):
        raise SystemExit(1)
