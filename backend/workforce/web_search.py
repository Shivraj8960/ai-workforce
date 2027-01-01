"""Server-configured web search. Only the query leaves the server, to one fixed host."""

import html
import http.client
import json
import os
import re
import socket
import threading
from urllib.parse import urlencode, urlsplit


PROVIDERS = {"tavily": "api.tavily.com", "brave": "api.search.brave.com"}
MAX_RESULTS = 5
TIMEOUT = 15
MAX_BYTES = 1024 * 1024


class SearchError(Exception):
    """The message is a fixed string that is safe to show and to log."""


def provider():
    """Name of the configured provider, or None while search is switched off."""
    name = os.getenv("NEX_SEARCH_PROVIDER", "").strip().lower()
    return name if name in PROVIDERS and os.getenv("NEX_SEARCH_API_KEY", "").strip() else None


def public_url(value):
    """A plain public http(s) address without credentials or fragment, else None."""
    if not isinstance(value, str) or len(value) > 1024 or not value.isascii() or not value.isprintable():
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or " " in value or "\\" in value
            or parsed.username or parsed.password or port not in (None, 443 if parsed.scheme == "https" else 80)):
        return None
    return parsed._replace(fragment="").geturl()


def _text(value, limit):
    if not isinstance(value, str):
        return ""
    return " ".join(html.unescape(re.sub(r"<[^>]{0,200}>", "", value)).split())[:limit]


def _request(host, method, path, body, headers):
    connection = http.client.HTTPSConnection(host, timeout=TIMEOUT)
    sockets = []

    def expire():
        # The socket timeout is per read. This second clock bounds the whole exchange.
        for item in sockets:
            try:
                item.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    timer = threading.Timer(TIMEOUT, expire)
    timer.daemon = True
    try:
        connection.connect()
        sockets.append(connection.sock)
        timer.start()
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        # Redirects are never followed: the API key belongs to this host only.
        if response.status in (401, 403):
            raise SearchError("Web search rejected the server's API key.")
        if response.status in (402, 429, 432, 433):
            raise SearchError("The web search limit was reached.")
        if response.status != 200:
            raise SearchError("Web search is temporarily unavailable.")
        raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError
        return json.loads(raw)
    except (OSError, http.client.HTTPException, ValueError, RecursionError, AttributeError):
        raise SearchError("Web search is temporarily unavailable.") from None
    finally:
        timer.cancel()
        connection.close()


def search(query):
    """Return up to MAX_RESULTS of {title, url, snippet}. Everything in them is untrusted."""
    name = provider()
    if not name:
        raise SearchError("Web search is not set up on this server.")
    key = os.environ["NEX_SEARCH_API_KEY"].strip()
    if name == "tavily":
        data = _request(PROVIDERS[name], "POST", "/search", json.dumps({
            "query": query, "max_results": MAX_RESULTS, "search_depth": "basic",
            "include_answer": False, "include_raw_content": False,
        }).encode(), {"Content-Type": "application/json", "Authorization": "Bearer " + key})
        items = data.get("results") if isinstance(data, dict) else None
        snippet = "content"
    else:
        data = _request(PROVIDERS[name], "GET", "/res/v1/web/search?" + urlencode({
            "q": query, "count": MAX_RESULTS, "safesearch": "moderate",
        }), None, {"Accept": "application/json", "X-Subscription-Token": key})
        web = data.get("web") if isinstance(data, dict) else None
        # Brave omits the section when nothing matched.
        items = web.get("results") if isinstance(web, dict) else []
        snippet = "description"
    if not isinstance(items, list):
        raise SearchError("Web search is temporarily unavailable.")
    found, seen = [], set()
    for item in items:
        url = public_url(item.get("url")) if isinstance(item, dict) else None
        if url and url not in seen:
            seen.add(url)
            found.append({"title": _text(item.get("title"), 200), "url": url,
                          "snippet": _text(item.get(snippet), 600)})
    return found[:MAX_RESULTS]
