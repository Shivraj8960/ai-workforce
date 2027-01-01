#!/usr/bin/env python3
"""Run customer-project code in throwaway containers, apart from the NEX AI backend.

Access to Docker equals control of the server, so the backend never gets it.
This small service does, and it accepts one fixed kind of job over a local
socket: a few text files and a mode. Callers cannot choose the image, the
command, mounts, limits or the network.
"""

import argparse
import json
import os
import re
import socketserver
import subprocess
import threading
import uuid
from pathlib import Path

MODES = {"tests", "python", "node"}
LABEL = "nex-ai-code-runner"
MAX_REQUEST = 8 * 1024 * 1024
MAX_FILES = 200
MAX_TEXT = 2 * 1024 * 1024
MAX_OUTPUT = 16 * 1024
NOTHING = 90
START_GRACE = 15


class Refused(ValueError):
    pass


def check(job):
    if not isinstance(job, dict) or set(job) != {"mode", "files"} or job["mode"] not in MODES:
        raise Refused
    files = job["files"]
    if not isinstance(files, dict) or not 1 <= len(files) <= MAX_FILES or (job["mode"] != "tests" and len(files) != 1):
        raise Refused
    total = 0
    for name, text in files.items():
        parts = name.split("/")
        if (not isinstance(text, str) or not 0 < len(name) <= 200 or not name.isprintable() or "\\" in name
                or name.startswith("-") or any(part in {"", ".", ".."} for part in parts)):
            raise Refused
        try:
            total += len(text.encode("utf-8"))
        except UnicodeError:
            raise Refused from None
    if total > MAX_TEXT:
        raise Refused
    return job


def command(image, name, runtime=None):
    return [
        "docker", "run", "--rm", "--interactive", "--name", name, "--label", LABEL, "--pull", "never",
        *(["--runtime", runtime] if runtime else []),
        "--network", "none", "--read-only", "--user", "65534:65534", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--ipc", "none", "--init",
        "--memory", "512m", "--memory-swap", "512m", "--cpus", "1", "--pids-limit", "128",
        "--ulimit", "nofile=256:256", "--ulimit", "core=0:0",
        "--tmpfs", "/work:rw,noexec,nosuid,nodev,size=64m,mode=1777",
        "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
        "--log-driver", "none", image,
    ]


class Output:
    """Keeps the start and the end of an endless stream."""

    def __init__(self, limit=MAX_OUTPUT):
        self.half, self.head, self.tail, self.size = limit // 2, bytearray(), bytearray(), 0

    def add(self, data):
        self.size += len(data)
        room = self.half - len(self.head)
        self.head += data[:room]
        self.tail = (self.tail + data[room:] if room < len(data) else self.tail)[-self.half:]

    def text(self):
        lost = self.size > len(self.head) + len(self.tail)
        raw = bytes(self.head) + (b"\n[output shortened]\n" if lost else b"") + bytes(self.tail)
        return "".join(char for char in raw.decode("utf-8", "replace") if char in "\n\t" or char.isprintable())


def execute(job, image, *, timeout=60, runtime=None):
    name = "nex-run-" + uuid.uuid4().hex
    output = Output()
    process = subprocess.Popen(command(image, name, runtime), stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def send():
        try:
            process.stdin.write(json.dumps(job).encode())
            process.stdin.close()
        except OSError:
            pass  # The container ended early; its status says why.

    def receive():
        while data := process.stdout.read1(65536):
            output.add(data)

    threads = [threading.Thread(target=target, daemon=True) for target in (send, receive)]
    for thread in threads:
        thread.start()
    try:
        status = process.wait(timeout=timeout + START_GRACE)
    except subprocess.TimeoutExpired:
        status = None
    finally:
        # Stopping the client does not stop the container. Killing one that is gone is harmless.
        if process.poll() is None:
            subprocess.run(["docker", "kill", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=30, check=False)
            subprocess.run(["docker", "rm", "--force", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=30, check=False)
            process.kill()
            process.wait()
        for thread in threads:
            thread.join(5)
    if status in (125, 126, 127):
        return {"status": "unavailable", "output": ""}  # Docker itself failed, details stay in its log.
    return {"status": {None: "timeout", 0: "passed", NOTHING: "nothing"}.get(status, "failed"),
            "output": output.text()}


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, path, image, *, timeout=60, runtime=None, parallel=2):
        self.image, self.seconds, self.runtime = image, timeout, runtime
        self.slots = threading.BoundedSemaphore(parallel)
        self.waiting = threading.BoundedSemaphore(parallel + 8)
        super().__init__(str(path), Handler)


class Handler(socketserver.StreamRequestHandler):
    timeout = 10

    def handle(self):
        if not self.server.waiting.acquire(blocking=False):
            return self.answer({"status": "unavailable", "output": ""})
        try:
            raw = self.rfile.readline(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST or not raw.endswith(b"\n"):
                raise Refused
            job = check(json.loads(raw))
            if not self.server.slots.acquire(timeout=self.server.seconds):
                return self.answer({"status": "unavailable", "output": ""})
            try:
                result = execute(job, self.server.image, timeout=self.server.seconds, runtime=self.server.runtime)
            finally:
                self.server.slots.release()
        except (ValueError, RecursionError, TimeoutError):
            result = {"status": "refused", "output": ""}
        except (OSError, subprocess.SubprocessError):
            result = {"status": "unavailable", "output": ""}
        finally:
            self.server.waiting.release()
        self.answer(result)

    def answer(self, result):
        try:
            self.wfile.write(json.dumps(result).encode() + b"\n")
        except OSError:
            pass


def remove_leftovers():
    """Containers of an earlier run that was stopped by force."""
    found = subprocess.run(["docker", "ps", "--all", "--quiet", "--filter", "label=" + LABEL],
                           capture_output=True, text=True, timeout=30, check=True).stdout.split()
    if found:
        subprocess.run(["docker", "rm", "--force", *found], stdout=subprocess.DEVNULL, timeout=60, check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", default="/run/nex-ai-code-runner/runner.sock", type=Path)
    parser.add_argument("--image", default="nex-code-sandbox:1")
    parser.add_argument("--runtime", help="stronger container runtime, such as runsc (gVisor)")
    parser.add_argument("--timeout", default=60, type=int, choices=range(5, 301), metavar="5-300")
    args = parser.parse_args()
    if not re.fullmatch(r"[\w./:@-]{1,200}", args.image) or args.image.startswith("-"):
        parser.error("invalid image name")
    remove_leftovers()
    args.socket.unlink(missing_ok=True)
    os.umask(0o117)  # Only the service and its group may connect.
    with Server(args.socket, args.image, timeout=args.timeout, runtime=args.runtime) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
