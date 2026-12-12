"""Bounded model clients. Endpoints and credential names are server-owned."""

import http.client
import json
import os
import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Endpoint:
    url: str
    key: str | None
    model: str
    protocol: str = "chat"


ENDPOINTS = {
    "mercury": Endpoint("https://api.inceptionlabs.ai/v1/chat/completions", "INCEPTION_API_KEY", "mercury-2"),
    "gemini": Endpoint("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                       "GEMINI_API_KEY", "gemini-2.5-flash"),
    "openai": Endpoint("https://api.openai.com/v1/chat/completions", "OPENAI_API_KEY", "gpt-4o-mini"),
    "anthropic": Endpoint("https://api.anthropic.com/v1/messages", "ANTHROPIC_API_KEY",
                          "claude-sonnet-4-6", "anthropic"),
    "groq": Endpoint("https://api.groq.com/openai/v1/chat/completions",
                     "GROQ_API_KEY", "llama-3.3-70b-versatile"),
    "nim": Endpoint("https://integrate.api.nvidia.com/v1/chat/completions",
                    "NVIDIA_API_KEY", "meta/llama-3.3-70b-instruct"),
    "openrouter": Endpoint("https://openrouter.ai/api/v1/chat/completions",
                           "OPENROUTER_API_KEY", "openai/gpt-4o-mini"),
    "ollama": Endpoint("http://127.0.0.1:11434/api/chat", None, "llama3.2:3b", "ollama"),
}
MAX_WIRE = 2 * 1024 * 1024
MAX_TEXT = 64000


class ProviderError(Exception):
    """Only fixed error codes leave the provider boundary."""


def allowed():
    primary = os.getenv("NEX_AI_PROVIDER", "").strip().lower()
    if not primary:
        primary = next((n for n, spec in ENDPOINTS.items() if spec.key and os.getenv(spec.key)), "")
        if not primary and os.getenv("OLLAMA_MODEL"):
            primary = "ollama"
    fallbacks = [s.strip().lower() for s in os.getenv("NEX_AI_FALLBACKS", "").split(",") if s.strip()]
    order = list(dict.fromkeys([primary, *fallbacks]))
    if any(name not in ENDPOINTS for name in order) or len(order) > 4:
        return []
    return order


def model_for(name):
    model = os.getenv(f"{name.upper()}_MODEL", ENDPOINTS[name].model)
    if not re.fullmatch(r"[\w./:-]{1,160}", model, re.ASCII):
        raise ProviderError("configuration")
    return model


def _packets(response, stream, protocol, connection, deadline):
    sock = getattr(connection, "sock", None)
    def remaining():
        value = deadline - time.monotonic()
        if value <= 0:
            raise ProviderError("timeout")
        if sock:
            sock.settimeout(value)
    if not stream:
        remaining()
        raw = response.read(MAX_WIRE + 1)
        if len(raw) > MAX_WIRE:
            raise ProviderError("output_limit")
        yield json.loads(raw)
        return
    remaining = MAX_WIRE
    while True:
        remaining_time = deadline - time.monotonic()
        if remaining_time <= 0:
            raise ProviderError("timeout")
        if sock:
            sock.settimeout(remaining_time)
        line = response.readline(min(65537, remaining + 1))
        if not line:
            return
        remaining -= len(line)
        if remaining < 0 or len(line) > 65536:
            raise ProviderError("output_limit")
        line = line.strip()
        if protocol != "ollama":
            if not line.startswith(b"data:"):
                continue
            line = line[5:].strip()
            if line == b"[DONE]":
                yield {"done": True}
                return
        if line:
            yield json.loads(line)


def _decode(packet, protocol, stream):
    if "error" in packet:
        raise ProviderError("provider_error")
    usage = packet.get("usage") or {}
    done = packet.get("done") is True
    if protocol == "anthropic":
        usage = packet.get("message", {}).get("usage", usage)
        if stream:
            text = packet.get("delta", {}).get("text", "")
            done = packet.get("type") == "message_stop"
        else:
            text = "".join(item["text"] for item in packet["content"] if item["type"] == "text")
        reason = packet.get("stop_reason") or packet.get("delta", {}).get("stop_reason")
    elif protocol == "ollama":
        text = packet.get("message", {}).get("content", "")
        usage = {"input_tokens": packet.get("prompt_eval_count"), "output_tokens": packet.get("eval_count")}
        reason = packet.get("done_reason")
    else:
        choice = (packet.get("choices") or [{}])[0]
        text = choice.get("delta" if stream else "message", {}).get("content") or ""
        reason = choice.get("finish_reason")
        done = done or reason == "stop"
    if reason and reason not in {"stop", "end_turn", "stop_sequence"}:
        raise ProviderError("incomplete")
    return (text, usage.get("input_tokens", usage.get("prompt_tokens")),
            usage.get("output_tokens", usage.get("completion_tokens")), done)


def _request(name, model, prompt, timeout, stream, on_delta, stopped, token_limit):
    spec = ENDPOINTS[name]
    target = urlsplit(spec.url)
    payload = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": stream}
    headers = {"Content-Type": "application/json"}
    if spec.protocol == "ollama":
        payload["options"] = {"num_predict": token_limit}
        connection = http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
    else:
        key = os.getenv(spec.key)
        if not key:
            raise ProviderError("configuration")
        payload["max_tokens"] = token_limit
        if spec.protocol == "anthropic":
            headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        else:
            headers["Authorization"] = "Bearer " + key
            if stream and name in {"openai", "groq", "openrouter"}:
                payload["stream_options"] = {"include_usage": True}
        if name == "mercury":
            payload["reasoning_effort"] = "instant"
        connection = http.client.HTTPSConnection(target.hostname, timeout=timeout)
    deadline = time.monotonic() + timeout
    parts, size, complete = [], 0, False
    inputs = outputs = None
    try:
        connection.request("POST", target.path, json.dumps(payload).encode(), headers)
        response = connection.getresponse()
        if response.status != 200:
            if response.status in (401, 403):
                raise ProviderError("authentication")
            if response.status in (408, 429) or response.status >= 500:
                raise ProviderError("temporary")
            raise ProviderError("request_rejected")
        for packet in _packets(response, stream, spec.protocol, connection, deadline):
            if stopped() or time.monotonic() >= deadline:
                raise ProviderError("timeout")
            text, i, o, done = _decode(packet, spec.protocol, stream)
            complete |= done
            if i is not None:
                inputs = i
            if o is not None:
                outputs = o
            if text:
                size += len(text)
                if not isinstance(text, str) or size > MAX_TEXT:
                    raise ProviderError("output_limit")
                parts.append(text)
                if on_delta:
                    on_delta(text)
        if not parts or (stream and not complete):
            raise ProviderError("incomplete")
        result = "".join(parts).strip()
        if not result or "\0" in result:
            raise ProviderError("invalid_result")
        result.encode("utf-8")
        counts = (inputs, outputs)
        if any(v is not None and (type(v) is not int or not 0 <= v <= 10**9) for v in counts):
            raise ProviderError("invalid_usage")
        return {"result": result, "input_tokens": inputs if inputs is not None else (len(prompt)+3)//4,
                "output_tokens": outputs if outputs is not None else (len(result)+3)//4,
                "estimated": None in counts}
    finally:
        connection.close()


def generate(prompt, *, provider=None, timeout=90, stream=None, on_delta=None,
             observe=None, stopped=lambda: False, authorize=None, token_limit=2048):
    """Stream text through on_delta and return the validated aggregate and usage.

    Fallback is explicit. Once text has been emitted it cannot be spliced
    with the output of a different model.
    """
    order = allowed()
    if not order or (provider and provider not in order):
        raise ProviderError("configuration")
    if len(prompt) > 100000:
        raise ProviderError("input_limit")
    if type(token_limit) is not int or not 1 <= token_limit <= 2048:
        raise ProviderError("configuration")
    if provider:
        order = [provider, *(name for name in order if name != provider)]
    if stream is None:
        stream = os.getenv("NEX_AI_STREAM", "").lower() == "true"
    emitted = False

    def emit(text):
        nonlocal emitted
        emitted = True
        on_delta(text)

    deadline = time.monotonic() + timeout
    for name in order:
        if authorize:
            authorize()
        start = time.monotonic()
        if stopped() or start >= deadline:
            raise ProviderError("timeout")
        info = {"provider": name, "model": model_for(name)}
        try:
            seconds = max(1, min(120, int(os.getenv("NEX_AI_TIMEOUT", "30"))))
            output = _request(name, info["model"], prompt, min(seconds, deadline-start),
                              stream, emit if on_delta else None, stopped, token_limit)
        except ProviderError as exc:
            outcome = str(exc)
        except TimeoutError:
            outcome = "timeout"
        except OSError:
            outcome = "network"
        except Exception:
            outcome = "invalid_response"
        else:
            outcome = "completed"
            info.update({k: v for k, v in output.items() if k != "result"})
        info.update(outcome=outcome, duration_ms=int((time.monotonic()-start)*1000))
        if observe:
            observe(info)
        if outcome == "completed":
            return {**info, "result": output["result"]}
        if emitted or outcome in {"request_rejected", "output_limit", "incomplete"}:
            break
    raise ProviderError(outcome)
