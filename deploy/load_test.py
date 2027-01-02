"""Many customers at work at the same time, against a private, disposable backend.

Every customer has the Workforce page open, as the dashboard does it: one live event stream for
the running job and a fresh status after every event. All start a job together. The AI model is a
stand-in on this computer that answers after a fixed time, so the numbers are about this server.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup_database import create_backup
from benchmark import metrics, register, server
from database.maintenance import restore

DONE = {"completed", "failed", "cancelled", "stopped"}


def model(seconds):
    """A stand-in for a local AI model."""
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            time.sleep(seconds)
            review = "verdict" in json.dumps(body["messages"])
            text = ('{"verdict":"accept","feedback":"Ready"}' if review
                    else "# Report\n\n" + "A sentence of an invented report. " * 150)
            data = json.dumps({"message": {"content": text}, "done": True, "done_reason": "stop",
                               "prompt_eval_count": 800, "eval_count": 900}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    service = ThreadingHTTPServer(("127.0.0.1", 11434), Handler)
    threading.Thread(target=service.serve_forever, daemon=True).start()
    return service


class Customer:
    def __init__(self, port, token, samples):
        self.port, self.token, self.samples = port, token, samples
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        self.used = 0

    def call(self, method, path, body=None, name=None):
        start = time.perf_counter()
        try:
            if start - self.used > 3:  # The server closes a connection nobody uses, as browsers know.
                self.conn.close()
            self.conn.request(method, path, None if body is None else json.dumps(body),
                              {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            response = self.conn.getresponse()
            data, status = response.read(), response.status
        except (OSError, http.client.HTTPException) as error:
            self.conn.close()
            data, status = b"", type(error).__name__
        self.used = time.perf_counter()
        self.samples.append((name or f"{method} {path}", (time.perf_counter() - start) * 1000, status))
        if status not in (200, 201):
            raise RuntimeError(f"{method} {path}: {status} {data[:200]!r}")
        return json.loads(data) if data[:1] in b"{[" else data

    def job(self, number):
        """Returns the status of the job, how long it took, and the number of its files."""
        start = time.perf_counter()
        flow = self.call("POST", "/workflows/analyze", {
            "objective": f"Write a short report for a made-up shop about its busiest week, number {number}",
        })["workflow"]["id"]
        self.call("POST", f"/workflows/{flow}/approve", name="POST approve")
        self.call("POST", f"/workflows/{flow}/start", name="POST start")
        stream = http.client.HTTPConnection("127.0.0.1", self.port, timeout=300)
        try:
            stream.request("GET", f"/workflows/{flow}/events/stream",
                           headers={"Authorization": "Bearer " + self.token})
            response = stream.getresponse()
            while line := response.readline():
                if line.startswith(b"data:"):
                    self.call("GET", "/workforce/status")
                    self.call("GET", f"/workflows/{flow}", name="GET workflow")
        finally:
            stream.close()
        status = self.call("GET", f"/workflows/{flow}", name="GET workflow")["workflow"]["status"]
        files = self.call("GET", f"/workflows/{flow}/deliverables", name="GET deliverables")["deliverables"]
        for item in files:
            self.call("GET", item["download"], name="GET download")
        return status, time.perf_counter() - start, len(files)


def summary(samples):
    report = {}
    for name in sorted({name for name, _, _ in samples}):
        times = sorted(ms for other, ms, _ in samples if other == name)
        report[name] = {"requests": len(times), **{
            f"p{p}": round(times[math.ceil(p / 100 * len(times)) - 1]) for p in (50, 95, 99)},
            "max": round(times[-1])}
    return report


def counts(path):
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
        return {table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("customers", "workflows", "tasks", "execution_history")}


def recovery(source, folder):
    """A backup of the database in use, and a restore of it to a new file."""
    saved = folder / "backups"
    saved.mkdir(mode=0o700)
    start = time.perf_counter()
    snapshot = create_backup(source, saved, minimum_free_mib=64)
    took = time.perf_counter() - start
    start = time.perf_counter()
    restore(snapshot, folder / "restored.db")
    return {"backup_seconds": round(took, 2), "restore_seconds": round(time.perf_counter() - start, 2),
            "size_mib": round(snapshot.stat().st_size / 2**20, 1), "restored": counts(folder / "restored.db")}


def run(folder, customers, jobs, seconds, settings):
    service = model(seconds)
    try:
        with server(str(folder), {"NEX_AI_PROVIDER": "ollama", "OLLAMA_MODEL": "stand-in",
                                  **settings}) as (process, port):
            samples, results, problems = [], [], []
            people = [Customer(port, token, samples) for _, token in register(port, customers)]

            def work(person):
                for number in range(jobs):
                    try:
                        results.append(person.job(number))
                    except Exception as error:
                        problems.append(f"{type(error).__name__}: {error}"[:300])

            cpu, _ = metrics(process.pid)
            start = time.perf_counter()
            peak, copy = 0, None
            with ThreadPoolExecutor(customers + 1) as pool:
                futures = [pool.submit(work, person) for person in people]
                while not all(future.done() for future in futures):
                    peak = max(peak, metrics(process.pid)[1])
                    if copy is None and time.perf_counter() - start > 5:
                        copy = pool.submit(recovery, folder / "bench.db", folder)  # While all are at work.
                    time.sleep(0.05)
            elapsed = time.perf_counter() - start
            times = sorted(took for _, took, _ in results)
            return {
                "customers": customers, "jobs_each": jobs, "model_seconds": seconds,
                "seconds": round(elapsed, 1), "jobs": Counter(status for status, _, _ in results),
                "jobs_without_file": sum(not files for status, _, files in results if status == "completed"),
                "job_seconds": {"p50": round(times[len(times) // 2], 1), "max": round(times[-1], 1)} if times else {},
                "latency_ms": summary(samples),
                "cpu_percent_one_core": round(100 * (metrics(process.pid)[0] - cpu) / elapsed),
                "peak_rss_mib": round(peak / 2**20), "problems": Counter(problems),
                "recovery_during_work": copy.result() if copy else None,
                "database": counts(folder / "bench.db"),
            }
    finally:
        service.shutdown()
        service.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--customers", type=int, default=20)
    parser.add_argument("--jobs", type=int, default=1, help="jobs of each customer, one after the other")
    parser.add_argument("--model-seconds", type=float, default=2)
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="a NEX_ setting")
    args = parser.parse_args()
    if not 1 <= args.customers <= 200 or not 1 <= args.jobs <= 100 or not 0 <= args.model_seconds <= 120:
        parser.error("Use 1 to 200 customers, 1 to 100 jobs and 0 to 120 seconds")
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as home:
        report = run(Path(home), args.customers, args.jobs, args.model_seconds,
                     dict(item.split("=", 1) for item in args.set))
    print(json.dumps(report, indent=2))
    if report["problems"] or set(report["jobs"]) != {"completed"} or report["jobs_without_file"]:
        raise SystemExit(1)
