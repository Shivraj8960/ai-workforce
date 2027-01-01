"""Generated code runs only through the optional runner, and its result is reported honestly."""

import json
import socketserver
import threading
import zipfile
from io import BytesIO

import pytest

import nex_config
import providers
from test_deliverables import ACCEPT, HANDOFF, block, deliver  # noqa: F401 - shared fixture
from test_workforce import team  # noqa: F401 - shared fixture
from workforce import agent_tools, artifacts, code_runner

OBJECTIVE = "Build a web app for a bakery"
GOOD = {"app.py": "def add(a, b):\n    return a + b", "test_app.py": "from app import add\n\ndef test_add():\n    assert add(1, 2) == 3"}


class Model:
    def __init__(self, *drafts):
        self.drafts, self.prompts, self.reviews = list(drafts), [], []

    def __call__(self, prompt, **options):
        if "For this verification step" in prompt:
            self.reviews.append(prompt)
            text = ACCEPT
        elif "Task title:\nPrepare the requested deliverable" in prompt:
            self.prompts.append(prompt)
            files = self.drafts.pop(0) if len(self.drafts) > 1 else self.drafts[0]
            text = "".join(block("result.zip/" + name, content) for name, content in files.items()) + HANDOFF
        else:
            text = "Noted." + HANDOFF
        usage = {"input_tokens": 50, "output_tokens": 20, "estimated": False}
        if options.get("observe"):
            options["observe"]({"provider": "ollama", "model": "m", "outcome": "completed", "duration_ms": 1, **usage})
        return {"result": text, "provider": "ollama", "model": "m", "tool_calls": [], **usage}


@pytest.fixture
def runner(monkeypatch):
    """A replaceable runner whose answers the test chooses."""
    class Runner:
        jobs, answers = [], []

    fake = Runner()
    fake.jobs, fake.answers = [], [{"status": "passed", "output": "1 passed"}]

    def run(job, timeout):
        fake.jobs.append(job)
        answer = fake.answers.pop(0) if len(fake.answers) > 1 else fake.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setitem(code_runner.RUNNERS, "local", run)
    monkeypatch.setenv("NEX_CODE_RUNNER", "local")
    return fake


def check(files):
    return next(item for item in files["result.zip"][0]["qa"] if item["check"] == "automated_tests")


def test_switched_off_by_default(deliver, monkeypatch):  # noqa: F811
    monkeypatch.delenv("NEX_CODE_RUNNER", raising=False)
    model = Model(GOOD)
    _, files, _ = deliver(OBJECTIVE, model)
    assert "automated_tests" not in json.dumps(files["result.zip"][0]["qa"])
    assert "Include automated tests" not in model.prompts[0]
    assert agent_tools.unavailable("run_code", True)
    with pytest.raises(code_runner.RunnerError, match="switched off"):
        code_runner.run("python", {"main.py": "print(1)"})


def test_passing_tests_are_recorded_and_shown_to_the_reviewer(deliver, runner):  # noqa: F811
    model = Model(GOOD)
    _, files, _ = deliver(OBJECTIVE, model)
    assert runner.jobs[0]["mode"] == "tests" and set(runner.jobs[0]["files"]) == set(GOOD)
    assert check(files) == {"check": "automated_tests", "passed": True, "status": "passed"}
    assert "Include automated tests in result.zip" in model.prompts[0]
    assert any('"status": "passed"' in review for review in model.reviews)


def test_failing_tests_go_back_to_the_developer(deliver, runner):  # noqa: F811
    runner.answers = [{"status": "failed", "output": "assert add(1, 2) == 4"}, {"status": "passed", "output": "ok"}]
    model = Model({**GOOD, "app.py": "def add(a, b):\n    return 4"}, GOOD)
    _, files, _ = deliver(OBJECTIVE, model)
    assert "automated tests of result.zip failed" in model.prompts[1] and "assert add(1, 2) == 4" in model.prompts[1]
    assert len(model.reviews) == 1  # A broken draft costs no review.
    assert check(files)["passed"] is True
    with zipfile.ZipFile(BytesIO(files["result.zip"][1].content)) as archive:
        assert b"a + b" in archive.read("app.py")


@pytest.mark.parametrize("status,words", [("failed", "failed."), ("timeout", "took too long.")])
def test_project_whose_tests_never_pass_is_not_delivered(deliver, runner, status, words):  # noqa: F811
    runner.answers = [{"status": status, "output": "boom"}]
    _, files, results = deliver(OBJECTIVE, Model(GOOD), status="failed")
    assert not files
    reason = next(r["result"] for r in results if "did not pass its tests" in r["result"])
    assert words in reason


