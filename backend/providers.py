"""Bounded model clients. Endpoints and credential names are server-owned."""

import http.client
import base64
import json
import os
import random
import re
import threading
import time
import ipaddress
from urllib.parse import urlsplit
from dataclasses import dataclass


@dataclass(frozen=True)
class Endpoint:
    url: str
    key: str | None
    model: str
    protocol: str = "chat"


ENDPOINTS = {
    "mercury": Endpoint("https://api.inceptionlabs.ai/v1/chat/completions", "INCEPTION_API_KEY", "mercury-2"),
    "gemini": Endpoint("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                       "GEMINI_API_KEY", "gemini-3.8-flash"),
    "openai": Endpoint("https://api.openai.com/v1/chat/completions", "OPENAI_API_KEY", "gpt-6-luna"),
    "anthropic": Endpoint("https://api.anthropic.com/v1/messages", "ANTHROPIC_API_KEY",
                          "claude-sonnet-5-6", "anthropic"),
    "groq": Endpoint("https://api.groq.com/openai/v1/chat/completions",
                     "GROQ_API_KEY", "openai/gpt-oss-120b"),
    "nim": Endpoint("https://integrate.api.nvidia.com/v1/chat/completions",
                    "NVIDIA_API_KEY", ""),
    "openrouter": Endpoint("https://openrouter.ai/api/v1/chat/completions",
                           "OPENROUTER_API_KEY", "openai/gpt-6-luna"),
    "ollama": Endpoint("http://127.0.0.1:11434/api/chat", None, "llama3.2:3b", "ollama"),
    "deepseek": Endpoint("https://api.deepseek.com/chat/completions",
                         "DEEPSEEK_API_KEY", ""),
    "mistral": Endpoint("https://api.mistral.ai/v1/chat/completions",
                        "MISTRAL_API_KEY", ""),
    "compatible": Endpoint("", "NEX_AI_OPENAI_COMPAT_API_KEY", "", "openai"),
}
MAX_WIRE = 2 * 1024 * 1024
MAX_TEXT = 64000
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_TOOL_CALLS = 16
# Models that think before they answer. Thinking counts as output, so their limit needs room for it.
THINKING_TOKENS = 4096
_THINKING_MODEL = re.compile(
    r"claude-(?:opus|sonnet|haiku|fable|mythos)-[5-9]"
    r"|gpt-(?:[5-9](?!.*-chat)|oss-)"
    r"|o[1-9](?:-|$)"
    r"|gemini-(?![12][.-])"
)
_health_lock = threading.Lock()
_health = {}


# Refusals before an answer was generated.
_UNCHARGED = frozenset({
    "authentication", "rate_limited", "quota_exhausted", "temporary", "request_rejected", "configuration",
    "model_unavailable", "invalid_request", "input_limit",
})


class ProviderError(Exception):
    """Only fixed error codes leave the provider boundary."""

    def __init__(self, code, *, retry_after=None):
        super().__init__(code)
        self.retry_after = retry_after


# What Google and OpenAI write when waiting for a moment does not help.
_USED_UP = re.compile(rb'"quotaId"\s*:\s*"[^"]*PerDay|"insufficient_quota"')


def _used_up(response, connection, deadline):
    """Whether a refusal is about a used-up daily limit or credit, not about the speed."""
    if response.status == 402:
        return True
    try:
        if getattr(connection, "sock", None):
            connection.sock.settimeout(max(0.1, min(5, deadline - time.monotonic())))
        return bool(_USED_UP.search(response.read(65536)))
    except (OSError, http.client.HTTPException):
        return False


def reset_health():
    """Reset in-process health state for deterministic tests and operator recovery."""
    with _health_lock:
        _health.clear()


def _health_key(name, scope=None):
    return (scope, name) if scope else name


def health_snapshot(scope=None):
    now = time.monotonic()
    with _health_lock:
        return {
            (key[1] if isinstance(key, tuple) else key): {
                "state": "open" if state["open_until"] > now else "closed",
                "consecutive_failures": state["failures"],
                "cooldown_seconds": max(0, int(state["open_until"] - now)),
            }
            for key, state in _health.items()
            if (key[0] if isinstance(key, tuple) else None) == scope
        }


def _record_health(name, success, scope=None):
    now = time.monotonic()
    with _health_lock:
        key = _health_key(name, scope)
        state = _health.setdefault(key, {"failures": 0, "open_until": 0.0})
        if success:
            state.update(failures=0, open_until=0.0)
        else:
            state["failures"] += 1
            if state["failures"] >= 3:
                state["open_until"] = max(state["open_until"], now + 30.0)


def _is_open(name, scope=None):
    with _health_lock:
        return _health.get(_health_key(name, scope), {}).get(
            "open_until", 0.0
        ) > time.monotonic()


def _endpoint_for(name):
    if name not in ENDPOINTS:
        raise ProviderError("configuration")
    if name != "compatible":
        return ENDPOINTS[name]
    base = os.getenv("NEX_AI_OPENAI_COMPAT_BASE_URL", "").strip().rstrip("/")
    try:
        parsed = urlsplit(base)
        host = (parsed.hostname or "").lower()
        try:
            local_ip = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local_ip = False
        local = host == "localhost" or local_ip
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise ProviderError("configuration") from None
    if (parsed.scheme not in {"https", "http"} or not host
            or (parsed.scheme != "https" and not local)
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or port not in {80, 443, 11434, 1234, 8080}
            or not parsed.path.startswith("/") or ".." in parsed.path.split("/")):
        raise ProviderError("configuration")
    return Endpoint(
        base + "/chat/completions",
        ENDPOINTS[name].key,
        os.getenv("NEX_AI_OPENAI_COMPAT_MODEL", "").strip(),
        "openai",
    )

def allowed():
    primary = os.getenv("NEX_AI_PROVIDER", "").strip().lower()
    if primary and primary not in ENDPOINTS:
        return []
    if not primary:
        primary = next((n for n, spec in ENDPOINTS.items()
                        if n != "compatible" and spec.key and os.getenv(spec.key)), "")
        if not primary and os.getenv("NEX_AI_OPENAI_COMPAT_BASE_URL"):
            primary = "compatible"
        if not primary and os.getenv("OLLAMA_MODEL"):
            primary = "ollama"
    fallbacks = [s.strip().lower() for s in os.getenv("NEX_AI_FALLBACKS", "").split(",") if s.strip()]
    order = list(dict.fromkeys([primary, *fallbacks]))
    if any(name not in ENDPOINTS for name in order) or len(order) > 4:
        return []
    configured = []
    for name in order:
        try:
            spec = _endpoint_for(name)
        except ProviderError:
            continue
        if name == "ollama":
            if os.getenv("OLLAMA_MODEL") or ENDPOINTS[name].model:
                configured.append(name)
        elif name == "compatible":
            target = urlsplit(spec.url)
            try:
                local = target.hostname == "localhost" or ipaddress.ip_address(
                    target.hostname
                ).is_loopback
            except ValueError:
                local = False
            if os.getenv(spec.key) or local:
                configured.append(name)
        elif spec.key and os.getenv(spec.key):
            configured.append(name)
    return configured


def model_for(name, override=None):
    spec = _endpoint_for(name)
    model = override or os.getenv(f"{name.upper()}_MODEL", spec.model)
    if not isinstance(model, str) or not re.fullmatch(r"[\w./:-]{1,160}", model, re.ASCII):
        raise ProviderError("configuration")
    return model


def thinks(model):
    return bool(_THINKING_MODEL.match(model.rsplit("/", 1)[-1]))


def thinking_effort():
    value = os.getenv("NEX_AI_THINKING_EFFORT", "").strip().lower() or "low"
    if value not in {"low", "medium", "high"}:
        raise ProviderError("configuration")
    return value


def names():
    return tuple(ENDPOINTS)


def is_local(name):
    if name == "ollama":
        return True
    if name != "compatible":
        return False
    try:
        target = urlsplit(_endpoint_for(name).url)
        host = target.hostname or ""
        return target.scheme == "http" and (
            host == "localhost" or ipaddress.ip_address(host).is_loopback
        )
    except (ProviderError, ValueError):
        return False


def is_configured(name, *, customer_credential=False):
    try:
        spec = _endpoint_for(name)
    except ProviderError:
        return False
    if name == "ollama":
        return bool(os.getenv("OLLAMA_MODEL") or
                    os.getenv("NEX_AI_PROVIDER", "").strip().lower() == "ollama")
    if name == "compatible" and is_local(name):
        return True
    return bool((spec.key and os.getenv(spec.key)) or customer_credential)


def discover_models(name, *, credential=None, timeout=8):
    """Authenticate and return model identifiers only; never expose raw provider bodies."""
    if name not in ENDPOINTS or type(timeout) is not int or not 1 <= timeout <= 15:
        raise ProviderError("configuration")
    spec = _endpoint_for(name)
    target = urlsplit(spec.url)
    if spec.protocol == "ollama":
        path = "/api/tags"
    elif name == "gemini":
        path = "/v1beta/models"
    else:
        marker = "/chat/completions"
        if not target.path.endswith(marker):
            raise ProviderError("discovery_unsupported")
        path = target.path[:-len(marker)] + "/models"
    headers = {"Accept": "application/json"}
    key = credential if credential is not None else os.getenv(spec.key or "")
    if spec.protocol == "anthropic":
        if not key:
            raise ProviderError("configuration")
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
    elif name == "gemini":
        if not key:
            raise ProviderError("configuration")
        headers["x-goog-api-key"] = key
    elif key:
        headers["Authorization"] = "Bearer " + key
    elif not is_local(name):
        raise ProviderError("configuration")
    connection = None
    try:
        if target.scheme == "https":
            connection = http.client.HTTPSConnection(target.hostname, timeout=timeout)
        elif target.scheme == "http" and is_local(name):
            connection = http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
        else:
            raise ProviderError("configuration")
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        if response.status in {401, 403}:
            raise ProviderError("authentication")
        if response.status == 429:
            raise ProviderError("rate_limited")
        if response.status >= 500:
            raise ProviderError("temporary")
        if response.status != 200:
            raise ProviderError("discovery_unsupported")
        raw = response.read(MAX_WIRE + 1)
        if len(raw) > MAX_WIRE:
            raise ProviderError("output_limit")
        packet = json.loads(raw)
    except ProviderError:
        raise
    except (OSError, TimeoutError, http.client.HTTPException):
        raise ProviderError("network") from None
    except (ValueError, TypeError, json.JSONDecodeError):
        raise ProviderError("invalid_response") from None
    finally:
        if connection:
            connection.close()
    if spec.protocol == "ollama":
        items = packet.get("models")
        field = "name"
    elif name == "gemini":
        items = packet.get("models")
        field = "name"
    else:
        items = packet.get("data")
        field = "id"
    if not isinstance(items, list) or len(items) > 10000:
        raise ProviderError("invalid_response")
    discovered = []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_name = item.get(field)
        if not isinstance(model_name, str):
            continue
        if name == "gemini" and model_name.startswith("models/"):
            model_name = model_name[len("models/"):]
        if re.fullmatch(r"[\w./:-]{1,160}", model_name, re.ASCII):
            discovered.append(model_name)
    return sorted(set(discovered))[:2000]


def _validate_messages(prompt, messages):
    if messages is None:
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 100000:
            raise ProviderError("input_limit")
        return [{"role": "user", "content": prompt}]
    if not isinstance(messages, list) or not 1 <= len(messages) <= 32:
        raise ProviderError("input_limit")
    result = []
    size = 0
    for message in messages:
        if not isinstance(message, dict) or set(message) - {
            "role", "content", "name", "tool_call_id", "tool_calls",
        }:
            raise ProviderError("invalid_request")
        role = message.get("role")
        content = message.get("content")
        if role not in {"system", "user", "assistant", "tool"}:
            raise ProviderError("invalid_request")
        if content is not None and (not isinstance(content, str) or len(content) > MAX_TEXT):
            raise ProviderError("input_limit")
        if role != "assistant" and not isinstance(content, str):
            raise ProviderError("invalid_request")
        clean = {"role": role}
        if content is not None:
            clean["content"] = content
            size += len(content)
        if role == "tool":
            tool_call_id = message.get("tool_call_id")
            if not isinstance(tool_call_id, str) or not re.fullmatch(r"[\w.-]{1,128}", tool_call_id):
                raise ProviderError("invalid_request")
            clean["tool_call_id"] = tool_call_id
        if role == "assistant" and "tool_calls" in message:
            calls = message["tool_calls"]
            if not isinstance(calls, list) or len(calls) > MAX_TOOL_CALLS:
                raise ProviderError("invalid_request")
            clean["tool_calls"] = calls
        result.append(clean)
    if size > 100000:
        raise ProviderError("input_limit")
    return result


def _validate_images(images):
    if images is None:
        return []
    if not isinstance(images, list) or len(images) > MAX_IMAGES:
        raise ProviderError("input_limit")
    clean = []
    for image in images:
        if not isinstance(image, dict) or set(image) != {"media_type", "data_base64"}:
            raise ProviderError("invalid_request")
        media_type, data = image["media_type"], image["data_base64"]
        if media_type not in {"image/png", "image/jpeg", "image/webp"} or not isinstance(data, str):
            raise ProviderError("invalid_request")
        try:
            raw = base64.b64decode(data, validate=True)
        except (ValueError, TypeError):
            raise ProviderError("invalid_request") from None
        if not raw or len(raw) > MAX_IMAGE_BYTES:
            raise ProviderError("input_limit")
        clean.append({"media_type": media_type, "data_base64": data})
    return clean


def _validate_tools(tools):
    if tools is None:
        return []
    if not isinstance(tools, list) or len(tools) > MAX_TOOL_CALLS:
        raise ProviderError("invalid_request")
    clean = []
    names = set()
    for tool in tools:
        if not isinstance(tool, dict) or set(tool) != {"name", "description", "parameters"}:
            raise ProviderError("invalid_request")
        name, description, parameters = tool["name"], tool["description"], tool["parameters"]
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", name)
                or name in names or not isinstance(description, str) or len(description) > 500
                or not isinstance(parameters, dict) or parameters.get("type") != "object"):
            raise ProviderError("invalid_request")
        if len(json.dumps(parameters, separators=(",", ":"))) > 8192:
            raise ProviderError("input_limit")
        names.add(name)
        clean.append({"name": name, "description": description, "parameters": parameters})
    return clean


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
    tool_calls = []
    if protocol == "anthropic":
        usage = packet.get("message", {}).get("usage", usage)
        if stream:
            text = packet.get("delta", {}).get("text", "")
            done = packet.get("type") == "message_stop"
            block = packet.get("content_block") or {}
            if packet.get("type") == "content_block_start" and block.get("type") == "tool_use":
                tool_calls.append({
                    "index": packet.get("index", 0), "id": block.get("id"),
                    "name": block.get("name"),
                    "arguments": json.dumps(block.get("input") or {}) if block.get("input") else "",
                })
            elif packet.get("type") == "content_block_delta":
                delta = packet.get("delta") or {}
                if delta.get("type") == "input_json_delta":
                    tool_calls.append({
                        "index": packet.get("index", 0),
                        "arguments_delta": delta.get("partial_json", ""),
                    })
        else:
            blocks = packet.get("content") or []
            text = "".join(item.get("text", "") for item in blocks if item.get("type") == "text")
            tool_calls = [
                {"id": item.get("id"), "name": item.get("name"),
                 "arguments": json.dumps(item.get("input") or {})}
                for item in blocks if item.get("type") == "tool_use"
            ]
        reason = packet.get("stop_reason") or packet.get("delta", {}).get("stop_reason")
    elif protocol == "ollama":
        message = packet.get("message", {})
        text = message.get("content", "")
        usage = {"input_tokens": packet.get("prompt_eval_count"), "output_tokens": packet.get("eval_count")}
        reason = packet.get("done_reason")
        tool_calls = message.get("tool_calls") or []
    else:
        choice = (packet.get("choices") or [{}])[0]
        message = choice.get("delta" if stream else "message", {})
        text = message.get("content") or ""
        tool_calls = message.get("tool_calls") or []
        reason = choice.get("finish_reason")
        usage = {
            **usage,
            "input_tokens": usage.get("input_tokens", usage.get("prompt_tokens",
                            (packet.get("usageMetadata") or {}).get("promptTokenCount"))),
            "output_tokens": usage.get("output_tokens", usage.get("completion_tokens",
                             (packet.get("usageMetadata") or {}).get("candidatesTokenCount"))),
        }
        # Gemini leaves thinking out of completion_tokens, but charges it as output.
        counts = [usage.get("total_tokens"), usage["input_tokens"], usage["output_tokens"]]
        if all(type(count) is int for count in counts):
            usage["output_tokens"] = max(counts[2], counts[0] - counts[1])
        done = done or reason in {"stop", "tool_calls", "end_turn"}
    if reason and reason not in {"stop", "end_turn", "stop_sequence", "tool_use", "tool_calls"}:
        raise ProviderError("incomplete")
    return (text, usage.get("input_tokens", usage.get("prompt_tokens")),
            usage.get("output_tokens", usage.get("completion_tokens")), done, tool_calls)


