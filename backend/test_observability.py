"""The server log and the list of errors: everything that failed, and nothing that a customer wrote."""

import io
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

import main
import observability
from observability import Errors, Recorder, describe, errors_path, recording
from test_identity import auth, client, credentials, login, provision  # noqa: F401 (fixture)

SECRET = "PRIVATE customer text"


@pytest.fixture
def lines(monkeypatch):
    """What the server writes to its log."""
    stream = io.StringIO()
    monkeypatch.setattr("sys.stderr", stream)
    return lambda: [json.loads(line) for line in stream.getvalue().splitlines()]


@pytest.fixture
def server(tmp_path, monkeypatch, lines):
    monkeypatch.setenv("NEX_ENV", "production")
    with recording(tmp_path / "workforce.db") as recorder:
        yield recorder


@pytest.fixture
def site(lines, client):  # noqa: F811
    """The recorder of the running application. Its log goes to lines."""
    return next(item for item in logging.getLogger().handlers if isinstance(item, Recorder))


def listed(server):
    server.flush()
    return server.errors.list()


def fail(text=SECRET):
    try:
        try:
            raise KeyError(text)
        except KeyError as exc:
            raise ValueError(text) from exc
    except ValueError:
        logging.getLogger("nex.work").exception("A task failed")


def entry(number, **changes):
    now = int(time.time())
    return {"id": str(number), "type": "ValueError", "place": "x.py:1 run", "message": "Failed", "route": None,
            "detail": "[]", "reference": None, "count": 1, "first_seen": now, "last_seen": now, **changes}


@pytest.fixture
def broken(client, monkeypatch):  # noqa: F811
    """A signed-in customer, and a route whose code fails."""
    body = credentials("ann")
    provision(body)
    session = login(client, body)

    def explode(*_):
        raise RuntimeError(SECRET)

    monkeypatch.setattr("first_task._model", explode)
    return lambda: client.get(f"/first-task?q={SECRET}", headers=auth(session))


def test_an_error_has_types_and_places_but_no_text(server, lines):
    fail()
    line, = lines()
    assert line["level"] == "error" and line["message"] == "A task failed" and line["logger"] == "nex.work"
    assert [part["type"] for part in line["error"]] == ["ValueError", "KeyError"]
    assert line["error"][0]["at"][-1].startswith("test_observability.py:") and line["error"][0]["at"][-1].endswith(" fail")
    row, = listed(server)
    assert (row["type"], row["message"], row["count"]) == ("ValueError", "A task failed", 1)
    assert row["place"].endswith(" fail") and row["detail"] == line["error"]
    assert SECRET not in json.dumps([lines(), row])
    assert SECRET.encode() not in server.errors.path.read_bytes()


def test_an_error_inside_a_library_names_both_ends():
    try:
        json.loads("{" + SECRET)
    except ValueError as exc:
        at = describe(exc)[0]["at"]
    assert at[0].startswith("test_observability.py:") and at[-1].startswith("json/decoder.py:")


def test_a_hidden_cause_stays_hidden():
    try:
        try:
            raise KeyError(SECRET)
        except KeyError:
            raise ValueError("x") from None
    except ValueError as exc:
        assert [part["type"] for part in describe(exc)] == ["ValueError"]


def test_other_libraries_cannot_bring_values_into_the_log(server, lines):
    log = logging.getLogger("httpx")
    log.info("HTTP Request: %s", SECRET)
    log.warning("Retrying %s", SECRET)
    logging.getLogger("asyncio").error("Task exception was never retrieved\nfuture: " + SECRET)
    assert [line["message"] for line in lines()] == ["Retrying %s", "Task exception was never retrieved"]
    assert SECRET not in json.dumps([lines(), listed(server)])


def test_a_line_break_cannot_fake_a_line(server, lines):
    logging.getLogger("nex.work").warning("Name: %s", 'x"}\n{"level":"error"}')
    assert len(lines()) == 1


def test_the_same_error_is_counted(server):
    for _ in range(3):
        fail()
    server.flush()
    fail()
    row, = listed(server)
    assert row["count"] == 4 and row["first_seen"] <= row["last_seen"]
    logging.getLogger("nex.work").error("Something else")
    assert {row["count"] for row in listed(server)} == {1, 4}


def test_too_many_different_errors_do_not_fill_the_memory(server, monkeypatch):
    monkeypatch.setattr(observability, "PENDING", 3)
    server.acquire()  # The writing thread has to wait.
    try:
        for number in range(9):
            logging.getLogger("nex.work").error(f"Error {number}")
        assert len(server.pending) == 3
    finally:
        server.release()


def test_old_and_surplus_errors_are_removed(tmp_path, monkeypatch):
    errors, now = Errors(tmp_path / "e.db"), int(time.time())
    errors.add([entry(1, last_seen=now - 31 * 86400), entry(2, last_seen=now - 29 * 86400), entry(3)])
    assert [row["id"] for row in errors.list()] == ["3", "2"]
    monkeypatch.setattr(observability, "KEEP_ERRORS", 1)
    errors.add([entry(4, last_seen=now + 1)])
    assert [row["id"] for row in errors.list()] == ["4"]


