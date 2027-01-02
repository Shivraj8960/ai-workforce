"""Emails about finished work and about work that waits for the customer."""

import json
import smtplib
import threading

import pytest

import mailer
import main
import work_updates
from database.repositories import Customers
from test_automations import DAILY, automate, due, source  # noqa: F401 (fixtures)
from test_computer_work import OBJECTIVE, OPEN, Model, answer, computer, steps  # noqa: F401 (fixture)
from test_connections import HANDOFF, MAIL, call as app_call, certificate, crm, work as app_work, world  # noqa: F401 (fixtures)
from test_workforce import team, wait_for_workflow  # noqa: F401 (fixture)
from workforce import automations, worker
from workforce.automations import Automations


@pytest.fixture
def mail(monkeypatch):
    """Collects what would go to the mail server. `broken` makes that server fail."""
    class Mail(list):
        broken = None

        def texts(self):
            return [message.get_content() for message, _ in self]

        def subjects(self):
            return [message["Subject"] for message, _ in self]

    box = Mail()

    def send(message, recipient):
        if box.broken:
            raise box.broken
        box.append((message, recipient))
        return "sent"

    monkeypatch.setattr(mailer, "_send_message", send)
    monkeypatch.setenv("NEX_SMTP_HOST", "smtp.test.invalid")
    monkeypatch.setenv("NEX_SMTP_FROM", "nex@test.invalid")
    monkeypatch.setenv("NEX_PUBLIC_ORIGIN", "https://nex.example.com")
    return box


@pytest.fixture
def work(team, mail):  # noqa: F811
    """A workspace whose own worker is stopped, so that only the test sends."""
    main._workflow_worker.stop()
    execute("UPDATE customers SET email_verified_at=unixepoch()")
    return team


def execute(sql, *values):
    with main.database().transaction() as conn:
        return conn.execute(sql, values).fetchall()


def workflow(name="1", status="completed", title="Write a market report", owner="a"):
    key = "WF-" + name.rjust(32, "0")
    execute("""
        INSERT INTO workflows(id,owner_id,objective,status,analysis_json,plan_json,deadline_at)
        VALUES (?,?,?,?,'{}','{}',unixepoch()+9999)
    """, key, owner, title, status)
    return key


def add(subject, kind="workflow", owner="a", **options):
    with main.database().transaction() as conn:
        work_updates.add(conn, owner, kind, subject, **options)


def send():
    work_updates.deliver(main.database())


def states():
    return [row["state"] for row in execute("SELECT state FROM email_updates ORDER BY id")]


def pass_time(seconds):
    execute("UPDATE email_updates SET due_at=due_at-?,sent_at=sent_at-?,created_at=created_at-?", *[seconds] * 3)


def test_finished_and_failed_work_is_reported_once(work, mail):
    add(workflow())
    send()
    send()
    [(message, recipient)] = mail
    assert recipient == message["To"] == "a@test.invalid"
    assert message["Subject"] == "Finished: Write a market report"
    assert message["Auto-Submitted"] == "auto-generated"
    text = message.get_content()
    assert "https://nex.example.com/#open=work" in text and "under Account" in text
    pass_time(600)
    add(workflow("2", "failed", "Plan the launch"))
    send()
    assert mail.subjects()[1:] == ["Not finished: Plan the launch"]
    assert states() == ["sent", "sent"]


def test_only_a_verified_active_customer_who_wants_it_gets_email(work, mail):
    done = workflow()
    for change, back in (
        ("UPDATE customers SET email_verified_at=NULL WHERE id='a'",
         "UPDATE customers SET email_verified_at=1 WHERE id='a'"),
        ("UPDATE customers SET is_active=0 WHERE id='a'", "UPDATE customers SET is_active=1 WHERE id='a'"),
        ("INSERT INTO email_settings(owner_id,work_updates) VALUES ('a',0)", "DELETE FROM email_settings"),
    ):
        execute(change)
        add(done)
        assert states() == [], change
        execute(back)
        # A change after the work was finished counts as well.
        add(done)
        execute(change)
        send()
        assert mail == [] and states() == [], change
        execute(back)
    add(done)
    send()
    assert len(mail) == 1


