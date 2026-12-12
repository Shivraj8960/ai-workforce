"""Exercise the real codecs with synthetic HTTPS responses and loopback HTTP."""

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
    calls = []
    responses = []

    class Connection:
        def __init__(self, host, *, timeout):
            self.host = host
            self.timeout = timeout

        def request(self, method, path, body, headers):
            # Retain only header names, never their values.
            calls.append((self.host, self.timeout, method, path, json.loads(body), set(headers)))

        def getresponse(self):
            status, body = responses.pop(0)
            response = Response(body)
            response.status = status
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
