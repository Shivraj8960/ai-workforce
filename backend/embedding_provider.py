"""Bounded, reusable embedding clients. Network embeddings are opt-in."""

import http.client
import hashlib
import ipaddress
import json
import math
import os
import re
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit


MAX_BATCH = 32
MAX_TEXT_CHARS = 12000
MAX_DIMENSIONS = 8192
MAX_RESPONSE = 2 * 1024 * 1024
_cache = OrderedDict()
_cache_lock = threading.Lock()
_CACHE_SIZE = 256


class EmbeddingError(Exception):
    """Fixed provider errors; never include endpoint responses or credentials."""


class EmbeddingProvider:
    name = "base"

    used_tokens = None  # What the service reported for the last batch.

    def __init__(self, model, *, timeout=10, retries=2):
        self.model = model
        self.timeout = max(1, min(30, int(timeout)))
        self.retries = max(0, min(2, int(retries)))

    def request(self, texts):
        raise NotImplementedError

    def embed_batch(self, texts):
        if (not isinstance(texts, list) or not 1 <= len(texts) <= MAX_BATCH
                or any(not isinstance(text, str) or not text.strip()
                       or len(text) > MAX_TEXT_CHARS for text in texts)):
            raise EmbeddingError("input_limit")
        attempt = 0
        while True:
            try:
                vectors = self.request(texts)
                return _validate_vectors(vectors, len(texts))
            except (OSError, TimeoutError, http.client.HTTPException, ValueError,
                    KeyError, TypeError, json.JSONDecodeError) as exc:
                if attempt >= self.retries:
                    if isinstance(exc, TimeoutError):
                        raise EmbeddingError("timeout") from None
                    raise EmbeddingError("provider_error") from None
                time.sleep(min(0.1 * (2 ** attempt), 0.3))
                attempt += 1
            except EmbeddingError as exc:
                if str(exc) in {"configuration", "input_limit", "invalid_dimensions"}:
                    raise
                if attempt >= self.retries:
                    raise
                time.sleep(min(0.1 * (2 ** attempt), 0.3))
                attempt += 1


def _validate_vectors(vectors, count):
    if not isinstance(vectors, list) or len(vectors) != count:
        raise EmbeddingError("invalid_response")
    result = []
    dimensions = None
    for vector in vectors:
        if not isinstance(vector, list) or not 1 <= len(vector) <= MAX_DIMENSIONS:
            raise EmbeddingError("invalid_dimensions")
        if dimensions is None:
            dimensions = len(vector)
        if len(vector) != dimensions:
            raise EmbeddingError("invalid_dimensions")
        clean = []
        for value in vector:
            if type(value) not in (float, int) or not math.isfinite(value):
                raise EmbeddingError("invalid_response")
            clean.append(float(value))
        result.append(clean)
    return result


class _HTTPEmbeddingProvider(EmbeddingProvider):
    def __init__(self, model, endpoint, *, key=None, timeout=10, retries=2):
        super().__init__(model, timeout=timeout, retries=retries)
        self.endpoint = endpoint
        self.key = key

    def _post(self, payload):
        parsed = urlsplit(self.endpoint)
        if (parsed.scheme not in ("https", "http") or not parsed.hostname
                or parsed.username or parsed.password or parsed.fragment):
            raise EmbeddingError("configuration")
        local = parsed.hostname.lower() in {"localhost", "127.0.0.1", "::1"}
        if parsed.scheme != "https" and not local:
            raise EmbeddingError("configuration")
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            raise EmbeddingError("configuration") from None
        if port not in (80, 443, 11434, 1234, 8080):
            raise EmbeddingError("configuration")
        if self.key is None and not local:
            raise EmbeddingError("configuration")

        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        connection = None
        try:
            if parsed.scheme == "https":
                connection = http.client.HTTPSConnection(parsed.hostname, port, timeout=self.timeout)
            else:
                connection = http.client.HTTPConnection(parsed.hostname, port, timeout=self.timeout)
            path = parsed.path.rstrip("/") or "/"
            connection.request("POST", path, body, headers)
            response = connection.getresponse()
            raw = response.read(MAX_RESPONSE + 1)
            if response.status != 200 or len(raw) > MAX_RESPONSE:
                raise EmbeddingError("provider_error")
            return json.loads(raw)
        except EmbeddingError:
            raise
        except (OSError, TimeoutError, http.client.HTTPException, ValueError):
            raise
        finally:
            if connection:
                connection.close()