def test_without_a_mail_server_nothing_is_kept(work, mail, monkeypatch):
    monkeypatch.delenv("NEX_SMTP_HOST")
    add(workflow())
    assert states() == []
    assert work.get("/auth/emails") == {"work_updates": True, "available": False}


def test_the_customer_turns_the_emails_off(work, mail):
    assert work.get("/auth/emails") == {"work_updates": True, "available": True}
    saved = work("/auth/emails", {"work_updates": False}, method="PUT")
    assert saved == {"work_updates": False, "available": True}
    assert work.get("/auth/emails") == saved
    assert work.get("/auth/emails", owner="b")["work_updates"] is True
    for body in ({}, {"work_updates": None}, {"work_updates": "no"}, {"work_updates": True, "owner_id": "b"}):
        work("/auth/emails", body, method="PUT", status=422)
    assert work("/auth/emails", {"work_updates": True}, method="PUT")["work_updates"] is True
    execute("UPDATE customers SET email_verified_at=NULL WHERE id='a'")
    assert work.get("/auth/emails")["available"] is False
    assert work.client.get("/auth/emails").status_code == 401


def test_several_updates_share_one_email(work, mail):
    for name, status in (("1", "completed"), ("2", "failed")):
        add(workflow(name, status, "Report " + name))
    add(workflow("3", owner="b", title="Someone else's secret"), owner="b")
    send()
    assert {recipient for _, recipient in mail} == {"a@test.invalid", "b@test.invalid"}
    [(message, _)] = [item for item in mail if item[1] == "a@test.invalid"]
    assert message["Subject"] == "NEX AI: 2 updates on your work"
    text = message.get_content()
    assert "Finished: Report 1" in text and "Not finished: Report 2" in text and "secret" not in text


def test_emails_keep_a_distance_and_a_daily_maximum(work, mail):
    add(workflow("1"))
    send()
    add(workflow("2"))
    add(workflow("3"))
    send()
    assert len(mail) == 1
    pass_time(work_updates.DISTANCE)
    send()
    assert len(mail) == 2 and "2 updates" in mail.subjects()[1]
    for number in range(work_updates.DAILY - 2):
        pass_time(work_updates.DISTANCE)
        add(workflow(str(100 + number)))
        send()
    assert len(mail) == work_updates.DAILY
    pass_time(work_updates.DISTANCE)
    add(workflow("9", title="Held back"))
    send()
    assert len(mail) == work_updates.DAILY
    pass_time(86400)
    send()
    assert mail.subjects()[-1] == "Finished: Held back"


def test_work_that_goes_on_again_is_not_reported(work, mail):
    for name, status in enumerate(("queued", "running", "approved", "paused", "cancelled", "stopped", "draft")):
        add(workflow(str(name), status))
    add("WF-" + "f" * 32)
    add("WF-" + "e" * 32, kind="task")
    add("AUT-" + "e" * 32, kind="automation")
    send()
    assert mail == [] and states() == []


def test_a_broken_mail_server_is_tried_again_and_then_given_up(work, mail):
    add(workflow())
    mail.broken = smtplib.SMTPServerDisconnected("secret server answer")
    for delay in work_updates.RETRIES:
        send()
        assert states() == ["waiting"]
        pass_time(delay - 30)
        send()  # Too early.
        assert states() == ["waiting"]
        pass_time(30)
    attempts = execute("SELECT attempts FROM email_updates")[0][0]
    assert attempts == len(work_updates.RETRIES)
    send()
    assert states() == ["failed"]
    assert [row[0] for row in execute("SELECT event FROM security_events WHERE event LIKE 'work_update.%'")] == [
        "work_update.delivery_failed"]
    mail.broken = None
    pass_time(86400)
    send()
    assert mail == []


def test_recovery_after_a_failure_sends_once(work, mail):
    add(workflow())
    mail.broken = ConnectionRefusedError()
    send()
    mail.broken = None
    pass_time(work_updates.RETRIES[0])
    send()
    send()
    assert len(mail) == 1 and states() == ["sent"]


def test_news_during_a_failed_attempt_is_not_lost(work, mail, monkeypatch):
    done = workflow()
    add(done)

    def fail(message, recipient):
        add(done)
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(mailer, "_send_message", fail)
        send()
    assert states() == ["waiting"]
    pass_time(work_updates.RETRIES[0])
    send()
    assert len(mail) == 1


