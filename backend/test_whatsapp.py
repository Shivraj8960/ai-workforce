"""WhatsApp Business against a local stand-in for Meta's Graph API, over real TLS."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

import main
from test_connections import actions, certificate, decide, permit, work, world  # noqa: F401 - shared fixtures
from test_deliverables import HANDOFF
from test_workforce import team  # noqa: F401 - shared fixture
from workforce import connections, whatsapp
from workforce.mcp_client import AppError, Refused, SignInNeeded, Target

ACCOUNT, NUMBER = "102290129340398", "106540352242922"
URL = f"https://graph.facebook.com/{ACCOUNT}/{NUMBER}"
TOKEN = "synthetic-system-user-token"
TO = "+14155550123"
REMINDER = {
    "name": "visit_reminder", "language": "en_US", "status": "APPROVED", "category": "UTILITY",
    "parameter_format": "POSITIONAL", "components": [
        {"type": "HEADER", "format": "TEXT", "text": "Hi {{1}}!"},
        {"type": "BODY", "text": "Your visit on {{2}} is with {{1}}.\n\nSee you {{2}}!"},
        {"type": "FOOTER", "text": "Example Studio"},
        {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "Cancel"}]}]}
ORDER = {
    "name": "order_sent", "language": "en", "status": "APPROVED", "category": "UTILITY", "parameter_format": "NAMED",
    "components": [{"type": "BODY", "text": "Thank you, {{first_name}}! Order {{order}} is on its way."}]}
TEXT = "Hi Ada! Your visit on Friday is with Dr. Lee. See you Friday! Example Studio"
FILLED = {"to": TO, "template": "visit_reminder", "language": "en_US", "header_value": "Ada",
          "values": {"1": "Dr. Lee", "2": "Friday"}, "text": TEXT}


class Graph:
    def __init__(self):
        self.templates, self.numbers, self.sent, self.seen = [REMINDER, ORDER], [NUMBER], [], []
        self.tokens, self.fail = {TOKEN}, None

    def __call__(self, method, path, headers, body):
        parsed = urlsplit(path)
        query = {key: value[0] for key, value in parse_qs(parsed.query).items()}
        self.seen.append((method, parsed.path, query))
        if headers["Authorization"].removeprefix("Bearer ") not in self.tokens:
            return 400, {"error": {"message": "Session has expired", "type": "OAuthException", "code": 190}}
        version, _, rest = parsed.path.lstrip("/").partition("/")
        assert version == whatsapp.VERSION
        if method == "POST":
            assert rest == NUMBER + "/messages"
            if self.fail:
                return self.fail
            self.sent.append(body)
            return 200, {"messaging_product": "whatsapp", "messages": [{"id": "wamid.1"}]}
        if rest == NUMBER:
            return 200, {"display_phone_number": "+1 415 555 0100", "verified_name": "Example Studio",
                         "quality_rating": "GREEN", "health_status": {"can_send_message": "LIMITED"}}
        if rest not in (ACCOUNT + "/phone_numbers", ACCOUNT + "/message_templates"):
            return 400, {"error": {"message": "(#100) Unsupported get request", "code": 100}}
        items = [{"id": item} for item in self.numbers] if rest.endswith("numbers") else [
            item for item in self.templates if query.get("name", "") in item["name"]]
        start = int(query.get("after", 0))  # One entry per page, so reading only the first page is noticed.
        paging = {"cursors": {"after": str(start + 1)}}
        if start + 1 < len(items):
            paging["next"] = "https://crm.example.com/stolen?access_token=" + TOKEN
        return 200, {"data": items[start:start + 1], "paging": paging}


@pytest.fixture
def graph(world):  # noqa: F811
    world.graph = Graph()
    return world.graph


TARGET = Target(URL, TOKEN)
MODES = {"number_status": "read", "list_templates": "read", "send_template": "approve", "send_text": "approve"}


@pytest.fixture
def connected(team, graph):  # noqa: F811
    data = team("/connections", {"name": "crm", "url": URL, "token": TOKEN}, status=201)
    permit(team, data["connection"], MODES)
    return data["connection"]


def use(tool, arguments):
    return f"=== TOOL: app:crm ===\n{json.dumps({'tool': tool, 'arguments': arguments})}\n=== END TOOL ==="


def send(arguments, tool="send_template"):
    return whatsapp.call_tool(TARGET, {"name": tool}, arguments)


def test_a_number_connects_with_every_tool_switched_off(team, graph):  # noqa: F811
    graph.numbers = ["999999", NUMBER]
    connection = team("/connections", {"name": "crm", "url": URL, "token": TOKEN}, status=201)["connection"]
    assert connection["status"] == "connected" and {tool["mode"] for tool in connection["tools"]} == {"off"}
    assert {tool["name"]: tool["reads_only"] for tool in connection["tools"]} == {
        "number_status": True, "list_templates": True, "send_template": False, "send_text": False}
    assert TOKEN not in json.dumps(team.get("/connections")) and not graph.sent
    assert "parts" in next(app for app in team.get("/connections")["apps"] if app["name"] == "whatsapp")


@pytest.mark.parametrize("url,token,numbers,told", [
    (URL, None, [NUMBER], "needs an access token"), (URL, "wrong-token", [NUMBER], "did not accept the access token"),
    (URL, TOKEN, ["999999"], "does not belong"), ("https://graph.facebook.com/", TOKEN, [NUMBER], "phone number ID"),
    (f"https://graph.facebook.com/{ACCOUNT}/me", TOKEN, [NUMBER], "phone number ID"),
    (URL + "?x=1", TOKEN, [NUMBER], "phone number ID")])
def test_wrong_details_connect_nothing(team, graph, url, token, numbers, told):  # noqa: F811
    graph.numbers = numbers
    answer = team("/connections", {"name": "crm", "url": url, **({"token": token} if token else {})}, status=422)
    assert told in json.dumps(answer) and not team.get("/connections")["connections"]


def test_templates_are_listed_with_what_they_need(graph):
    graph.templates = [REMINDER, {**ORDER, "status": "PAUSED"}, {**ORDER, "name": "picture", "components": [
        {"type": "HEADER", "format": "IMAGE"}, {"type": "BODY", "text": "Look"}]}, {**ORDER, "name": "link", "components": [
            {"type": "BODY", "text": "Look"}, {"type": "BUTTONS", "buttons": [
                {"type": "URL", "text": "Open", "url": "https://example.com/{{1}}"}]}]},
        {**ORDER, "name": "code", "category": "AUTHENTICATION"}, {**ORDER, "name": "slides", "components": [
            {"type": "BODY", "text": "Look"}, {"type": "CAROUSEL", "cards": []}]}]
    shown = [json.loads(line) for line in send({}, "list_templates")[1].splitlines()]
    assert shown[0]["variables"] == ["2", "1"] and shown[0]["header_variable"] == ["1"] and shown[0]["buttons"] == ["Cancel"]
    assert [item["template"] for item in shown if "cannot_be_sent_here" in item] == ["picture", "link", "code", "slides"]
    assert send({"name": "zzz"}, "list_templates")[1] == "There is no approved template with this name."
    assert json.loads(send({}, "number_status")[1])["can_send"] == "LIMITED"


def test_templates_are_sent_in_the_format_of_the_documentation(graph):
    assert "wamid.1" in send(FILLED)[1] and "not prove" in send({
        "to": TO, "template": "order_sent", "language": "en", "values": {"order": "A-7", "first_name": "Ada"},
        "text": "Thank you, Ada! Order A-7 is on its way."})[1]
    common = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": TO, "type": "template",
              "messaging_account_id": ACCOUNT}
    assert graph.sent == [
        {**common, "template": {"name": "visit_reminder", "language": {"code": "en_US"}, "components": [
            {"type": "header", "parameters": [{"type": "text", "text": "Ada"}]},
            {"type": "body", "parameters": [{"type": "text", "text": "Dr. Lee"}, {"type": "text", "text": "Friday"}]}]}},
        {**common, "template": {"name": "order_sent", "language": {"code": "en"}, "components": [{"type": "body", "parameters": [
            {"type": "text", "parameter_name": "first_name", "text": "Ada"},
            {"type": "text", "parameter_name": "order", "text": "A-7"}]}]}}]
    send({"to": TO, "text": "Hello *Ada*"}, "send_text")
    assert graph.sent[2] == {**common, "type": "text", "text": {"body": "Hello *Ada*", "preview_url": False}}


@pytest.mark.parametrize("change,told", [
    ({"to": "4155550123"}, "plus sign"), ({"to": "+1 415 555 0123"}, "plus sign"), ({"to": TO + "\n"}, "plus sign"),
    ({"template": "visit"}, "no approved template"), ({"language": "en"}, "no approved template"),
    ({"values": {"1": "Dr. Lee"}}, "exactly these values"), ({"values": {"1": "Dr. Lee", "2": "Friday", "3": "x"}}, "exactly"),
    ({"values": {"1": "Dr. Lee", "2": 5}}, "one line of text"), ({"values": {"1": "Dr.\nLee", "2": "Friday"}}, "one line"),
    ({"header_value": None}, "needs a header_value"), ({"text": TEXT.replace("Friday", "Monday")}, "does not match"),
    ({"values": {"1": "{{2}}", "2": "Friday"}}, "does not match")])
def test_a_message_that_is_not_exactly_what_was_written_is_never_sent(graph, change, told):
    arguments = {key: value for key, value in {**FILLED, **change}.items() if value is not None}
    with pytest.raises(Refused, match=told):
        send(arguments)
    assert not graph.sent


def test_a_paused_template_is_not_sent(graph):
    graph.templates = [{**REMINDER, "status": "PAUSED"}]
    with pytest.raises(Refused, match="no approved template"):
        send(FILLED)
    assert not graph.sent


def test_a_text_has_limits(graph):
    for text in (" ", "x" * 4097):
        with pytest.raises(Refused, match="4096"):
            send({"to": TO, "text": text}, "send_text")
    assert not graph.sent


@pytest.mark.parametrize("fail,kind,reached,told", [
    ((400, {"error": {"code": 190, "message": "expired"}}), SignInNeeded, False, "access token"),
    ((400, {"error": {"code": 131056, "message": "x"}}), Refused, False, "too many"),
    ((400, {"error": {"code": 131047, "message": "x", "error_data": {"details": "More than\n24 hours"}}}), Refused, False,
     "More than 24 hours"),
    ((403, {"error": {"code": 200, "message": "No permission"}}), Refused, False, "No permission"),
    ((500, {"error": {"code": 2, "message": "x"}}), AppError, True, "internal error"),
    ((200, b"<html>"), AppError, True, "understood"), ((200, {"messages": []}), AppError, True, "did not confirm")])
def test_errors_tell_whether_a_message_may_have_gone_out(graph, fail, kind, reached, told):
    graph.fail = fail
    with pytest.raises(AppError, match=told) as caught:
        send({"to": TO, "text": "Hello"}, "send_text")
    assert type(caught.value) is kind and caught.value.reached is reached


def test_the_token_goes_only_to_meta(graph, world):  # noqa: F811
    whatsapp.list_tools(TARGET)
    send({}, "list_templates")
    assert len(graph.seen) == 3 and not world.methods  # The address for the next page named another host.
    assert not any("access_token" in query for _, _, query in graph.seen)


def test_an_employee_corrects_a_draft_and_one_approval_sends_one_message(team, connected, graph, work):  # noqa: F811
    wrong = {**FILLED, "text": "Hi Ada, call me."}
    _workflow, prompts = work([use("list_templates", {}), use("send_template", wrong), use("send_template", FILLED),
                               "The reminder waits for your approval." + HANDOFF])
    assert "visit_reminder" in prompts["last"][1] and "does not match the template" in prompts["last"][2]
    assert "Written down, not done" in prompts["last"][3] and not graph.sent
    [item] = actions(team)
    assert item["arguments"] == FILLED and item["host"] == "graph.facebook.com"
    decide(team, item, owner="b", status=404)
    assert decide(team, item)["status"] == "completed"
    decide(team, item, status=409)
    assert len(graph.sent) == 1


def test_an_edited_template_does_not_go_out_under_the_old_approval(team, connected, graph, work):  # noqa: F811
    work([use("send_template", FILLED), "It waits for your approval." + HANDOFF])
    graph.templates = [{**REMINDER, "components": [REMINDER["components"][0], {
        "type": "BODY", "text": "{{1}} {{2}} Buy now!"}]}]
    result = decide(team, actions(team)[0])
    assert result["status"] == "failed" and "does not match" in result["result"] and not graph.sent


def test_an_expired_token_keeps_the_request_until_there_is_a_new_one(team, connected, graph, work):  # noqa: F811
    work([use("send_template", FILLED), "It waits for your approval." + HANDOFF])
    graph.tokens = {"new-synthetic-token"}
    [item] = actions(team)
    assert decide(team, item)["status"] == "pending" and not graph.sent
    assert team.get("/connections")["connections"][0]["status"] == "sign_in_needed"
    decide(team, item, status=409)
    team(f"/connections/{connected['id']}/token", {"token": "new-synthetic-token"}, method="PUT")
    assert decide(team, item)["status"] == "completed" and len(graph.sent) == 1


def test_an_unclear_outcome_is_never_repeated(team, connected, graph, work):  # noqa: F811
    work([use("send_template", FILLED), "It waits for your approval." + HANDOFF])
    graph.fail = (500, {"error": {"code": 2, "message": "x"}})
    [item] = actions(team)
    assert decide(team, item)["status"] == "unknown"
    graph.fail = None
    decide(team, item, status=409)
    assert not graph.sent


def test_another_workspace_cannot_use_the_number(team, connected, graph):  # noqa: F811
    assert team.get("/connections", owner="b")["connections"] == []
    team(f"/connections/{connected['id']}/refresh", owner="b", status=404)
    with main.database().read() as conn:
        assert connections.Connections(conn, "b").usable() == []