class OllamaEmbeddingProvider(_HTTPEmbeddingProvider):
    name = "ollama"

    def __init__(self, model, *, timeout=10, retries=2):
        base = os.getenv("NEX_EMBEDDING_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        parsed = urlsplit(base)
        try:
            hostname = parsed.hostname or ""
            local = hostname.lower() == "localhost" or ipaddress.ip_address(hostname).is_loopback
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError:
            local = False
            port = 0
        if (parsed.scheme != "http" or not local or parsed.username or parsed.password
                or parsed.query or parsed.fragment or port not in (80, 11434, 1234, 8080)):
            raise EmbeddingError("configuration")
        super().__init__(
            model, base + "/api/embed", timeout=timeout, retries=retries,
        )

    def request(self, texts):
        packet = self._post({"model": self.model, "input": texts})
        return packet["embeddings"]


class OpenAIEmbeddingProvider(_HTTPEmbeddingProvider):
    name = "openai"

    def __init__(self, model, *, timeout=10, retries=2):
        endpoint = os.getenv("NEX_EMBEDDING_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        super().__init__(
            model, endpoint + "/embeddings", key=os.getenv("OPENAI_API_KEY"),
            timeout=timeout, retries=retries,
        )

    def request(self, texts):
        packet = self._post({"model": self.model, "input": texts})
        usage = packet.get("usage")
        used = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        self.used_tokens = used if type(used) is int and 0 <= used <= 10**9 else None
        data = packet["data"]
        if not isinstance(data, list):
            raise EmbeddingError("invalid_response")
        data.sort(key=lambda item: item.get("index", -1))
        return [item["embedding"] for item in data]


class CompatibleEmbeddingProvider(OpenAIEmbeddingProvider):
    """OpenAI-compatible embeddings at a server-configured HTTPS endpoint."""

    name = "compatible"

    def __init__(self, model, *, timeout=10, retries=2):
        base = os.getenv("NEX_EMBEDDING_BASE_URL", "").rstrip("/")
        if not base:
            raise EmbeddingError("configuration")
        _HTTPEmbeddingProvider.__init__(
            self,
            model, base + "/embeddings", key=os.getenv("NEX_EMBEDDING_API_KEY"),
            timeout=timeout, retries=retries,
        )


def configured_provider():
    name = os.getenv("NEX_EMBEDDING_PROVIDER", "").strip().lower()
    if not name:
        return None
    model = os.getenv("NEX_EMBEDDING_MODEL", "").strip()
    if not model:
        return None
    if not re.fullmatch(r"[\w./:-]{1,160}", model, re.ASCII):
        raise EmbeddingError("configuration")
    timeout = os.getenv("NEX_EMBEDDING_TIMEOUT", "10")
    retries = os.getenv("NEX_EMBEDDING_RETRIES", "2")
    if not str(timeout).isdigit() or not str(retries).isdigit():
        raise EmbeddingError("configuration")
    args = {"timeout": min(30, max(1, int(timeout))),
            "retries": min(2, max(0, int(retries)))}
    if name == "ollama":
        return OllamaEmbeddingProvider(model, **args)
    if name == "openai":
        return OpenAIEmbeddingProvider(model, **args)
    if name in {"compatible", "openai-compatible"}:
        return CompatibleEmbeddingProvider(model, **args)
    raise EmbeddingError("configuration")


def embed_texts(texts, *, provider=None, on_batch=None, cache_scope=None):
    """Embed bounded batches, reusing a small process cache across indexing/search."""
    if provider is None:
        provider = configured_provider()
    if provider is None:
        return None
    if on_batch is not None and not callable(on_batch):
        raise EmbeddingError("configuration")
    if len(texts) > 512:
        raise EmbeddingError("input_limit")
    scope = "" if cache_scope is None else str(cache_scope)
    keys = [
        (scope, provider.name, provider.model, hashlib.sha256(text.encode("utf-8")).digest())
        for text in texts
    ]
    output = [None] * len(keys)
    missing = []
    for index, key in enumerate(keys):
        with _cache_lock:
            value = _cache.get(key)
            if value is not None:
                _cache.move_to_end(key)
        if value is not None:
            output[index] = list(value)
        else:
            missing.append((index, key))
    for start in range(0, len(missing), MAX_BATCH):
        batch = missing[start:start + MAX_BATCH]
        vectors = provider.embed_batch([texts[index] for index, _ in batch])
        for (index, key), vector in zip(batch, vectors):
            output[index] = vector
            with _cache_lock:
                _cache[key] = tuple(vector)
                _cache.move_to_end(key)
                while len(_cache) > _CACHE_SIZE:
                    _cache.popitem(last=False)
        if on_batch:
            on_batch(batch[-1][0] + 1, len(keys))
    if on_batch:
        on_batch(len(keys), len(keys))
    return {
        "provider": provider.name,
        "model": provider.model,
        "vectors": output,
    }


def clear_cache(*, scope=None, exclude_provider=None):
    with _cache_lock:
        if scope is None and exclude_provider is None:
            _cache.clear()
            return
        for key in list(_cache):
            if ((scope is None or key[0] == str(scope))
                    and (exclude_provider is None or key[1] != exclude_provider)):
                del _cache[key]
