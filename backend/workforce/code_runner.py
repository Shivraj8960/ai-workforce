"""Optional execution of generated code, always outside this process and server account.

The backend only talks to a runner; it never starts code itself. Another runner,
for example a hosted sandbox, is one more function in RUNNERS.
"""

import json
import os
import re
import socket
import sys
import time
from pathlib import PurePosixPath


DEFAULT_SOCKET = "/run/nex-ai-code-runner/runner.sock"
TIMEOUT = 150  # Above the runner's own limit plus its queue.
MAX_ANSWER = 256 * 1024
STATUSES = {"passed", "failed", "timeout", "nothing"}
_TESTS = re.compile(r"(?:.*/)?(?:test_[^/]*\.py|[^/]*_test\.py|[^/]*\.test\.(?:js|mjs|cjs))")


class RunnerError(Exception):
    """The message is a fixed string that is safe to show."""


def _local(job, timeout):
    """The runner in deploy/code_runner, over its local socket."""
    deadline = time.monotonic() + timeout
    answer = bytearray()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as link:
        link.settimeout(timeout)
        link.connect(os.getenv("NEX_CODE_RUNNER_SOCKET", "").strip() or DEFAULT_SOCKET)
        link.sendall(json.dumps(job).encode() + b"\n")
        while not answer.endswith(b"\n"):
            link.settimeout(max(0.01, deadline - time.monotonic()))
            data = link.recv(65536)
            if not data or len(answer) > MAX_ANSWER:
                raise ValueError
            answer += data
    return json.loads(answer)


RUNNERS = {"local": _local}


def enabled():
    return os.getenv("NEX_CODE_RUNNER", "").strip().lower() in RUNNERS


def run(mode, files, timeout=TIMEOUT):
    """Run the tests of a project, or one python or node script. Returns (status, output)."""
    if not enabled():
        raise RunnerError("Running code is switched off on this server.")
    try:
        answer = RUNNERS[os.environ["NEX_CODE_RUNNER"].strip().lower()](
            {"mode": mode, "files": files}, max(1, min(TIMEOUT, timeout)))
        status, output = answer["status"], answer["output"]
        if status not in STATUSES or not isinstance(output, str):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise RunnerError("The code runner is not available right now.") from None
    return status, output.replace("\0", "")[:20000]


def has_tests(files):
    return any(_TESTS.fullmatch(name) for name in files)


def missing_package(output, files):
    """A third-party package the sandbox does not have. That is no fault of the code."""
    own = {PurePosixPath(name).parts[0].removesuffix(".py") for name in files}
    own |= {PurePosixPath(name).stem for name in files}
    for name in re.findall(r"No module named '([\w-]+)", output):
        if name not in own and name not in sys.stdlib_module_names:
            return name
    found = re.search(r"Cannot find (?:module|package) '([@a-z0-9][\w@/.-]*)'", output)
    return found[1] if found else None
