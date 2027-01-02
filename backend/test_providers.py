"""Exercise the real codecs with synthetic HTTPS responses and loopback HTTP."""

import base64
import io
import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

import pytest

import providers


class Response(io.BytesIO):
    status = 200


@pytest.fixture
def transport(monkeypatch):
    providers.reset_health()
    calls = []
    responses = []

    class Connection:
        def __init__(self, host, *args, timeout):
            self.host = host
            self.timeout = timeout

        def request(self, method, path, body=None, headers=None):
            # Retain only header names, never their values.
            calls.append((
                self.host, self.timeout, method, path,
                json.loads(body) if body else None, set(headers or {}),
            ))

        def getresponse(self):
            item = responses.pop(0)
            status, body = item[:2]
            response = Response(body)
            response.status = status
            response.headers = item[2] if len(item) > 2 else {}
            response.getheader = lambda name: response.headers.get(name)
            return response

        def close(self):
            pass

    monkeypatch.setattr(providers.http.client, "HTTPSConnection", Connection)
    for spec in providers.ENDPOINTS.values():
        if spec.key:
            monkeypatch.setenv(spec.key, secrets.token_hex(32))
    monkeypatch.setenv("NEX_AI_PROVIDER", "openai")
    monkeypatch.setenv("NEX_AI_FALLBACKS", "")
    monkeypatch.setenv("NEX_AI_TIMEOUT", "8")
    monkeypatch.setenv("NEX_AI_STREAM", "true")
    return calls, responses


def sse(*items):
    return b"".join(b"data: " + json.dumps(item).encode() + b"\n\n" for item in items)