def _messages_for_protocol(messages, protocol, images):
    prepared = [dict(message) for message in messages]
    if images:
        user_index = next((index for index in range(len(prepared) - 1, -1, -1)
                           if prepared[index]["role"] == "user"), None)
        if user_index is None:
            raise ProviderError("invalid_request")
        message = prepared[user_index]
        text = message.get("content", "")
        if protocol == "anthropic":
            blocks = [{"type": "text", "text": text}]
            blocks.extend({
                "type": "image",
                "source": {"type": "base64", "media_type": image["media_type"],
                           "data": image["data_base64"]},
            } for image in images)
        elif protocol == "ollama":
            message["images"] = [image["data_base64"] for image in images]
            return prepared
        else:
            blocks = [{"type": "text", "text": text}]
            blocks.extend({
                "type": "image_url",
                "image_url": {"url": f"data:{image['media_type']};base64,{image['data_base64']}"},
            } for image in images)
        message["content"] = blocks
    return prepared


def _anthropic_messages(messages):
    system = []
    output = []
    for message in messages:
        if message["role"] == "system":
            system.append(message.get("content", ""))
        elif message["role"] == "tool":
            output.append({
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": message["tool_call_id"],
                             "content": message["content"]}],
            })
        else:
            output.append(message)
    return "\n\n".join(system), output


