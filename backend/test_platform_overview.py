"""The operator's view: right numbers, signs of misuse, and no content of customers."""

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

import main
import observability
import platform_overview
from test_identity import auth, client, credentials, login, provision  # noqa: F401 (fixture)
from test_team import Person, execute

DAY = 86400


@pytest.fixture
def people(client, inbox):  # noqa: F811
    ann, bob, boss = (Person(client, name) for name in ("ann", "bob", "boss"))
    execute("UPDATE customers SET role='platform_admin' WHERE id=?", boss.id)
    boss.session = login(client, boss.body)
    execute("DELETE FROM api_usage")
    platform_overview._told.clear()
    return ann, bob, boss


def events(owner, name, number, age=0):
    for _ in range(number):
        execute("INSERT INTO security_events(owner_id,event,created_at) VALUES (?,?,unixepoch()-?)", owner, name, age)


def calls(owner, number, age=0, cost=None):
    with main.database().transaction() as conn:
        conn.executemany("""
            INSERT INTO ai_spending(owner_id,member_id,month,kind,cost_micros,platform_micros,settled,created_at)
            VALUES (?,?,strftime('%Y-%m','now'),'work',?,?,1,unixepoch()-?)
        """, [(owner, owner, cost, cost, age)] * number)


def workflow(owner, number, status, age=0):
    execute("""
        INSERT INTO workflows(id,owner_id,objective,status,analysis_json,plan_json,deadline_at,completed_at)
        VALUES (?,?,'SECRET objective',?,'{}','{}',1,unixepoch()-?)
    """, f"WF-{number}", owner, status, age)


def kinds(boss):
    return {(item["kind"], item["email"]): item["count"] for item in boss("GET", "/admin/overview")["unusual"]}


def test_the_numbers_of_a_period(people):
    ann, bob, boss = people
    today = datetime.now(timezone.utc).date()
    for owner, back in ((ann.id, 0), (ann.id, 1), (bob.id, 1), (bob.id, 40)):
        execute("INSERT INTO api_usage(owner_id,day,method,route) VALUES (?,?,'GET','/x')",
                owner, (today - timedelta(days=back)).isoformat())
    for number, (status, age) in enumerate((("completed", 0), ("completed", DAY), ("failed", 0), ("failed", 40 * DAY),
                                            ("cancelled", 0))):
        workflow(ann.id, number, status, age)
    calls(ann.id, 2, cost=1500)
    calls(ann.id, 1)
    calls(ann.id, 1, age=40 * DAY, cost=7)
    execute("UPDATE customers SET created_at=datetime('now','-50 days') WHERE id=?", bob.id)
    execute("INSERT INTO customers(id,email,password_hash,is_active,deleted_at) VALUES ('gone','deleted-gone','',0,1)")
    for outcome, cached, duration in (("completed", 0, 2000), ("completed", 1, 0), ("timeout", 0, 9000)):
        execute("INSERT INTO agent_calls(owner_id,agent,provider,outcome,duration_ms,cache_hit) "
                "VALUES (?,'Writer','openai',?,?,?)", ann.id, outcome, duration, cached)

    data = boss("GET", "/admin/overview?days=30")
    last, before = data["days"][-1], data["days"][-2]
    assert len(data["days"]) == 30 and last["day"] == today.isoformat()
    # The operator's own visit counts too.
    assert (last["active"], before["active"]) == (2, 2)
    assert (last["completed"], before["completed"], last["failed"]) == (1, 1, 1)
    assert (last["ai_calls"], last["cost_micros"], last["registered"]) == (3, 3000, 2)
    totals = data["totals"]
    assert totals == {"active": 3, "registered": 2, "completed": 2, "failed": 1, "ai_calls": 3,
                      "cost_micros": 3000, "without_price": 1}
    assert data["providers"] == [{"provider": "openai", "calls": 3, "failed": 1, "average_ms": 2000}]
    assert data["accounts"] == {"total": 3, "confirmed": 3}
    assert boss("GET", "/admin/overview?days=90")["totals"]["failed"] == 2
    for days in (6, 91, "x"):
        boss("GET", f"/admin/overview?days={days}", None, 422)


@pytest.mark.parametrize("kind,event,limit", [
    ("wrong_passwords", "login.failed", 20), ("wrong_codes", "login.code_failed", 5),
    ("wrong_confirmations", "reauth.failed", 10), ("reused_sign_ins", "refresh.replay", 5),
    ("invitations", "organization_invite.delivery_sent", 20)])
def test_security_events_of_one_account(people, kind, event, limit):
    ann, bob, boss = people
    events(ann.id, event, limit - 1)
    events(ann.id, event, 30, age=DAY + 60)
    events(bob.id, event, 1)
    assert kinds(boss) == {}
    events(ann.id, event, 1)
    assert kinds(boss) == {(kind, ann.body["email"]): limit}


