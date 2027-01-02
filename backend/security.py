"""HTTP limits, trusted origins and durable, pseudonymous authentication budgets."""

import hashlib
import hmac
import logging
import os
import re
import time
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi.responses import JSONResponse

from auth import get_jwt_secret
from database.identity import event


security_log = logging.getLogger("nex.security")


def trusted_origin(value):
    parsed = urlsplit(value)
    local = (os.getenv("NEX_ENV", "production").lower() == "development"
             and parsed.hostname in ("localhost", "127.0.0.1", "::1"))
    if (not parsed.hostname or parsed.port == 0 or parsed.netloc.endswith(":")
            or parsed.username is not None or parsed.password is not None
            or value != f"{parsed.scheme}://{parsed.netloc}" or "*" in value or "\\" in value
            or any(c.isspace() or not c.isprintable() for c in value)
            or not (parsed.scheme == "https" or (local and parsed.scheme == "http"))):
        raise ValueError("Expected a trusted HTTPS origin")
    return value


def cors_origins():
    origins = os.getenv("NEX_CORS_ORIGINS", "")
    if not origins and os.getenv("NEX_ENV", "").lower() == "development":
        return [f"http://{host}:{port}" for host in ("127.0.0.1", "localhost")
                for port in (8080, 5500, 5501)]
    return [trusted_origin(item.strip()) for item in origins.split(",") if item.strip()]


def allowed_browser_request(request, origins):
    # No cookie-based auth. Also reject unsafe cross-origin browser submissions
    # at the server, including simple requests that don't trigger a preflight.
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return True
    supplied = request.headers.getlist("origin")
    if not supplied:
        return True
    if len(supplied) != 1:
        return False
    origin = supplied[0]
    if origin in origins:
        return True
    try:
        public = os.getenv("NEX_PUBLIC_ORIGIN") or f"{request.url.scheme}://{request.url.netloc}"
        return origin == trusted_origin(public)
    except ValueError:
        return False


def api_path(scope):
    path = scope["path"]
    prefix = scope.get("root_path", "").rstrip("/")
    if prefix and (path == prefix or path.startswith(prefix + "/")):
        return path[len(prefix):] or "/"
    return path


def observation_upload(scope):
    return scope["method"] == "POST" and re.fullmatch(
        r"/computer/agent/devices/[^/]+/commands/[^/]+/observation", api_path(scope)
    ) is not None


class BodyLimit:
    """Bound the body before FastAPI parses it, including chunked requests."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = api_path(scope)
        upload_limit = int(os.getenv("NEX_MAX_UPLOAD_BYTES", str(15 * 1024**2)))
        limit = upload_limit if (
            path == "/files" or path.startswith("/knowledge/bases/") and path.endswith("/documents")
        ) else 256 * 1024
        if path.startswith(("/auth/", "/admin/")):
            limit = 16 * 1024
        binary = observation_upload(scope)
        if binary:
            from vision_engine import MAX_SCREENSHOT_BYTES
            limit = MAX_SCREENSHOT_BYTES
        lengths = [v for k, v in scope["headers"] if k == b"content-length"]
        if len(lengths) > 1 or (lengths and (not lengths[0].isdigit() or len(lengths[0]) > 12)):
            return await JSONResponse({"detail": "Invalid request length"}, 400)(scope, receive, send)
        too_large = JSONResponse({"detail": "Request too large"}, 413)
        if lengths and int(lengths[0]) > limit:
            return await too_large(scope, receive, send)
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > limit:
                return await too_large(scope, receive, send)
            body.extend(chunk)
            if not message.get("more_body"):
                break
        if lengths and len(body) != int(lengths[0]):
            return await JSONResponse({"detail": "Invalid request length"}, 400)(scope, receive, send)
        if body and scope["method"] == "POST":
            types = [v.split(b";", 1)[0].strip().lower() for k, v in scope["headers"] if k == b"content-type"]
            expected = b"application/octet-stream" if binary else b"application/json"
            if types != [expected]:
                return await JSONResponse({"detail": f"Expected {expected.decode()}"}, 415)(scope, receive, send)

        async def replay():
            nonlocal body
            if body is None:
                return await receive()
            data, body = bytes(body), None
            return {"type": "http.request", "body": data}

        await self.app(scope, replay, send)


def limit_auth(db, request, action, identifier=None, *, per_identity=5, per_ip=30, window=300):
    """Count before verifying; neither passwords nor raw emails/IPs are stored."""
    try:
        signing_key = get_jwt_secret()
    except RuntimeError:
        raise HTTPException(503, "Authentication is not configured") from None
    secret = os.getenv("NEX_RATE_LIMIT_SECRET", "").encode()
    if not secret:
        # Preserve installations with only signing configured, with a separate
        # domain for rate-limiter digests rather than signing arbitrary input.
        secret = hmac.digest(signing_key.encode(), b"nex-ai:auth-rate-limit:v1", hashlib.sha256)
    elif len(secret) < 32:
        raise HTTPException(503, "Authentication is not configured")
    ip = request.client.host if request.client else "unknown"
    budgets = [("ip", ip, per_ip)]
    if identifier:
        budgets.append(("account", identifier, per_identity))
    with db.transaction() as conn:
        now = time.time()
        conn.execute("DELETE FROM rate_limit_events WHERE attempted_at<=?", (now-86400,))
        for kind, value, maximum in budgets:
            scope = f"auth:{action}:{kind}"
            key = hmac.digest(secret, f"{scope}\0{value}".encode(), hashlib.sha256).hex()
            count = conn.execute("""
                SELECT COUNT(*) FROM rate_limit_events
                WHERE scope=? AND identifier_hash=? AND attempted_at>?
            """, (scope, key, now-window)).fetchone()[0]
            if count >= maximum:
                event(conn, f"{action}.throttled")
                break
            reservation = conn.execute("""
                INSERT INTO rate_limit_events(scope,identifier_hash,attempted_at) VALUES(?,?,?)
            """, (scope, key, now)).lastrowid
        else:
            return reservation if identifier else None
    raise HTTPException(429, "Too many attempts. Try again later.", headers={"Retry-After": str(window)})


def password_accepted(conn, reservation):
    # Release only this successful password check. Concurrent guesses and the
    # per-IP request budget still count, including after process restarts.
    conn.execute("""
        DELETE FROM rate_limit_events WHERE id=? AND scope IN ('auth:login:account','auth:reauth:account','auth:code:account')
    """, (reservation,))
