"""Help: customers ask the operator, and nobody else reads along."""

import pytest

import main
from test_identity import auth, client, credentials, login, provision  # noqa: F401 (fixture)
from test_team import Person, execute


@pytest.fixture
def people(client, inbox, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NEX_ALERT_EMAIL", "operator@test.invalid")
    ann, bob, boss = (Person(client, name) for name in ("ann", "bob", "boss"))
    execute("UPDATE customers SET role='platform_admin' WHERE id=?", boss.id)
    boss.session = login(client, boss.body)
    while not inbox.deliveries.empty():
        inbox.deliveries.get()
    return ann, bob, boss


def ask(person, subject="Export", message="It does not work", status=201):
    return person("POST", "/support/requests", {"subject": subject, "message": message}, status)


def test_a_question_is_answered_and_closed(people):
    ann, _, boss = people
    request = ask(ann, " Export ", " It does not work ")
    assert request["subject"] == "Export" and request["status"] == "waiting"
    queue = boss("GET", "/admin/support")
    assert queue["waiting"] == 1 and queue["requests"][0]["email"] == ann.body["email"]
    path = f"/support/requests/{request['id']}"
    boss("POST", f"/admin{path.replace('/requests', '')}/messages", {"message": "Try again"})
    mine, = ann("GET", "/support/requests")["requests"]
    assert mine["status"] == "answered"
    assert [(item["author"], item["body"]) for item in mine["messages"]] == [
        ("customer", "It does not work"), ("operator", "Try again")]
    assert boss("GET", "/admin/support")["waiting"] == 0
    assert ann("POST", path + "/close")["status"] == "closed"
    assert boss("GET", "/admin/support")["requests"] == []
    assert len(boss("GET", "/admin/support?closed=true")["requests"]) == 1
    assert ann("POST", path + "/messages", {"message": "Again"})["status"] == "waiting"
    assert boss("POST", f"/admin/support/{request['id']}/close")["status"] == "closed"
    assert [row[0] for row in execute("SELECT event FROM audit_events WHERE owner_id=? AND event LIKE 'admin.%' ORDER BY id", boss.id)] == [
        "admin.support_answered", "admin.support_closed"]


def test_other_customers_see_and_change_nothing(people):
    ann, bob, boss = people
    request = ask(ann)["id"]
    assert bob("GET", "/support/requests") == {"requests": []}
    bob("POST", f"/support/requests/{request}/messages", {"message": "x"}, 404)
    bob("POST", f"/support/requests/{request}/close", None, 404)
    bob("GET", "/admin/support", None, 403)
    bob("POST", f"/admin/support/{request}/messages", {"message": "x"}, 403)
    bob("POST", f"/admin/support/{request}/close", None, 403)
    execute("UPDATE customers SET role='workspace_admin' WHERE id=?", bob.id)
    bob.session = login(bob.http, bob.body)
    bob("GET", "/admin/support", None, 403)
    assert ann("GET", "/support/requests")["requests"][0]["status"] == "waiting"
    boss("POST", "/admin/support/unknown/messages", {"message": "x"}, 404)


def test_emails_say_that_there_is_news_and_nothing_more(people, inbox):
    ann, bob, boss = people
    request = ask(ann, "Export\r\nBcc: x@test.invalid", "SECRET-QUESTION")
    first, to_operator = inbox.deliveries.get(timeout=5)
    ask(bob)  # The operator already has a reason to look.
    assert inbox.deliveries.empty()
    boss("POST", f"/admin/support/{request['id']}/messages", {"message": "SECRET-ANSWER"})
    second, to_customer = inbox.deliveries.get(timeout=5)
    assert to_operator == ("operator@test.invalid",) and to_customer == (ann.body["email"],)
    assert "/#open=platform" in first.get_content() and "/#open=help" in second.get_content()
    assert "“Export Bcc: x@test.invalid”" in second.get_content()
    for mail in (first, second):
        assert "SECRET" not in mail.as_string() and not mail["Bcc"]
    assert ann.body["email"] not in first.as_string()
    execute("UPDATE customers SET email_verified_at=NULL,verification_required=0 WHERE id=?", ann.id)
    boss("POST", f"/admin/support/{request['id']}/messages", {"message": "More"})
    assert inbox.deliveries.empty()


def test_the_oldest_waiting_request_comes_first(people):
    ann, bob, boss = people
    ids = [ask(person, subject)["id"] for person, subject in ((ann, "1"), (bob, "2"), (ann, "3"))]
    for age, request in zip((10, 30, 20), ids):
        execute("UPDATE support_requests SET updated_at=unixepoch()-? WHERE id=?", age, request)
    boss("POST", f"/admin/support/{ids[1]}/messages", {"message": "x"})
    assert [item["subject"] for item in boss("GET", "/admin/support")["requests"]] == ["3", "1", "2"]


def test_the_amount_is_limited(people):
    ann, _, boss = people
    for number in range(10):
        request = ask(ann, str(number))["id"]
    ask(ann, status=409)
    boss("POST", f"/admin/support/{request}/messages", {"message": "Answers do not count"})
    for _ in range(20):
        ann("POST", f"/support/requests/{request}/messages", {"message": "x"})
    ann("POST", f"/support/requests/{request}/messages", {"message": "x"}, 429)
    ann("POST", f"/support/requests/{request}/close")
    ask(ann, status=429)


@pytest.mark.parametrize("change", [{"subject": " "}, {"message": "\n"}, {"message": "x" * 4001},
                                    {"subject": "x" * 151}, {"message": "a\0b"}, {"status": "closed"}])
def test_bad_input_is_refused(people, change):
    people[0]("POST", "/support/requests", {"subject": "a", "message": "b", **change}, 422)


def test_requests_go_with_the_account(people):
    ann, _, boss = people
    request = ask(ann)["id"]
    execute("UPDATE customers SET is_active=0 WHERE id=?", ann.id)
    boss("POST", f"/admin/customers/{ann.id}/delete",
         {"email": ann.body["email"], "current_password": boss.body["password"]})
    assert execute("SELECT * FROM support_messages") == [] == execute("SELECT * FROM support_requests")
    boss("POST", f"/admin/support/{request}/messages", {"message": "x"}, 404)