def test_an_interrupted_attempt_is_repeated_later(work, mail, monkeypatch):
    add(workflow())

    def crash(message, recipient):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(mailer, "_send_message", crash)
        with pytest.raises(KeyboardInterrupt):
            send()
    send()
    assert mail == [] and states() == ["sending"]
    pass_time(work_updates.LEASE)
    send()
    assert len(mail) == 1 and states() == ["sent"]


def test_two_senders_do_not_send_twice(work, mail, monkeypatch):
    add(workflow())
    entered, release = threading.Event(), threading.Event()
    original = mailer._send_message

    def slow(message, recipient):
        entered.set()
        assert release.wait(5)
        return original(message, recipient)

    monkeypatch.setattr(mailer, "_send_message", slow)
    first = threading.Thread(target=send)
    first.start()
    assert entered.wait(5)
    send()
    release.set()
    first.join(5)
    assert len(mail) == 1


def test_a_title_cannot_change_the_email(work, mail):
    add(workflow(title="Report\r\nBcc: thief@test.invalid\n\nhidden \x07 text " + "x" * 300))
    send()
    [(message, recipient)] = mail
    assert recipient == "a@test.invalid" and message["Bcc"] is None
    assert message["Subject"].startswith("Finished: Report Bcc: thief@test.invalid hidden text")
    assert len(message["Subject"]) < 130
    assert max(map(len, message.get_content().splitlines())) < 200


def test_a_plan_of_an_automation_waits_for_approval(work, mail, automate):  # noqa: F811
    main._workflow_worker.start()
    created = automate(mode="ask", schedule=DAILY)["automation"]
    main._workflow_worker.stop()
    execute("DELETE FROM email_updates")
    mail.clear()
    due(created)
    automations.tick(main.database())
    send()
    assert mail.subjects() == ["Waits for you: Write a concise weekly summary for the sales team"]
    text = mail.texts()[0]
    assert "“Weekly”" in text and "#open=approvals" in text


def test_real_work_reports_its_end_and_a_paused_automation(work, mail, source, automate):  # noqa: F811
    main._workflow_worker.start()
    created = automate()
    [row] = execute("SELECT kind FROM email_updates")
    assert row["kind"] == "workflow"
    main._workflow_worker.stop()
    send()
    execute("DELETE FROM email_updates")
    mail.clear()
    automation = created["automation"]["id"]
    with main.database().transaction() as conn:
        Automations(conn, "a").pause(automation)
    send()
    assert mail == []
    with main.database().transaction() as conn:
        Automations(conn, "a").pause(automation, "Paused because 3 runs in a row failed.")
        Automations(conn, "a").pause(automation)
    send()
    assert mail == [], "the customer has seen it and paused it too"
    with main.database().transaction() as conn:
        Automations(conn, "a").pause(automation, "Paused because 3 runs in a row failed.")
    send()
    assert mail.subjects() == ["Paused: Weekly"]
    assert "3 runs in a row failed" in mail.texts()[0] and "#open=automations" in mail.texts()[0]


def test_work_past_its_deadline_is_reported(work, mail):
    late = workflow(status="running")
    execute("UPDATE workflows SET deadline_at=unixepoch()-1 WHERE id=?", late)
    worker.claim_next(main.database())
    send()
    assert mail.subjects() == ["Not finished: Write a market report"]


@pytest.mark.parametrize("seconds,sent", [(work_updates.LONG_TASK + 1, 1), (5, 0)])
def test_a_single_task_is_reported_only_when_it_took_long(work, mail, monkeypatch, seconds, sent):
    import providers

    def generate(prompt, **options):
        execute("UPDATE tasks SET started_at=started_at-?", seconds)
        return {"result": "A finished answer.", "provider": "ollama", "model": "m", "tool_calls": [],
                "input_tokens": 5, "output_tokens": 5, "estimated": False}

    monkeypatch.setattr(providers, "generate", generate)
    work.run(work.job("Write a short note", assigned_to="Writer"))
    send()
    assert mail.subjects() == ["Finished: Write a short note"] * sent


def test_the_worker_sends(team, mail):  # noqa: F811
    import time
    execute("UPDATE customers SET email_verified_at=unixepoch()")
    add(workflow())
    deadline = time.monotonic() + 15
    while not mail and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(mail) == 1


