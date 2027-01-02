"""Two-step sign-in, from the setup to the lost phone."""

import json
import re
import sqlite3
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest

import account_data
import main
import two_step
from test_identity import auth, client, credentials, login, provision, refresh  # noqa: F401 (fixture)


@pytest.fixture
def clock(monkeypatch):
    """Only the codes follow this clock. Sessions and limits keep the real time."""
    class Clock:
        now = 1_800_000_000.0

        def time(self):
            return self.now

    clock = Clock()
    monkeypatch.setattr(two_step, "time", clock)
    return clock


@pytest.fixture
def mail(monkeypatch):
    import mailer
    sent = []
    monkeypatch.setattr(mailer, "_send_message", lambda message, to: sent.append((to, message["Subject"])) or "sent")
    return sent


class Person:
    def __init__(self, http, clock, name="member"):
        self.http, self.clock, self.body = http, clock, credentials(name)
        self.id = provision(self.body)
        self.session = login(http, self.body)

    def post(self, path, body=None, status=200, session=None):
        response = self.http.post("/auth/" + path, json=body or {}, headers=auth(session or self.session))
        assert response.status_code == status, response.text
        return response.json()

    def code(self, offset=0):
        return two_step._code(self.secret, int(self.clock.now) // 30 + offset)

    def turn_on(self):
        self.secret = self.post("two-step/start", {"current_password": self.body["password"]})["secret"]
        self.recovery = self.post("two-step/confirm", {"code": self.code()})["recovery_codes"]
        self.clock.now += 30
        return self

    def sign_in(self, code=None, status=200, **change):
        body = {**self.body, **change, **({"code": code} if code is not None else {})}
        response = self.http.post("/auth/login", json=body)
        assert response.status_code == status, response.text
        return response.json()

    def state(self):
        return self.http.get("/auth/two-step", headers=auth(self.session)).json()


@pytest.fixture
def member(client, clock, mail):  # noqa: F811
    return Person(client, clock)


def execute(sql, *values):
    with main.database().transaction() as conn:
        return [tuple(row) for row in conn.execute(sql, values).fetchall()]


def events():
    return [row[0] for row in execute("SELECT event FROM security_events ORDER BY id")]


def test_codes_match_the_published_standard():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # RFC 6238, appendix B, last six digits.
    for moment, code in ((59, "287082"), (1111111109, "081804"), (1111111111, "050471"), (1234567890, "005924"),
                         (2000000000, "279037"), (20000000000, "353130")):
        assert two_step._code(secret, moment // 30) == code


def test_signing_in_needs_both_steps(member, mail):
    assert member.state() == {"enabled": False, "recovery_codes_left": 0}
    member.turn_on()
    assert member.state() == {"enabled": True, "recovery_codes_left": 10}
    assert mail == [("member@test.invalid", "NEX AI: Two-step sign-in is on")]
    assert member.sign_in() == {"status": "code_required"}
    # A wrong password says nothing about the second step, with or without a code.
    for code in (None, member.code()):
        assert member.sign_in(code, 401, password="wrong") == {"detail": "Invalid email or password"}
    assert "access_token" not in member.sign_in("000000" if member.code() != "000000" else "000001", 401)
    session = member.sign_in(member.code())
    assert session["status"] == "authenticated"
    assert member.http.get("/auth/me", headers=auth(session)).status_code == 200
    assert refresh(member.http, session).status_code == 200
    assert "login.code_failed" in events()


def test_an_unfinished_setup_changes_nothing(member):
    setup = member.post("two-step/start", {"current_password": member.body["password"]})
    assert member.sign_in()["status"] == "authenticated"
    assert member.state()["enabled"] is False
    assert setup["address"] == f"otpauth://totp/NEX%20AI%3Amember%40test.invalid?secret={setup['secret']}&issuer=NEX%20AI"
    assert len(setup["picture"]) > 20 and {len(row) for row in setup["picture"]} == {len(setup["picture"])}
    assert set("".join(setup["picture"])) == {"0", "1"}
    again = member.post("two-step/start", {"current_password": member.body["password"]})
    assert again["secret"] != setup["secret"]
    member.secret = setup["secret"]
    member.post("two-step/confirm", {"code": member.code()}, 403)
    member.secret = again["secret"]
    execute("UPDATE two_step_sign_in SET created_at=created_at-?", two_step.SETUP_SECONDS)
    member.post("two-step/confirm", {"code": member.code()}, 403)
    assert member.state()["enabled"] is False
    # Starting again after the time is over gives a full new period.
    member.turn_on()
    assert member.state()["enabled"] is True


def test_setup_needs_the_password_and_cannot_replace_a_working_phone(member):
    member.post("two-step/start", {"current_password": "wrong"}, 403)
    member.turn_on()
    member.post("two-step/start", {"current_password": member.body["password"]}, 409)
    member.post("two-step/confirm", {"code": member.code()}, 403)
    with pytest.raises(sqlite3.IntegrityError):
        execute("UPDATE two_step_sign_in SET secret_ciphertext=x'00',last_step=last_step+1")
    assert member.sign_in(member.code())["status"] == "authenticated"


def test_turning_it_on_ends_the_other_sessions(member):
    other = login(member.http, member.body)
    member.turn_on()
    assert member.http.get("/auth/me", headers=auth(other)).status_code == 401
    assert member.state()["enabled"] is True


def test_a_code_works_once_and_only_around_its_time(member):
    member.turn_on()
    member.clock.now += 300
    for offset in (-2, 2):
        member.sign_in(member.code(offset), 401)
    assert member.sign_in(" " + member.code(-1)[:3] + " " + member.code(-1)[3:])["status"] == "authenticated"
    member.sign_in(member.code(-1), 401)
    assert member.sign_in(member.code(1))["status"] == "authenticated"
    member.sign_in(member.code(), 401)  # Older than the newest accepted code.


def test_the_code_of_the_setup_cannot_be_used_again(member):
    member.turn_on()
    member.clock.now -= 30
    member.sign_in(member.code(), 401)


def test_the_same_code_at_the_same_time_opens_one_session(member):
    member.turn_on()
    code = member.code()
    with ThreadPoolExecutor(3) as pool:
        answers = list(pool.map(lambda _: member.http.post("/auth/login", json={**member.body, "code": code}), range(3)))
    assert sorted(answer.status_code for answer in answers) == [200, 401, 401]


def test_recovery_codes_work_once(member, mail):
    member.turn_on()
    assert len(set(member.recovery)) == 10 and all(re.fullmatch("([a-z2-7]{4}-){3}[a-z2-7]{4}", code)
                                                   for code in member.recovery)
    assert member.sign_in(member.recovery[0].upper().replace("-", " "))["status"] == "authenticated"
    assert mail[-1] == ("member@test.invalid", "NEX AI: A recovery code was used")
    assert events().count("two_step.recovery_code_used") == 1
    member.sign_in(member.recovery[0], 401)
    assert member.state()["recovery_codes_left"] == 9
    body = {"current_password": member.body["password"], "code": member.code()}
    member.post("two-step/recovery-codes", {**body, "code": "000"}, 403)
    fresh = member.post("two-step/recovery-codes", body)["recovery_codes"]
    member.sign_in(member.recovery[1], 401)
    assert member.sign_in(fresh[0])["status"] == "authenticated"


def test_secrets_are_not_readable_in_the_database_or_the_export(member, tmp_path):
    member.turn_on()
    with main.database().transaction() as conn:
        dump = "\n".join(conn.iterdump())
    plain = [code.replace("-", "") for code in member.recovery]
    for secret in (member.secret, *member.recovery, *plain):
        assert secret not in dump and secret.encode().hex() not in dump.lower()
    with zipfile.ZipFile(account_data.export(main.database(), member.id)) as archive:
        assert set(json.loads(archive.read("data/two_step_sign_in.json"))[0]) == {"enabled_at", "last_step", "created_at"}
        assert "data/two_step_recovery_codes.json" not in archive.namelist()


def test_turning_it_off_needs_password_and_code(member, mail):
    member.turn_on()
    password = member.body["password"]
    member.post("two-step/disable", {"current_password": "wrong", "code": member.code()}, 403)
    member.post("two-step/disable", {"current_password": password, "code": "123"}, 403)
    member.post("two-step/disable", {"current_password": password}, 422)
    assert member.state()["enabled"] is True
    member.post("two-step/disable", {"current_password": password, "code": member.code()})
    assert mail[-1][1] == "NEX AI: Two-step sign-in is off"
    assert member.state() == {"enabled": False, "recovery_codes_left": 0}
    assert member.sign_in()["status"] == "authenticated"
    member.post("two-step/disable", {"current_password": password, "code": member.recovery[0]}, 403)


def test_a_recovery_code_also_turns_it_off_and_is_reported(member, mail):
    member.turn_on()
    member.post("two-step/disable", {"current_password": member.body["password"], "code": member.recovery[0]})
    assert {subject for _, subject in mail[-2:]} == {"NEX AI: Two-step sign-in is off", "NEX AI: A recovery code was used"}


def test_a_notice_that_cannot_be_sent_is_recorded(member, monkeypatch):
    import mailer
    member.turn_on()
    assert "two_step.notice_failed" not in events()
    monkeypatch.setattr(mailer, "send_work_update", lambda *_: "failed")
    member.sign_in(member.recovery[0])
    assert events()[-1] == "two_step.notice_failed"


def test_a_new_password_does_not_skip_the_second_step(client, clock, inbox):  # noqa: F811
    from test_identity import link_token
    member = Person(client, clock).turn_on()
    assert client.post("/auth/forgot-password", json={"email": member.body["email"]}).status_code == 202
    member.body["password"] = "a-new-synthetic-password"
    assert client.post("/auth/reset-password", json={
        "token": link_token(inbox, "reset"), "new_password": member.body["password"]}).status_code == 200
    assert member.sign_in() == {"status": "code_required"}
    assert member.sign_in(member.code())["status"] == "authenticated"


def forget_recent_attempts():
    """Five minutes later: only the daily budget of codes still counts."""
    execute("DELETE FROM rate_limit_events WHERE scope NOT LIKE 'auth:code:%'")


def test_guessing_codes_is_stopped(member):
    member.turn_on()
    for _ in range(5):
        member.sign_in("wrong-code", 401)
    member.sign_in(member.code(), 429)
    for _ in range(15):
        forget_recent_attempts()
        member.sign_in("wrong-code", 401)
    forget_recent_attempts()
    execute("UPDATE rate_limit_events SET attempted_at=attempted_at-23*3600")
    member.sign_in(member.code(), 429)
    member.post("two-step/disable", {"current_password": member.body["password"], "code": member.code()}, 429)
    # The guesser knew the password. A new one gives the customer a fresh budget.
    member.body["password"] = "a-new-synthetic-password"
    from auth import hash_password
    execute("UPDATE customers SET password_hash=?", hash_password(member.body["password"]))
    forget_recent_attempts()
    assert member.sign_in(member.code())["status"] == "authenticated"


def test_only_somebody_with_the_password_can_use_up_the_budget(member):
    member.turn_on()
    for _ in range(25):
        member.sign_in("000000", 401, password="wrong")
        execute("DELETE FROM rate_limit_events WHERE scope NOT LIKE 'auth:code:%'")
    assert execute("SELECT 1 FROM rate_limit_events WHERE scope='auth:code:account'") == []
    assert member.sign_in(member.code())["status"] == "authenticated"


def test_ordinary_sign_ins_do_not_use_up_the_budget(member):
    member.turn_on()
    for _ in range(25):
        assert member.sign_in() == {"status": "code_required"}
        assert member.sign_in(member.code())["status"] == "authenticated"
        member.clock.now += 30
        execute("DELETE FROM rate_limit_events WHERE scope='auth:login:ip'")


def test_a_missing_key_keeps_the_door_closed(member, monkeypatch):
    member.turn_on()
    monkeypatch.delenv("NEX_AI_CREDENTIAL_ENCRYPTION_KEY")
    assert "access_token" not in member.sign_in(member.code(), 503)
    assert member.sign_in(member.recovery[0])["status"] == "authenticated"
    other = Person(member.http, member.clock, "other")
    other.post("two-step/start", {"current_password": other.body["password"]}, 503)


def test_codes_of_one_customer_do_not_work_for_another(member):
    member.turn_on()
    other = Person(member.http, member.clock, "other").turn_on()
    member.clock.now += 30
    member.sign_in(other.code(), 401)
    member.sign_in(other.recovery[0], 401)
    assert other.state()["recovery_codes_left"] == 10
    other.post("two-step/disable", {"current_password": other.body["password"], "code": member.recovery[0]}, 403)


def test_the_operator_helps_a_customer_who_lost_the_phone(member, mail):
    member.turn_on()
    operator = Person(member.http, member.clock, "operator")
    path = f"/admin/customers/{member.id}/two-step/disable"

    def ask(person, status, **change):
        response = member.http.post(path, json={"current_password": person.body["password"], **change},
                                    headers=auth(person.session))
        assert response.status_code == status, response.text

    ask(operator, 403)
    execute("UPDATE customers SET role='platform_admin' WHERE id='operator'")
    operator.session = login(member.http, operator.body)
    operator.post("two-step/start", {"current_password": operator.body["password"]})  # Not finished, so not on.
    ask(operator, 403, current_password="wrong")
    listed = {row["id"]: row["two_step"] for row in member.http.get(
        "/admin/customers", headers=auth(operator.session)).json()["customers"]}
    assert listed == {"member": 1, "operator": 0}
    ask(operator, 200)
    assert mail[-1] == ("member@test.invalid", "NEX AI: Two-step sign-in is off")
    assert member.sign_in()["status"] == "authenticated"
    ask(operator, 409)
    assert ("admin.two_step_disabled",) in execute("SELECT event FROM audit_events")


def test_the_server_operator_turns_it_off_offline(member, tmp_path):
    member.turn_on()
    path = main.DATABASE
    with pytest.raises(ValueError, match="Expected an existing"):
        two_step.turn_off_offline(tmp_path / "missing.db", member.id)
    with pytest.raises(RuntimeError, match="already owns"):  # The server is running.
        two_step.turn_off_offline(path, member.id)
    member.http.__exit__(None, None, None)
    with pytest.raises(ValueError, match="not on"):
        two_step.turn_off_offline(path, "somebody")
    two_step.turn_off_offline(path, member.id)
    assert execute("SELECT 1 FROM two_step_sign_in") == execute("SELECT 1 FROM two_step_recovery_codes") == []
    member.http.__enter__()


def test_a_deleted_account_leaves_no_secrets(member):
    member.turn_on()
    member.post("delete", {"current_password": member.body["password"], "email": member.body["email"]})
    assert execute("SELECT 1 FROM two_step_sign_in") == execute("SELECT 1 FROM two_step_recovery_codes") == []


def test_all_routes_need_a_session(client):  # noqa: F811
    assert client.get("/auth/two-step").status_code == 401
    for path in ("start", "confirm", "disable", "recovery-codes"):
        assert client.post("/auth/two-step/" + path, json={}).status_code == 401
