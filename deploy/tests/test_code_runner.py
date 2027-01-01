import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest

from deploy.code_runner import runner

IMAGE = "nex-code-sandbox:1"
FOLDER = Path(runner.__file__).parent


def image_ready():
    return bool(shutil.which("docker")) and subprocess.run(
        ["docker", "image", "inspect", IMAGE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    ).returncode == 0


class RequestTests(unittest.TestCase):
    def test_only_text_files_and_known_modes_are_accepted(self):
        good = {"mode": "tests", "files": {"a/b.py": "x"}}
        self.assertEqual(runner.check(good), good)
        for bad in (
            [], {"mode": "tests"}, {**good, "image": "other"}, {**good, "mode": "sh"}, {**good, "files": {}},
            {**good, "files": {"../x": ""}}, {**good, "files": {"/etc/x": ""}}, {**good, "files": {"a//b": ""}},
            {**good, "files": {"a\\b": ""}}, {**good, "files": {"-c": ""}}, {**good, "files": {"a\nb": ""}},
            {**good, "files": {"a": 1}}, {**good, "files": {"a": "\ud800"}},
            {**good, "files": {"a": "x" * (runner.MAX_TEXT + 1)}}, {"mode": "python", "files": {"a": "", "b": ""}},
            {**good, "files": {str(n): "" for n in range(runner.MAX_FILES + 1)}},
        ):
            with self.subTest(str(bad)[:60]), self.assertRaises(runner.Refused):
                runner.check(bad)

    def test_container_is_locked_down(self):
        text = " ".join(runner.command(IMAGE, "n", "runsc"))
        for option in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
                       "--user 65534:65534", "--memory 512m --memory-swap 512m", "--pids-limit 128", "--rm",
                       "--pull never", "--runtime runsc"):
            self.assertIn(option, text)
        for option in ("--volume", " -v ", "--mount", "--privileged", "docker.sock", "--env"):
            self.assertNotIn(option, text)
        self.assertTrue(text.endswith(IMAGE))

    def test_output_is_bounded(self):
        output = runner.Output(20)
        for _ in range(1000):
            output.add(b"abcdefg\x1b")
        self.assertIn("[output shortened]", output.text())
        self.assertLess(len(output.text()), 60)
        self.assertNotIn("\x1b", output.text())
        small = runner.Output(20)
        small.add(b"0123456789abcde")
        self.assertEqual(small.text(), "0123456789abcde")

    def test_backend_never_gets_docker(self):
        unit = (FOLDER / "nex-ai-code-runner.service").read_text()
        self.assertIn("SupplementaryGroups=docker", unit)
        self.assertRegex(unit, "User=nex-ai-runner\n")
        self.assertNotIn("docker", (FOLDER.parent / "systemd/nex-ai.service").read_text())
        self.assertTrue(re.search(r"^USER 65534:65534$", (FOLDER / "Dockerfile").read_text(), re.M))


@unittest.skipUnless(image_ready(), "the sandbox image is not built here")
class SandboxTests(unittest.TestCase):
    def run_code(self, code, mode="python", timeout=20):
        return runner.execute({"mode": mode, "files": code if isinstance(code, dict) else {"main.py": code}},
                              IMAGE, timeout=timeout)

    def test_project_tests(self):
        source = {"src/calc.py": "def add(a, b): return a + b",
                  "tests/test_calc.py": "from src.calc import add\ndef test_add(): assert add(1, 2) == 3"}
        self.assertEqual(self.run_code(source, "tests")["status"], "passed")
        source["a.test.js"] = "require('node:test')('x', () => { throw new Error('boom') })"
        result = self.run_code(source, "tests")
        self.assertEqual(result["status"], "failed")
        self.assertIn("boom", result["output"])
        self.assertEqual(self.run_code({"test_a.py": "x = 1"}, "tests")["status"], "nothing")
        self.assertEqual(self.run_code({"a.js": "x"}, "tests")["status"], "nothing")

    def test_no_network_host_files_or_privileges(self):
        result = self.run_code("""
import os, socket
for host in ("1.1.1.1", "169.254.169.254", "172.17.0.1"):
    try:
        socket.create_connection((host, 80), 2); print("LEAK", host)
    except OSError: pass
for path in ("/x", "/sandbox.py", "/usr/x"):
    try:
        open(path, "a"); print("LEAK", path)
    except OSError: pass
status = open("/proc/self/status").read()
print("LEAK" if os.getuid() == 0 or "CapEff:\\t0000000000000000" not in status or "NoNewPrivs:\\t1" not in status else "ok")
print("LEAK socket" if os.path.exists("/var/run/docker.sock") else "ok", sorted(os.environ))
""")
        self.assertEqual(result["status"], "passed")
        self.assertNotIn("LEAK", result["output"])
        self.assertNotIn("NEX_", result["output"])

    def test_resource_limits(self):
        memory = self.run_code("x = bytearray(900 * 1024 ** 2)\nx[::4096] = b'1' * len(x[::4096])\nprint('bad')")
        self.assertEqual(memory["status"], "failed")
        self.assertNotIn("bad", memory["output"])
        disk = self.run_code("f = open('/tmp/x', 'wb')\nfor _ in range(200): f.write(b'1' * 1024 ** 2)\nprint('bad')")
        self.assertIn("No space left", disk["output"])
        # Flooding with processes ends in an error inside, never outside.
        forks = self.run_code("import os, time\nn = 0\ntry:\n  while True:\n    if os.fork() == 0: time.sleep(30)\n"
                              "    n += 1\nexcept OSError: print('stopped', n < 128, flush=True); os._exit(0)")
        self.assertIn("stopped True", forks["output"])

    def test_endless_program_is_stopped_and_removed(self):
        result = self.run_code("while True: print('a' * 1000)", timeout=3 - runner.START_GRACE)
        self.assertEqual(result["status"], "timeout")
        self.assertLess(len(result["output"]), runner.MAX_OUTPUT + 100)
        left = subprocess.run(["docker", "ps", "-aq", "--filter", "label=" + runner.LABEL],
                              capture_output=True, text=True, check=True).stdout
        self.assertEqual(left, "")

    def test_service_answers_over_its_socket(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "r.sock"
            with runner.Server(path, IMAGE, timeout=20) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()
                answers = []
                for job in ({"mode": "node", "files": {"main.js": "console.log(6 * 7)"}}, {"mode": "sh", "files": {}}):
                    with socket.socket(socket.AF_UNIX) as link:
                        link.connect(str(path))
                        link.sendall(json.dumps(job).encode() + b"\n")
                        answers.append(json.loads(link.makefile().readline()))
                server.shutdown()
            self.assertEqual(answers, [{"status": "passed", "output": "42\n"}, {"status": "refused", "output": ""}])


if __name__ == "__main__":
    unittest.main()