@pytest.mark.parametrize("name", ["openai", "groq", "gemini", "nim", "openrouter", "mercury", "anthropic"])
def test_provider_streaming_and_accounting(name, transport, monkeypatch):
    calls, responses = transport
    monkeypatch.setenv("NEX_AI_PROVIDER", name)
    monkeypatch.setenv(name.upper() + "_MODEL", "test/model:custom")
    if name == "anthropic":
        body = sse(
            {"type": "message_start", "message": {"usage": {"input_tokens": 10}}},
            {"type": "content_block_delta", "delta": {"text": "First "}},
            {"type": "content_block_delta", "delta": {"text": "second"}},
            {"type": "message_delta", "usage": {"output_tokens": 3}, "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        )
    else:
        body = sse(
            {"choices": [{"delta": {"content": "First "}}]},
            {"choices": [{"delta": {"content": "second"}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 3}},
        ) + b"data: [DONE]\n\n"
    responses.append((200, body))
    chunks, observed = [], []
    result = providers.generate("content", on_delta=chunks.append, observe=observed.append)
    assert result["result"] == "First second" and chunks == ["First ", "second"]
    assert result["input_tokens"] == 10 and result["output_tokens"] == 3 and not result["estimated"]
    assert len(observed) == 1 and "result" not in observed[0]
    host, timeout, method, path, payload, headers = calls[0]
    spec = urlsplit(providers.ENDPOINTS[name].url)
    assert (host, timeout, method, path) == (spec.hostname, 8, "POST", spec.path)
    assert payload["stream"] and payload["model"] == "test/model:custom"
    assert ("x-api-key" if name == "anthropic" else "Authorization") in headers


def test_only_operator_fallback_and_no_partial_splicing(transport, monkeypatch):
    calls, responses = transport
    responses.append((503, b"private diagnostic"))
    with pytest.raises(providers.ProviderError, match="temporary"):
        providers.generate("content")
    with pytest.raises(providers.ProviderError, match="configuration"):
        providers.generate("content", provider="anthropic")
    assert len(calls) == 1
    monkeypatch.setenv("NEX_AI_FALLBACKS", "anthropic,anthropic")
    responses.extend([(401, b"private diagnostic"), (200, b'{"content":[{"type":"text","text":"OK"}]}')])
    seen = []
    output = providers.generate("content", stream=False, observe=seen.append)
    assert output["provider"] == "anthropic" and output["estimated"]
    assert [v["outcome"] for v in seen] == ["authentication", "completed"]
    assert "private diagnostic" not in str(seen)
    responses.append((200, sse({"choices": [{"delta": {"content": "partial"}}]}, {"error": "sensitive"})))
    with pytest.raises(providers.ProviderError, match="provider_error"):
        providers.generate("content", on_delta=lambda text: None)
    assert len(calls) == 4
    monkeypatch.setenv("NEX_AI_FALLBACKS", "unknown")
    with pytest.raises(providers.ProviderError, match="configuration"):
        providers.generate("content")


@pytest.mark.parametrize("body,error", [
    (b"not-json", "invalid_response"),
    (b'{"choices":[{"message":{"content":" "}}]}', "invalid_result"),
    (b'{"choices":[{"message":{"content":"partial"},"finish_reason":"length"}]}', "incomplete"),
    (b'{"choices":[{"message":{"content":"text"}}],"usage":{"prompt_tokens":-4}}', "invalid_usage"),
    (b"X" * (providers.MAX_WIRE + 1), "output_limit"),
])
def test_provider_limits_and_invalid_results(transport, body, error):
    _, responses = transport
    responses.append((200, body))
    with pytest.raises(providers.ProviderError, match=error):
        providers.generate("answer", stream=False)


def test_ollama_loopback_stream(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/api/chat" and not self.headers.get("Authorization")
            assert payload["options"]["num_predict"] == 2048
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"message":{"content":"local "},"done":false}\n')
            self.wfile.write(b'{"message":{"content":"response"},"done":true,"prompt_eval_count":8,"eval_count":3}\n')

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
            monkeypatch.setenv("NEX_AI_FALLBACKS", "")
            monkeypatch.setitem(providers.ENDPOINTS, "ollama", providers.Endpoint(
                f"http://127.0.0.1:{server.server_port}/api/chat", None, "example", "ollama"
            ))
            chunks = []
            data = providers.generate("question", stream=True, on_delta=chunks.append)
            assert data["result"] == "local response" and data["output_tokens"] == 3
            assert chunks == ["local ", "response"]
        finally:
            server.shutdown()
            worker.join(5)


def test_structured_output_tools_and_image_payload(transport):
    calls, responses = transport
    responses.append((200, json.dumps({
        "choices": [{
            "message": {"content": "{\"ok\":true}"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2},
    }).encode()))
    structured = providers.generate("Return JSON", stream=False, response_format="json")
    assert structured["result"] == '{"ok":true}'
    assert calls[-1][4]["response_format"] == {"type": "json_object"}

    responses.append((200, json.dumps({
        "choices": [{
            "message": {
                "content": None,
                "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "lookup", "arguments": "{\"query\":\"x\"}"},
                }],
            },
            "finish_reason": "tool_calls",
        }],
    }).encode()))
    tool = providers.generate("Look up x", stream=False, tools=[{
        "name": "lookup", "description": "Synthetic lookup",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
    }])
    assert tool["result"] == ""
    assert tool["tool_calls"] == [{"id": "call_1", "name": "lookup", "arguments": {"query": "x"}}]
    assert calls[-1][4]["tools"][0]["function"]["name"] == "lookup"

    image = base64.b64encode(b"\x89PNG\r\n\x1a\nsynthetic").decode()
    responses.append((200, b'{"choices":[{"message":{"content":"image received"},"finish_reason":"stop"}]}'))
    vision = providers.generate(
        "Describe this synthetic image", stream=False,
        images=[{"media_type": "image/png", "data_base64": image}],
    )
    assert vision["result"] == "image received"
    content = calls[-1][4]["messages"][0]["content"]
    assert content[1]["image_url"]["url"].endswith(image)


def test_invalid_tools_and_images_are_rejected_before_network(transport):
    calls, _responses = transport
    with pytest.raises(providers.ProviderError, match="invalid_request"):
        providers.generate("x", tools=[{"name": "bad name"}])
    with pytest.raises(providers.ProviderError, match="invalid_request"):
        providers.generate("x", images=[{"media_type": "image/svg+xml", "data_base64": "PHN2Zz4="}])
    assert calls == []


def test_empty_customer_provider_allowlist_does_not_disable_operator_provider(
    transport, monkeypatch,
):
    _calls, responses = transport
    monkeypatch.setenv("NEX_AI_CUSTOMER_PROVIDERS_ENABLED", "false")
    responses.append((200, b'{"choices":[{"message":{"content":"operator provider"}}]}'))
    result = providers.generate(
        "synthetic", stream=False, customer_providers=[],
    )
    assert result["result"] == "operator provider"
    with pytest.raises(providers.ProviderError, match="configuration"):
        providers.generate(
            "synthetic", stream=False, customer_providers=["anthropic"],
        )


def test_retry_after_and_owner_scoped_circuit_breaker(transport, monkeypatch):
    calls, responses = transport
    delays = []
    monkeypatch.setattr(providers.time, "sleep", delays.append)
    responses.extend([
        (429, b"private diagnostic", {"Retry-After": "2"}),
        (200, b'{"choices":[{"message":{"content":"retry ok"},"finish_reason":"stop"}]}'),
    ])
    result = providers.generate(
        "retry", stream=False, retry_budget=1, health_scope="tenant-a",
    )
    assert result["result"] == "retry ok" and delays == [2.0]
    assert "private diagnostic" not in str(result)

    responses.extend([(503, b"private diagnostic")] * 3)
    for _ in range(3):
        with pytest.raises(providers.ProviderError, match="temporary"):
            providers.generate("fail", stream=False, health_scope="tenant-a")
    before = len(calls)
    with pytest.raises(providers.ProviderError, match="circuit_open"):
        providers.generate("skip", stream=False, health_scope="tenant-a")
    assert len(calls) == before
    responses.append((200, b'{"choices":[{"message":{"content":"tenant b"},"finish_reason":"stop"}]}'))
    assert providers.generate("independent", stream=False, health_scope="tenant-b")["result"] == "tenant b"


def test_local_model_discovery_returns_identifiers_only(monkeypatch):
    class Connection:
        def __init__(self, *args, **kwargs):
            self.method = None

        def request(self, method, path, headers=None):
            self.method = (method, path)

        def getresponse(self):
            response = Response(b'{"models":[{"name":"llama3.2:3b"},{"name":"bad model"}]}')
            response.status = 200
            return response

        def close(self):
            pass

    monkeypatch.setattr(providers.http.client, "HTTPConnection", Connection)
    assert providers.discover_models("ollama") == ["llama3.2:3b"]


def test_reports_how_many_attempts_may_have_been_charged(transport, monkeypatch):
    _, responses = transport
    monkeypatch.setattr(providers.time, "sleep", lambda seconds: None)
    good = json.dumps({"choices": [{"message": {"content": "Good"}, "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 1, "completion_tokens": 1}}).encode()

    def attempts(*answers):
        seen = []
        responses[:] = answers
        try:
            providers.generate("p", stream=False, retry_budget=1, observe=seen.append,
                               health_scope=secrets.token_hex(8))
        except providers.ProviderError:
            pass
        return seen[-1]["outcome"], seen[-1].get("uncertain_attempts", 0)

    assert attempts((200, good)) == ("completed", 0)
    assert attempts((503, b"{}"), (200, good)) == ("completed", 0)
    assert attempts((429, b"{}"), (429, b"{}")) == ("rate_limited", 0)
    assert attempts((200, b"not json")) == ("invalid_response", 1)
    connection = providers.http.client.HTTPSConnection
    for error, outcome in ((ConnectionRefusedError, "network"), (TimeoutError, "timeout")):
        # The request never left, or nobody knows what became of it.
        for name, charged in (("request", 0), ("getresponse", 2)):
            def fail(self, *args, **kwargs):
                raise error
            with monkeypatch.context() as broken:
                broken.setattr(connection, name, fail)
                assert attempts() == (outcome, charged)


def answer(content="ok", **usage):
    return 200, json.dumps({
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3, **usage},
    }).encode()


CLAUDE_ANSWER = 200, b'{"content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn"}'


@pytest.mark.parametrize("name,model,limit,effort", [
    ("openai", "gpt-6-luna", "max_completion_tokens", "low"),
    ("openai", "gpt-4o-2024-11-20", "max_completion_tokens", None),
    ("gemini", "gemini-3.8-flash", "max_tokens", "low"),
    ("gemini", "gemini-2.5-flash-lite", "max_tokens", None),
    ("groq", "openai/gpt-oss-120b", "max_tokens", "low"),
    ("openrouter", "openai/gpt-6-luna", "max_tokens", None),
    ("anthropic", "claude-sonnet-5-6", "max_tokens", "low"),
    ("anthropic", "claude-sonnet-4-5", "max_tokens", None),
])
def test_requests_have_the_form_that_current_models_accept(name, model, limit, effort, transport, monkeypatch):
    calls, responses = transport
    monkeypatch.setenv("NEX_AI_PROVIDER", name)
    monkeypatch.setenv(name.upper() + "_MODEL", model)
    responses.append(CLAUDE_ANSWER if name == "anthropic" else answer())
    providers.generate("content", stream=False, token_limit=700)
    payload = calls[0][4]
    assert payload[limit] == 700
    assert len({"max_tokens", "max_completion_tokens"} & set(payload)) == 1
    assert payload.get("reasoning_effort", payload.get("output_config", {}).get("effort")) == effort
    assert not {"temperature", "top_p", "thinking"} & set(payload)


def test_openai_gets_tools_without_thinking_and_the_effort_can_be_raised(transport, monkeypatch):
    calls, responses = transport
    tools = [{"name": "lookup", "description": "x", "parameters": {"type": "object", "properties": {}}}]
    monkeypatch.setenv("NEX_AI_THINKING_EFFORT", "high")
    responses.extend([answer(), answer()])
    providers.generate("content", stream=False, tools=tools)
    providers.generate("content", stream=False)
    assert [call[4]["reasoning_effort"] for call in calls] == ["none", "high"]
    monkeypatch.setenv("NEX_AI_THINKING_EFFORT", "endless")
    with pytest.raises(providers.ProviderError, match="configuration"):
        providers.generate("content", stream=False)


def test_thinking_outside_the_reported_output_is_counted(transport):
    _, responses = transport
    responses.append(answer(total_tokens=513))
    assert providers.generate("content", stream=False)["output_tokens"] == 503
    responses.append(answer(total_tokens=13))
    assert providers.generate("content", stream=False)["output_tokens"] == 3


@pytest.mark.parametrize("status", [404, 410])
def test_a_retired_model_does_not_keep_the_fallback_from_answering(status, transport, monkeypatch):
    _, responses = transport
    monkeypatch.setenv("NEX_AI_FALLBACKS", "anthropic")
    seen = []
    responses.extend([(status, b"{}"), CLAUDE_ANSWER])
    assert providers.generate("content", stream=False, observe=seen.append)["provider"] == "anthropic"
    assert seen[0]["outcome"] == "model_unavailable" and "uncertain_attempts" not in seen[0]


GOOGLE_REFUSAL = """[{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": [
    {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
        {"quotaId": "GenerateRequestsPer%sPerProjectPerModel-FreeTier"}]},
    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "34s"}]}}]"""


@pytest.mark.parametrize("status, body, outcome, requests", [
    (429, GOOGLE_REFUSAL % "Day", "quota_exhausted", 1),
    (429, '{"error": {"code": "insufficient_quota"}}', "quota_exhausted", 1),
    (402, "{}", "quota_exhausted", 1),
    (429, GOOGLE_REFUSAL % "Minute", "rate_limited", 2),
])
def test_a_used_up_limit_is_not_tried_again(status, body, outcome, requests, transport, monkeypatch):
    calls, responses = transport
    monkeypatch.setattr(providers.time, "sleep", lambda seconds: None)
    responses.extend([(status, body.encode())] * 2)
    seen = []
    with pytest.raises(providers.ProviderError, match=outcome):
        providers.generate("content", stream=False, retry_budget=1, observe=seen.append)
    assert len(responses) == 2 - requests and "uncertain_attempts" not in seen[0]


def test_another_provider_answers_when_a_limit_is_used_up(transport, monkeypatch):
    _, responses = transport
    monkeypatch.setenv("NEX_AI_FALLBACKS", "anthropic")
    responses.extend([(429, (GOOGLE_REFUSAL % "Day").encode()), CLAUDE_ANSWER])
    assert providers.generate("content", stream=False)["provider"] == "anthropic"


def test_rate_limits_do_not_close_a_provider(transport):
    calls, responses = transport
    responses.extend([(429, b"{}")] * 4 + [answer("done")])
    for _ in range(4):
        with pytest.raises(providers.ProviderError, match="rate_limited"):
            providers.generate("content", stream=False)
    assert providers.generate("content", stream=False)["result"] == "done"


def test_no_default_model_is_known_to_be_retired():
    retired = {"gpt-4o-mini", "openai/gpt-4o-mini", "gemini-2.5-flash", "llama-3.3-70b-versatile",
               "meta/llama-3.3-70b-instruct", "claude-sonnet-4-6"}
    assert not retired & {spec.model for spec in providers.ENDPOINTS.values()}
