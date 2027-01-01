"""One bounded HTTPS request to a public address that a customer or a sign-in server named.

The name is resolved once, private addresses are refused, and the connection goes to
exactly the checked address. Redirects are never followed, so a credential cannot be
carried to another host.
"""

import http.client
import json
import socket
import ssl
import threading
from dataclasses import dataclass
from urllib.parse import urlsplit

from source_validator import _resolve_public_address


CONNECT_TIMEOUT = 8
MAX_BYTES = 1024 * 1024


class OutboundError(ValueError):
    """`reached` tells whether the other side may have acted on the request."""

    def __init__(self, message, *, reached=False):
        super().__init__(message)
        self.reached = reached


@dataclass
class Reply:
    status: int
    headers: dict  # Lower-case names.
    body: bytes = b""
    message: dict | None = None  # The JSON-RPC answer from an event stream.

    def json(self):
        try:
            value = json.loads(self.body)
        except (ValueError, RecursionError):
            return None
        return value if isinstance(value, dict) else None


def https_address(value):
    """A plain public https address, else None. Only the standard port is allowed."""
    if not isinstance(value, str) or len(value) > 2000 or not value.isascii() or not value.isprintable():
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (parsed.scheme != "https" or not parsed.hostname or " " in value or "\\" in value
            or "@" in parsed.netloc or "#" in value or port not in (None, 443)):
        return None
    return value


def _connect(host):
    address = _resolve_public_address(host, 443)
    if address is None:
        raise OutboundError("The address could not be found or is not public.")
    family, kind, protocol, _, target = address
    plain = socket.socket(family, kind, protocol)
    try:
        plain.settimeout(CONNECT_TIMEOUT)
        plain.connect(target)
        return ssl.create_default_context().wrap_socket(plain, server_hostname=host)
    except OSError:  # Includes TLS errors.
        plain.close()
        raise OutboundError("The server could not be reached over a secure connection.") from None


def _answer(response, wanted, limit):
    """Read an event stream until the answer to request `wanted` arrives."""
    data, size = [], 0
    while True:
        line = response.readline(limit + 1)
        size += len(line)
        if size > limit:
            raise OutboundError("The answer was too large.", reached=True)
        if line.strip(b"\r\n"):
            name, _, value = line.rstrip(b"\r\n").partition(b":")
            if name == b"data":
                data.append(value.removeprefix(b" "))
            continue
        if data:
            try:
                message = json.loads(b"\n".join(data))
            except (ValueError, RecursionError):
                message = None
            if (isinstance(message, dict) and message.get("id") == wanted
                    and ("result" in message or "error" in message)):
                return message
            data = []
        if not line:
            return None


def request(method, url, *, headers=None, body=None, timeout=30, limit=MAX_BYTES, answer_to=None):
    if https_address(url) is None:
        raise OutboundError("Only a public https address can be used.")
    parsed = urlsplit(url)
    secured = _connect(parsed.hostname)
    expired = threading.Event()

    def expire():
        # Socket timeouts are per read, so a server could send one byte at a time.
        expired.set()
        try:
            secured.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    connection = http.client.HTTPSConnection(parsed.hostname, timeout=timeout)
    connection.sock = secured  # Already connected to the checked address.
    target = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
    try:
        secured.settimeout(timeout)
        timer.start()
        connection.request(method, target, body=body, headers={
            "User-Agent": "NEX-AI/1.0", "Accept-Encoding": "identity", "Connection": "close", **(headers or {})})
        response = connection.getresponse()
        reply = Reply(response.status, {name.lower(): value for name, value in response.getheaders()})
        if reply.headers.get("content-type", "").split(";")[0].strip().lower() == "text/event-stream":
            reply.message = _answer(response, answer_to, limit)
        else:
            reply.body = response.read(limit + 1)
            if len(reply.body) > limit:
                raise OutboundError("The answer was too large.", reached=True)
        if expired.is_set():
            raise OutboundError("The server took too long to answer.", reached=True)
        return reply
    except OutboundError:
        raise
    except (OSError, http.client.HTTPException, ValueError):
        raise OutboundError("The server took too long to answer." if expired.is_set()
                            else "The connection to the server was lost.", reached=True) from None
    finally:
        timer.cancel()
        connection.close()
        secured.close()