def test_a_solved_error_comes_back_as_news(tmp_path):
    errors = Errors(tmp_path / "e.db")
    assert errors.list() == [] and errors.unmailed() == [] and not errors.solve("1")
    errors.add([entry(1), entry(2)])
    errors.mailed(errors.unmailed())
    assert errors.unmailed() == []
    assert errors.solve("1") and not errors.solve("3")
    assert [(row["id"], bool(row["solved_at"])) for row in errors.list()] == [("2", False), ("1", True)]
    errors.add([entry(1, reference="new"), entry(2)])
    assert [row["id"] for row in errors.unmailed()] == ["1"]
    assert not any(row["solved_at"] for row in errors.list())


def test_an_unsolved_error_is_mentioned_again_after_a_day(tmp_path):
    errors, now = Errors(tmp_path / "e.db"), int(time.time())
    errors.add([entry(1), entry(2, last_seen=now - 3 * 86400)])
    with sqlite3.connect(errors.path) as conn:
        conn.execute("UPDATE errors SET mailed_at=?", (now - 86401,))
    assert [row["id"] for row in errors.unmailed()] == ["1"]  # The other one has not happened since.


def test_the_file_is_private_and_a_damaged_one_is_replaced(tmp_path):
    errors = Errors(tmp_path / "e.db")
    errors.path.write_bytes(b"damaged " * 100)
    errors.add([entry(1)])
    assert len(errors.list()) == 1 and errors.path.stat().st_mode & 0o777 == 0o600