def test_a_deleted_account_gets_nothing_and_an_export_has_the_setting(work, mail):
    import zipfile
    import account_data
    work("/auth/emails", {"work_updates": True}, method="PUT")
    add(workflow())
    with zipfile.ZipFile(account_data.export(main.database(), "a")) as archive:
        assert json.loads(archive.read("data/email_settings.json"))[0]["work_updates"] == 1
        assert "data/email_updates.json" not in archive.namelist()
    account_data.delete(main.database(), "a", "a@test.invalid", lambda conn, account: None)
    send()
    assert mail == [] and execute("SELECT 1 FROM email_updates UNION SELECT 1 FROM email_settings") == []


def test_a_real_mail_server_gets_the_email(inbox):
    db = main.database()
    main.init_db()
    with db.transaction() as conn:
        Customers(conn).create("a", "a@test.invalid", "unused")
        conn.execute("UPDATE customers SET email_verified_at=1")
    add(workflow(title="Überblick für हिन्दी 🚀"))
    send()
    message, recipients = inbox.deliveries.get(timeout=5)
    assert recipients == ("a@test.invalid",)
    assert message["Subject"] == "Finished: Überblick für हिन्दी 🚀"
    assert "Überblick für हिन्दी 🚀" in message.get_content()
    inbox.smtp_handler.reject_delivery = True
    pass_time(600)
    add(workflow("2"))
    send()
    assert states() == ["sent", "waiting"]


def test_steps_on_a_computer_are_reported_when_nobody_decides(team, mail, computer):  # noqa: F811
    execute("UPDATE customers SET email_verified_at=unixepoch()")
    computer.begin(Model(steps(OPEN), answer()))
    item = computer.waiting()
    main._workflow_worker.stop()
    send()
    assert mail == [] and states() == ["waiting"]
    pass_time(work_updates.PATIENCE)
    execute("""
        INSERT INTO computer_proposals(id,owner_id,workflow_id,task_id,device_record_id,round,goal,steps_json,digest,status)
        SELECT 'CMP-'||?,owner_id,workflow_id,task_id,device_record_id,99,goal,steps_json,digest,'completed'
        FROM computer_proposals
    """, "0" * 32)
    send()
    assert mail.subjects() == [f"Waits for you: {OBJECTIVE}"[:len(mail.subjects()[0])]]
    text = mail.texts()[0]
    assert "1 list of steps for your computer" in text and "#open=approvals" in text
    assert "shop.example.com" not in text, "the email says nothing about the content of the work"
    pass_time(600)
    add(item["workflow_id"])
    computer.decide(item)
    send()
    assert len(mail) == 1 and states() == ["sent"]


def test_work_that_fails_is_reported(team, mail, source):  # noqa: F811
    execute("UPDATE customers SET email_verified_at=unixepoch()")
    source.broken = True
    key = source(finish=False)
    team(f"/workflows/{key}/approve")
    team(f"/workflows/{key}/start")
    wait_for_workflow(team, key, "failed", timeout=25)
    main._workflow_worker.stop()
    send()
    [subject] = mail.subjects()
    assert subject.startswith("Not finished: ")


def test_finished_work_with_open_requests_to_an_app_says_so(team, mail, crm, app_work, monkeypatch):  # noqa: F811
    execute("UPDATE customers SET email_verified_at=unixepoch()")
    delays, original = [], work_updates.add

    def record(*args, delay=0):
        delays.append(delay)
        original(*args, delay=delay)

    monkeypatch.setattr(work_updates, "add", record)
    crm()
    app_work([app_call("send_email", MAIL), "Waits." + HANDOFF])
    assert delays == [work_updates.PATIENCE, 0], "other tasks may still run long after the request"
    main._workflow_worker.stop()
    if not mail:
        send()
    [text] = mail.texts()
    assert mail.subjects()[0].startswith("Finished: ")
    assert "1 request to a connected app" in text and "#open=approvals" in text
    assert MAIL["to"] not in text
    pass_time(600)
    subject = execute("SELECT id FROM workflows")[0]["id"]
    execute("UPDATE workflows SET status='running'")
    add(subject)
    send()
    assert mail.subjects()[1].startswith("Waits for you: ")
    pass_time(600)
    execute("UPDATE app_actions SET expires_at=1")
    add(subject)
    send()
    assert len(mail) == 2