@pytest.mark.parametrize("answer", [
    ConnectionRefusedError(), TimeoutError(), {"status": "unavailable", "output": ""}, {"status": "refused", "output": ""},
    {"status": "failed", "output": "E   ModuleNotFoundError: No module named 'flask'"},
    {"status": "passed"}, [], "text",
])
def test_runner_trouble_never_blocks_or_fakes_a_result(deliver, runner, answer):  # noqa: F811
    runner.answers = [answer]
    _, files, _ = deliver(OBJECTIVE, Model(GOOD))
    assert check(files) == {"check": "automated_tests", "passed": False, "status": "unavailable"}


def test_project_without_tests_says_so(deliver, runner):  # noqa: F811
    _, files, _ = deliver(OBJECTIVE, Model({"index.html": "<!doctype html><html></html>"}))
    assert not runner.jobs and check(files)["status"] == "not_included"


@pytest.mark.parametrize("output,files,expected", [
    ("No module named 'flask'", GOOD, "flask"),
    ("No module named 'app'", GOOD, None),
    ("No module named 'helpers.text'", {"helpers/text.py": ""}, None),
    ("No module named 'json.missing'", GOOD, None),
    ("Error: Cannot find module 'express'", {"a.test.js": ""}, "express"),
    ("Error: Cannot find module './missing'", {"a.test.js": ""}, None),
    ("assert 1 == 2", GOOD, None),
])
def test_missing_package_is_told_apart_from_a_bug(output, files, expected):
    assert code_runner.missing_package(output, files) == expected


def test_run_code_tool(runner):
    session = agent_tools.Session("x")
    args = session.parse("run_code", '{"language": "python", "code": "print(6 * 7)"}')
    runner.answers = [{"status": "passed", "output": "42\n"}]
    assert session.run("run_code", args) == "The script finished.\n42\n"
    assert runner.jobs == [{"mode": "python", "files": {"main.py": "print(6 * 7)"}}]
    runner.answers = [{"status": "failed", "output": "x" * 20000}]
    assert "ended with an error" in session.run("run_code", args) and len(session.run("run_code", args)) < 7000
    runner.answers = [OSError()]
    with pytest.raises(agent_tools.ToolError, match="not available"):
        session.run("run_code", args)
    with pytest.raises(agent_tools.ToolError):
        session.parse("run_code", '{"language": "bash", "code": "id"}')


def test_plan_offers_code_only_while_the_runner_is_on(team, runner, monkeypatch):  # noqa: F811
    def tools():
        plan = team("/workflows/analyze", {"objective": OBJECTIVE}, status=201)["workflow"]["plan"]
        return {name for task in plan["tasks"] for name in task.get("allowed_tools", [])}

    assert "run_code" in tools()
    monkeypatch.setenv("NEX_CODE_RUNNER", "disabled")
    assert "run_code" not in tools()


@pytest.mark.parametrize("reply,ok", [
    (b'{"status":"passed","output":"hi"}\n', True), (b'{"status":"passed"', False), (b"", False),
    (b"x" * (code_runner.MAX_ANSWER + 70000), False),
])
def test_local_socket(monkeypatch, tmp_path, reply, ok):
    seen = []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            seen.append(json.loads(self.rfile.readline()))
            try:
                self.wfile.write(reply)
            except OSError:
                pass

    path = str(tmp_path / "r.sock")
    monkeypatch.setenv("NEX_CODE_RUNNER", "local")
    monkeypatch.setenv("NEX_CODE_RUNNER_SOCKET", path)
    with socketserver.UnixStreamServer(path, Handler) as server:
        threading.Thread(target=server.handle_request, daemon=True).start()
        if ok:
            assert code_runner.run("python", {"main.py": "é"}) == ("passed", "hi")
        else:
            with pytest.raises(code_runner.RunnerError, match="not available"):
                code_runner.run("python", {"main.py": "é"}, timeout=3)
    assert seen == [{"mode": "python", "files": {"main.py": "é"}}]


@pytest.mark.parametrize("env,valid", [
    ({}, True), ({"NEX_CODE_RUNNER": "disabled"}, True), ({"NEX_CODE_RUNNER": "local"}, True),
    ({"NEX_CODE_RUNNER": "docker"}, False), ({"NEX_CODE_RUNNER_SOCKET": "relative.sock"}, False),
])
def test_configuration(env, valid):
    if valid:
        nex_config._validate_code_runner(env)
    else:
        with pytest.raises(nex_config.ConfigurationError):
            nex_config._validate_code_runner(env)


def test_only_archives_ask_for_tests():
    assert "automated tests" not in artifacts.instructions([{"name": "a.py", "format": "py"}], tested=True)