def test_logging_goes_on_when_the_list_cannot_be_written(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NEX_ENV", "production")
    with recording(tmp_path / "missing" / "workforce.db") as server:
        fail()
        server.flush()
    assert {"A task failed", "The list of errors could not be written"} == {
        json.loads(line)["message"] for line in capsys.readouterr().err.splitlines()}


def test_errors_are_written_without_being_asked(server):
    fail()
    deadline = time.monotonic() + 5
    while not server.errors.list() and time.monotonic() < deadline:
        time.sleep(.05)
    assert len(server.errors.list()) == 1


def test_a_failed_thread_is_recorded(server):
    thread = threading.Thread(target=lambda: int(SECRET))
    thread.start()
    thread.join()
    row, = listed(server)
    assert row["message"] == "A thread ended with an error" and row["type"] == "ValueError"


def test_everything_is_put_back_afterwards(tmp_path):
    uvicorn, handler = logging.getLogger("uvicorn"), logging.NullHandler()
    uvicorn.addHandler(handler)
    uvicorn.propagate, handlers = False, uvicorn.handlers[:]
    try:
        before = (logging.getLogger().handlers[:], logging.getLogger().level, threading.excepthook)
        with recording(tmp_path / "workforce.db"):
            assert uvicorn.handlers == [] and uvicorn.propagate and logging.getLogger("uvicorn.access").disabled
        assert uvicorn.handlers == handlers and not uvicorn.propagate
        assert not logging.getLogger("uvicorn.access").disabled
        assert (logging.getLogger().handlers, logging.getLogger().level, threading.excepthook) == before
    finally:
        uvicorn.removeHandler(handler)
        uvicorn.propagate = True


def test_a_failed_request_gives_the_customer_a_reference(site, broken, lines):
    response = broken()
    reference = response.headers["x-request-id"]
    assert response.status_code == 500
    assert response.json() == {"detail": f"Something went wrong on our side. Reference: {reference}"}
    assert response.headers["cache-control"] == "no-store"
    failed, ended = [line for line in lines() if line.get("request") == reference]
    assert failed["message"] == "A request failed" and failed["error"][0]["type"] == "RuntimeError"
    assert ended["route"] == "/first-task" and ended["status"] == 500 and ended["method"] == "GET" and ended["ms"] >= 0
    row, = listed(site)
    assert row["reference"] == reference and row["route"] == "/first-task" and row["type"] == "RuntimeError"
    assert SECRET not in json.dumps([lines(), row])


def test_ordinary_requests_are_logged_by_route_only(site, client, lines):  # noqa: F811
    first = client.get("/workflows/WF-secret", headers={"X-Request-ID": "mine"})
    second = client.get("/health")
    assert first.headers["x-request-id"] != "mine" and first.headers["x-request-id"] != second.headers["x-request-id"]
    line, = [line for line in lines() if line["message"] == "request"]
    assert line["status"] == 401 and "WF-secret" not in json.dumps(lines())
    assert listed(site) == []


def test_a_planned_answer_500_is_an_error_too(site, client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main.app.router, "routes", [*main.app.router.routes])

    @main.app.get("/auth/synthetic-failure")
    def failure():
        raise HTTPException(500, "Broken")

    monkeypatch.setattr("accounts.PUBLIC_AUTH", {*main.accounts.PUBLIC_AUTH, "/auth/synthetic-failure"})
    assert client.get("/auth/synthetic-failure").json() == {"detail": "Broken"}
    row, = listed(site)
    assert row["message"] == "A request ended with status 500" and row["route"] == "/auth/synthetic-failure"


def test_only_platform_administrators_see_the_list(client, tmp_path):  # noqa: F811
    Errors(errors_path(main.DATABASE)).add([entry(1)])
    sessions = {}
    for role in ("customer", "workspace_admin", "platform_admin"):
        body = credentials(role.replace("_", "-"))
        owner = provision(body)
        with main.database().transaction() as conn:
            conn.execute("UPDATE customers SET role=? WHERE id=?", (role, owner))
        sessions[role] = auth(login(client, body))
    for role in ("customer", "workspace_admin"):
        assert client.get("/admin/errors", headers=sessions[role]).status_code == 403
        assert client.post("/admin/errors/1/solved", headers=sessions[role]).status_code == 403
    assert client.get("/admin/errors").status_code == 401
    admin = sessions["platform_admin"]
    data = client.get("/admin/errors", headers=admin).json()
    assert data["alerts"] is False and [row["id"] for row in data["errors"]] == ["1"] and not data["errors"][0]["solved_at"]
    assert client.post("/admin/errors/1/solved", headers=admin).status_code == 200
    assert client.post("/admin/errors/2/solved", headers=admin).status_code == 404
    assert client.get("/admin/errors", headers=admin).json()["errors"][0]["solved_at"]


def test_the_operator_gets_one_email_about_new_errors(tmp_path, inbox, monkeypatch):
    monkeypatch.setenv("NEX_ALERT_EMAIL", "operator@test.invalid")
    with recording(tmp_path / "workforce.db") as server:
        fail()
        mail, recipients = inbox.deliveries.get(timeout=10)
        text = mail.get_content()
        assert recipients == ("operator@test.invalid",) and mail["Subject"] == "NEX AI: 1 new server error"
        assert "ValueError in test_observability.py" in text and SECRET not in text
        logging.getLogger("nex.work").error("Another one")
        server.flush()
        server.mail()
        assert inbox.deliveries.empty()  # Within 15 minutes.
        server.next_mail = 0
        server.mail()
        assert "Another one" in inbox.deliveries.get(timeout=10)[0].get_content()
        server.next_mail = 0
        server.mail()
        assert inbox.deliveries.empty()


def test_a_failed_email_is_tried_again(tmp_path):
    answers, calls = ["failed", "sent"], []
    server = Recorder(Errors(tmp_path / "e.db"), lambda rows: calls.append(len(rows)) or answers.pop(0))
    try:
        server.errors.add([entry(1)])
        for _ in range(3):
            server.next_mail = 0
            server.mail()
        assert calls == [1, 1]
    finally:
        server.close()


def test_the_list_can_be_read_on_the_server(tmp_path, capsys, monkeypatch):
    Errors(tmp_path / "errors.db").add([entry(1, reference="abc")])
    monkeypatch.setattr("sys.argv", ["observability", str(tmp_path / "workforce.db")])
    observability.main()
    assert "1x  ValueError in x.py:1 run" in capsys.readouterr().out


def test_the_running_application_records(monkeypatch):
    from fastapi.testclient import TestClient

    with TestClient(main.app):
        fail()
    assert [row["message"] for row in Errors(Path(main.DATABASE).with_name("errors.db")).list()] == ["A task failed"]


def test_only_a_developer_sees_full_texts(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NEX_ENV", "development")
    with recording(tmp_path / "workforce.db"):
        fail()
        logging.getLogger("nex.server").info("request", extra={"fields": {"route": "/x", "status": 200}})
    shown = capsys.readouterr().err
    assert SECRET in shown and "INFO nex.server: request /x 200" in shown


def test_hidden_failures_of_the_worker_are_logged(tmp_path, monkeypatch, caplog):
    from workforce import worker

    def explode(*_):
        raise RuntimeError("x")

    work = worker.WorkflowWorker(main.database, None, None)
    monkeypatch.setattr(worker, "process_knowledge_job", explode)
    monkeypatch.setattr(worker, "Execution", explode)
    work._index_knowledge({})
    work._execute("ann", None)
    assert [record.getMessage() for record in caplog.records] == [
        "The search index could not be updated", "A task of a workflow failed inside the server"]


def test_a_solved_error_is_not_mailed(tmp_path):
    errors = Errors(tmp_path / "e.db")
    errors.add([entry(1)])
    errors.solve("1")
    assert errors.unmailed() == []


def test_an_error_keeps_its_entry_when_lines_move(server):
    for source in ("def run():\n raise ValueError", "def run():\n\n\n raise ValueError"):
        scope = {}
        exec(compile(source, str(observability.CODE / "synthetic.py"), "exec"), scope)
        try:
            scope["run"]()
        except ValueError:
            logging.getLogger("nex.work").exception("Moved")
    row, = listed(server)
    assert row["count"] == 2 and row["place"] == "synthetic.py:4 run"


def test_half_an_answer_is_not_completed_with_an_error_page():
    import asyncio

    sent = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("x")

    async def send(message):
        sent.append(message["type"])

    with pytest.raises(RuntimeError):
        asyncio.run(observability.Requests(app)({"type": "http", "method": "GET"}, None, send))
    assert sent == ["http.response.start"]