def _api_tools(tools, protocol):
    if protocol == "anthropic":
        return [{"name": tool["name"], "description": tool["description"],
                 "input_schema": tool["parameters"]} for tool in tools]
    return [{"type": "function", "function": {
        "name": tool["name"], "description": tool["description"],
        "parameters": tool["parameters"],
    }} for tool in tools]


def _request(name, model, prompt, timeout, stream, on_delta, stopped, token_limit,
             *, messages=None, response_format=None, tools=None, images=None,
             credential=None):
    spec = _endpoint_for(name)
    target = urlsplit(spec.url)
    base_messages = _validate_messages(prompt, messages)
    image_list = _validate_images(images)
    tool_list = _validate_tools(tools)
    wire_messages = _messages_for_protocol(base_messages, spec.protocol, image_list)
    if response_format not in (None, "json"):
        raise ProviderError("invalid_request")
    payload = {"model": model, "messages": wire_messages, "stream": stream}
    headers = {"Content-Type": "application/json"}
    if spec.protocol == "ollama":
        payload["options"] = {"num_predict": token_limit}
        if response_format == "json":
            payload["format"] = "json"
        if tool_list:
            payload["tools"] = _api_tools(tool_list, spec.protocol)
    else:
        # Current OpenAI models refuse max_tokens.
        payload["max_completion_tokens" if name == "openai" else "max_tokens"] = token_limit
        if thinks(model):
            if spec.protocol == "anthropic":
                payload["output_config"] = {"effort": thinking_effort()}
            elif name in {"openai", "gemini", "groq"}:
                # OpenAI takes tools on this interface only without thinking.
                payload["reasoning_effort"] = (
                    "none" if name == "openai" and tool_list else thinking_effort()
                )
        if tool_list:
            payload["tools"] = _api_tools(tool_list, spec.protocol)
        if response_format == "json":
            if spec.protocol == "anthropic":
                payload["system"] = "Return only a valid JSON value matching the requested schema."
            else:
                payload["response_format"] = {"type": "json_object"}
        key = credential if credential is not None else os.getenv(spec.key or "")
        if spec.protocol == "anthropic":
            if not key:
                raise ProviderError("configuration")
            headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
            system, anthropic_messages = _anthropic_messages(wire_messages)
            if response_format == "json":
                system = (system + "\n\n" if system else "") + (
                    "Return only a valid JSON value matching the requested schema."
                )
            payload["messages"] = anthropic_messages
            if system:
                payload["system"] = system
        else:
            local_compatible = name == "compatible" and (
                target.hostname == "localhost" or target.hostname in {"127.0.0.1", "::1"}
            )
            if not key and not local_compatible:
                raise ProviderError("configuration")
            if key:
                headers["Authorization"] = "Bearer " + key
            if stream and name in {"openai", "gemini", "groq", "openrouter", "deepseek", "mistral", "compatible"}:
                payload["stream_options"] = {"include_usage": True}
        if name == "mercury":
            payload["reasoning_effort"] = "instant"
    if target.scheme == "https" and target.port is None:
        connection = http.client.HTTPSConnection(target.hostname, timeout=timeout)
    elif target.scheme == "https":
        connection = http.client.HTTPSConnection(target.hostname, target.port, timeout=timeout)
    elif target.scheme == "http" and name in {"ollama", "compatible"}:
        connection = http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
    else:
        raise ProviderError("configuration")
    deadline = time.monotonic() + timeout
    parts, size, complete = [], 0, False
    inputs = outputs = None
    accumulated_tools = {}
    prompt_size = sum(len(message.get("content", "")) for message in base_messages
                      if isinstance(message.get("content"), str))
    try:
        try:
            connection.request(
                "POST", target.path, json.dumps(payload, separators=(",", ":")).encode(), headers
            )
        except OSError as exc:
            exc.unsent = True
            raise
        response = connection.getresponse()
        if response.status != 200:
            if response.status in (401, 403):
                raise ProviderError("authentication")
            if response.status in (402, 429):
                if _used_up(response, connection, deadline):
                    raise ProviderError("quota_exhausted")
                retry_after = None
                try:
                    retry_after = float(response.getheader("Retry-After"))
                except (AttributeError, TypeError, ValueError):
                    pass
                raise ProviderError(
                    "rate_limited",
                    retry_after=max(0.0, min(30.0, retry_after)) if retry_after is not None else None,
                )
            if response.status in (404, 410):
                raise ProviderError("model_unavailable")
            if response.status in (408, 425) or response.status >= 500:
                raise ProviderError("temporary")
            raise ProviderError("request_rejected")
        for packet in _packets(response, stream, spec.protocol, connection, deadline):
            if stopped() or time.monotonic() >= deadline:
                raise ProviderError("timeout")
            text, i, o, done, tool_deltas = _decode(packet, spec.protocol, stream)
            complete |= done
            if i is not None:
                inputs = i
            if o is not None:
                outputs = o
            for offset, delta in enumerate(tool_deltas):
                index = delta.get("index", offset)
                if type(index) is not int or not 0 <= index < MAX_TOOL_CALLS:
                    raise ProviderError("invalid_response")
                target_tool = accumulated_tools.setdefault(index, {
                    "id": "", "name": "", "arguments": "",
                })
                if delta.get("id"):
                    target_tool["id"] = (target_tool["id"] + str(delta["id"]))[:128]
                if delta.get("name") or (delta.get("function") or {}).get("name"):
                    target_tool["name"] = (
                        target_tool["name"] + str(delta.get("name") or delta["function"]["name"])
                    )[:64]
                if "arguments_delta" in delta:
                    target_tool["arguments"] += str(delta["arguments_delta"])
                elif "arguments" in delta:
                    arguments = delta["arguments"]
                    target_tool["arguments"] = (
                        arguments if isinstance(arguments, str) else json.dumps(arguments)
                    )
                elif isinstance(delta.get("function"), dict):
                    arguments = delta["function"].get("arguments")
                    if arguments is not None:
                        target_tool["arguments"] = (
                            arguments if isinstance(arguments, str) else json.dumps(arguments)
                        )
                if len(target_tool["arguments"]) > 16384:
                    raise ProviderError("output_limit")
            if text:
                size += len(text)
                if not isinstance(text, str) or size > MAX_TEXT:
                    raise ProviderError("output_limit")
                parts.append(text)
                if on_delta:
                    on_delta(text)
        if (not parts and not accumulated_tools) or (stream and not complete):
            raise ProviderError("incomplete")
        result = "".join(parts).strip()
        if (not result and not accumulated_tools) or "\0" in result:
            raise ProviderError("invalid_result")
        result.encode("utf-8")
        final_tools = []
        for index in sorted(accumulated_tools):
            item = accumulated_tools[index]
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", item["name"]):
                raise ProviderError("invalid_tool_call")
            try:
                arguments = json.loads(item["arguments"])
            except (TypeError, ValueError):
                raise ProviderError("invalid_tool_call") from None
            if not isinstance(arguments, dict):
                raise ProviderError("invalid_tool_call")
            final_tools.append({"id": item["id"], "name": item["name"], "arguments": arguments})
        if len(final_tools) > MAX_TOOL_CALLS:
            raise ProviderError("output_limit")
        if response_format == "json":
            try:
                json.loads(result)
            except (TypeError, ValueError):
                raise ProviderError("invalid_structured_output") from None
        counts = (inputs, outputs)
        if any(v is not None and (type(v) is not int or not 0 <= v <= 10**9) for v in counts):
            raise ProviderError("invalid_usage")
        output_tokens = outputs if outputs is not None else max(1, (len(result)+3)//4)
        if final_tools and outputs is None:
            output_tokens += sum((len(item["arguments"]) + 3) // 4 for item in final_tools)
        return {
            "result": result,
            "tool_calls": final_tools,
            "input_tokens": inputs if inputs is not None else (prompt_size + 3) // 4,
            "output_tokens": output_tokens,
            "estimated": None in counts,
        }
    finally:
        connection.close()


def generate(prompt, *, provider=None, timeout=90, stream=None, on_delta=None,
             observe=None, stopped=lambda: False, authorize=None, token_limit=2048,
             candidates=None, model=None, credential=None, messages=None,
             response_format=None, tools=None, images=None, retry_budget=0,
             model_by_provider=None, credentials=None, customer_providers=None,
             health_scope=None):
    """Stream text through on_delta and return the validated aggregate and usage.

    Fallback is explicit. Once text has been emitted it cannot be spliced
    with the output of a different model.
    """
    permitted = allowed()
    if customer_providers is not None:
        if (not isinstance(customer_providers, list)
                or any(not isinstance(name, str) or name not in ENDPOINTS
                       for name in customer_providers)
                or (customer_providers
                    and os.getenv("NEX_AI_CUSTOMER_PROVIDERS_ENABLED", "").lower() != "true")):
            raise ProviderError("configuration")
        permitted = list(dict.fromkeys([*permitted, *customer_providers]))
    if model_by_provider is not None:
        if (not isinstance(model_by_provider, dict)
                or any(name not in permitted or not isinstance(value, str)
                       for name, value in model_by_provider.items())):
            raise ProviderError("configuration")
    if credentials is not None:
        if (not isinstance(credentials, dict)
                or any(name not in permitted or not isinstance(value, str)
                       for name, value in credentials.items())):
            raise ProviderError("configuration")
    if candidates is None:
        order = permitted
    else:
        if (not isinstance(candidates, list) or not candidates
                or any(not isinstance(candidate, str) for candidate in candidates)
                or len(set(candidates)) != len(candidates)
                or any(candidate not in permitted for candidate in candidates)):
            raise ProviderError("configuration")
        order = candidates
    if not order or (provider and provider not in order):
        raise ProviderError("configuration")
    if provider:
        order = [provider, *(name for name in order if name != provider)]
    if (messages is None and (not isinstance(prompt, str) or len(prompt) > 100000)
            or messages is not None and prompt is not None):
        raise ProviderError("input_limit")
    _validate_messages(prompt, messages)
    if type(token_limit) is not int or not 1 <= token_limit <= 32768:
        raise ProviderError("configuration")
    if type(retry_budget) is not int or not 0 <= retry_budget <= 2:
        raise ProviderError("configuration")
    if type(timeout) not in (int, float) or not 1 <= timeout <= 300:
        raise ProviderError("configuration")
    if stream is None:
        stream = os.getenv("NEX_AI_STREAM", "").lower() == "true"
    emitted = False

    def emit(text):
        nonlocal emitted
        emitted = True
        on_delta(text)

    deadline = time.monotonic() + timeout
    last_outcome = "configuration"
    attempted = False
    for name in order:
        if _is_open(name, health_scope):
            last_outcome = "circuit_open"
            if observe:
                observe({"provider": name, "model": None, "outcome": "circuit_open",
                         "duration_ms": 0, "input_tokens": 0, "output_tokens": 0,
                         "estimated": True})
            continue
        if authorize:
            authorize()
        start = time.monotonic()
        if stopped() or start >= deadline:
            raise ProviderError("timeout")
        attempted = True
        requested_model = (
            model_by_provider.get(name) if model_by_provider is not None
            else (model if name == provider else None)
        )
        try:
            selected_model = model_for(name, requested_model)
        except ProviderError as exc:
            selected_model = None
            outcome = str(exc)
            retry_after = None
            output = None
        else:
            info = {"provider": name, "model": selected_model}
            outcome = "configuration"
            retry_after = None
            output = None
            retry_count = uncertain = 0
            for attempt in range(retry_budget + 1):
                if authorize:
                    authorize()
                remaining_time = deadline - time.monotonic()
                if stopped() or remaining_time <= 0:
                    outcome = "timeout"
                    break
                try:
                    seconds = max(1, min(120, int(os.getenv("NEX_AI_TIMEOUT", "90"))))
                    output = _request(
                        name, selected_model, prompt, min(seconds, remaining_time),
                        stream, emit if on_delta else None, stopped, token_limit,
                            messages=messages, response_format=response_format,
                            tools=tools, images=images,
                            credential=(
                                credentials.get(name) if credentials is not None
                                else credential if name == provider else None
                            ),
                    )
                except ProviderError as exc:
                    outcome = str(exc)
                    retry_after = exc.retry_after
                    uncertain += outcome not in _UNCHARGED
                except TimeoutError as exc:
                    outcome = "timeout"
                    retry_after = None
                    uncertain += not getattr(exc, "unsent", False)
                except OSError as exc:
                    outcome = "network"
                    retry_after = None
                    uncertain += not getattr(exc, "unsent", False)
                except Exception:
                    outcome = "invalid_response"
                    retry_after = None
                    uncertain += 1
                else:
                    outcome = "completed"
                    retry_count = attempt
                    break
                retryable = outcome in {"rate_limited", "temporary", "network", "timeout"}
                if (not retryable or attempt >= retry_budget or emitted or stopped()
                        or time.monotonic() >= deadline):
                    break
                backoff = min(2.0, retry_after if retry_after is not None
                              else 0.15 * (2 ** attempt) + random.uniform(0, 0.1))
                time.sleep(min(backoff, max(0, deadline - time.monotonic())))
        info = {"provider": name, "model": selected_model}
        if outcome == "completed":
            info.update({k: v for k, v in output.items() if k != "result"})
            info["retries"] = retry_count
        if selected_model and uncertain:
            # Attempts that may have been charged although no usage arrived.
            info["uncertain_attempts"] = uncertain
        info.update(outcome=outcome, duration_ms=int((time.monotonic()-start)*1000))
        if observe:
            observe(info)
        if outcome == "completed":
            _record_health(name, True, health_scope)
            return {**info, "result": output["result"], "tool_calls": output["tool_calls"]}
        # A service that asks to wait is not broken, so rate limits do not count here.
        if outcome in {"temporary", "timeout", "network", "authentication", "provider_error"}:
            _record_health(name, False, health_scope)
        last_outcome = outcome
        if emitted or outcome in {
            "request_rejected", "output_limit", "incomplete", "invalid_result",
            "invalid_usage", "invalid_tool_call", "invalid_structured_output",
            "invalid_request", "input_limit",
        }:
            break
    if not attempted and last_outcome == "configuration":
        last_outcome = "circuit_open"
    raise ProviderError(last_outcome)