def test_far_more_ai_calls_than_usual(people):
    ann, bob, boss = people
    calls(ann.id, 199)
    assert kinds(boss) == {}
    calls(ann.id, 1)
    calls(bob.id, 200)
    calls(bob.id, 280, age=5 * DAY)  # 20 a day are usual here.
    assert kinds(boss) == {("ai_calls", ann.body["email"]): 200}


def test_many_accounts_and_many_blocked_attempts(people):
    _, _, boss = people
    events(None, "login.throttled", 99)
    with main.database().transaction() as conn:
        conn.executemany("INSERT INTO customers(id,email,password_hash) VALUES (?,?,'x')",
                         [(f"n{number}", f"n{number}@test.invalid") for number in range(26)])
    assert kinds(boss) == {}
    events(None, "login.throttled", 1)
    execute("INSERT INTO customers(id,email,password_hash) VALUES ('m','m@test.invalid','x')")
    assert kinds(boss) == {("new_accounts", None): 30, ("blocked_attempts", None): 100}
    with main.database().transaction() as conn:  # Busy weeks before: 6 a day.
        conn.executemany("INSERT INTO customers(id,email,password_hash,created_at) VALUES (?,?,'x',datetime('now','-3 days'))",
                         [(f"o{number}", f"o{number}@test.invalid") for number in range(84)])
    assert ("new_accounts", None) not in kinds(boss)


def test_the_operator_is_told_once_a_day_without_a_name(people, tmp_path, monkeypatch):
    ann, _, _ = people
    events(ann.id, "login.failed", 20)
    path = tmp_path / "errors.db"
    import logging
    recorder = observability.Recorder(observability.Errors(path))
    logger = logging.getLogger("nex.platform")
    logger.addHandler(recorder)
    try:
        platform_overview.watch(main.database())
        platform_overview.watch(main.database())
        recorder.flush()
        entry, = recorder.errors.list()
        assert entry["count"] == 1 and "many wrong passwords" in entry["message"]
        assert ann.body["email"] not in json.dumps(entry) and ann.id not in json.dumps(entry)
        for key in platform_overview._told:
            platform_overview._told[key] -= DAY
        platform_overview.watch(main.database())
        recorder.flush()
        assert recorder.errors.list()[0]["count"] == 2
    finally:
        logger.removeHandler(recorder)
        recorder.close()
    assert set(platform_overview._ALERTS) == {row[0] for row in platform_overview._ACCOUNT_EVENTS} | {
        "ai_calls", "new_accounts", "blocked_attempts"}


def test_the_worker_looks_for_unusual_use(monkeypatch):
    from threading import Event
    from workforce.worker import WorkflowWorker
    seen = Event()
    monkeypatch.setattr(platform_overview, "watch", lambda db: seen.set())
    main.initialize_storage(main.database())
    worker = WorkflowWorker(main.database, None, lambda *_: False, concurrency=1, max_concurrent_workflows=1)
    worker.start()
    try:
        assert seen.wait(5)
    finally:
        worker.stop()


def test_one_account_shows_states_and_no_content(people):
    ann, _, boss = people
    ann.file("SECRET-name.txt", b"SECRET content")
    project, _ = ann.project("SECRET project")
    workflow(ann.id, 1, "failed")
    execute("INSERT INTO agent_calls(owner_id,agent,provider,outcome,duration_ms) "
            "VALUES (?1,'SECRET agent','openai','invalid_key',1),(?1,'SECRET agent','openai','completed',1)", ann.id)
    calls(ann.id, 1, cost=5000)
    data = boss("GET", f"/admin/customers/{ann.id}")
    assert data["email"] == ann.body["email"] and data["files"] == 2 and data["file_bytes"] == 20
    assert data["workflows"] == {"completed": 1, "failed": 1} and data["ai_spent_micros"] == 5000
    assert [(item["provider"], item["outcome"], item["count"]) for item in data["ai_failures"]] == [("openai", "invalid_key", 1)]
    assert data["events"][0]["event"] == "session.started" and data["last_seen"] and not data["two_step"]
    assert data["ai_limit_micros"] is None and data["plan"] is None
    everything = json.dumps([data, boss("GET", "/admin/overview")])
    assert "SECRET" not in everything and "PRIVATE" not in everything and project not in everything
    boss("GET", "/admin/customers/unknown", None, 404)


def test_accounts_are_found_by_address_or_number(people):
    ann, _, boss = people
    find = lambda text: [item["id"] for item in boss("POST", "/admin/customers/search", {"text": text})["customers"]]  # noqa: E731
    assert find(ann.body["email"].upper()) == [ann.id] == find(f" {ann.id} ")
    assert find("%") == [] and len(find("@")) == 3
    boss("POST", "/admin/customers/search", {"text": " "}, 422)


def test_only_platform_administrators(people):
    ann, bob, _ = people
    for role in ("customer", "workspace_admin"):
        execute("UPDATE customers SET role=? WHERE id=?", role, ann.id)
        ann.session = login(ann.http, ann.body)
        ann("GET", "/admin/overview", None, 403)
        ann("GET", f"/admin/customers/{bob.id}", None, 403)
        ann("POST", "/admin/customers/search", {"text": "bob"}, 403)
