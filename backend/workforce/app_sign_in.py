"""Browser sign-in (OAuth 2.1 with PKCE) for connected apps.

Follows the discovery order of the Model Context Protocol: the app names its sign-in
server, and that server publishes its addresses. All of them must be public https.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import time
from urllib.parse import quote, urlencode, urlsplit

from . import outbound
from .mcp_client import AppError, SignInNeeded


CLIENT_PATH = "/connections/client.json"
RETURN_PATH = "/connected.html"
LIFETIME = 600


def origin():
    return os.getenv("NEX_PUBLIC_ORIGIN", "").strip().rstrip("/")


def client_document():
    """Public description of this installation, which sign-in servers may fetch."""
    return {
        "client_id": origin() + CLIENT_PATH, "client_name": "NEX AI", "client_uri": origin(),
        "redirect_uris": [origin() + RETURN_PATH], "application_type": "web",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


def registered_clients(value=None):
    """Clients the operator registered by hand, by sign-in server."""
    text = os.getenv("NEX_APP_OAUTH_CLIENTS", "") if value is None else value
    if not text.strip():
        return {}
    clients = json.loads(text)
    if not isinstance(clients, dict):
        raise ValueError
    for issuer, client in clients.items():
        if (outbound.https_address(issuer) is None or not isinstance(client, dict)
                or not set(client) <= {"client_id", "client_secret"}
                or not all(isinstance(item, str) and 1 <= len(item) <= 500 and item.isascii() and item.isprintable()
                           for item in client.values()) or "client_id" not in client):
            raise ValueError
    return {issuer.rstrip("/"): client for issuer, client in clients.items()}


def _fetch(url):
    """A JSON document, or None when it is not there."""
    try:
        reply = outbound.request("GET", url, headers={"Accept": "application/json"}, timeout=15, limit=256 * 1024)
    except outbound.OutboundError as exc:
        raise AppError(str(exc)) from None
    return reply.json() if reply.status == 200 else None


def _challenge(header, name):
    match = re.search(r'(?:^|[\s,])' + name + r'\s*=\s*(?:"([^"]*)"|([^\s,"]+))', header, re.IGNORECASE)
    return (match[1] or match[2] or "") if match else ""


def challenged_scope(header):
    scope = " ".join(_challenge(header, "scope").split())
    return scope if len(scope) <= 2000 and re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e ]*", scope) else ""


def _covers(resource, url):
    """Whether a resource identifier describes this app address."""
    if outbound.https_address(resource) is None:
        return False
    ours, named = urlsplit(url), urlsplit(resource)
    path = named.path.rstrip("/")
    return (ours.hostname == named.hostname and not named.query
            and (ours.path == path or ours.path.startswith(path + "/") or not path))


def _resource(url, challenge):
    parsed = urlsplit(url)
    base = f"https://{parsed.hostname}/.well-known/oauth-protected-resource"
    named = _challenge(challenge, "resource_metadata")
    path = parsed.path.rstrip("/")
    for address in dict.fromkeys([named] if named else [base + path, base]):
        document = _fetch(address) if outbound.https_address(address) else None
        if document and _covers(document.get("resource"), url) and isinstance(
                document.get("authorization_servers"), list):
            return document
    raise AppError("This app does not say where to sign in. Use an access token instead.")


def published(url):
    """Whether the app says that it has a sign-in."""
    try:
        return bool(_resource(url, "")["authorization_servers"])
    except AppError:
        return False  # If it has one after all, it says so when a tool is used.


def _server(issuer):
    if outbound.https_address(issuer) is None:
        raise AppError("The sign-in server of this app is not usable.")
    parsed = urlsplit(issuer)
    base, path = f"https://{parsed.hostname}/.well-known/", parsed.path.rstrip("/")
    addresses = [base + "oauth-authorization-server" + path, base + "openid-configuration" + path]
    if path:
        addresses.append(f"https://{parsed.hostname}{path}/.well-known/openid-configuration")
    for address in addresses:
        document = _fetch(address)
        # A document that speaks for another server must not be used. Only a
        # trailing slash may differ, which cannot name a different server.
        if document and isinstance(document.get("issuer"), str) and document["issuer"].rstrip("/") == issuer.rstrip("/"):
            break
    else:
        raise AppError("The sign-in server of this app could not be identified.")
    if any(outbound.https_address(document.get(name)) is None
           for name in ("authorization_endpoint", "token_endpoint")):
        raise AppError("The sign-in server of this app is not usable.")
    if "S256" not in (document.get("code_challenge_methods_supported") or []):
        raise AppError("The sign-in server of this app does not support secure sign-in (PKCE).")
    return document


def _client(server, listed_issuer):
    known = registered_clients().get(server["issuer"].rstrip("/"))
    if known:
        # Any address can name a sign-in server it does not belong to. Not every server binds a
        # token to one app, so the operator's client is only for the apps that NEX AI lists.
        if (listed_issuer or "").rstrip("/") != server["issuer"].rstrip("/"):
            raise AppError("This address is not a listed app of its sign-in server. Use an access token instead.")
        return dict(known)
    if server.get("client_id_metadata_document_supported") is True:
        return {"client_id": origin() + CLIENT_PATH}
    address = server.get("registration_endpoint")
    if outbound.https_address(address) is None:
        raise AppError("The operator of NEX AI must register with this app's sign-in server first.")
    document = {key: value for key, value in client_document().items() if key != "client_id"}
    try:
        reply = outbound.request("POST", address, body=json.dumps(document).encode(), timeout=20, headers={
            "Content-Type": "application/json", "Accept": "application/json"})
    except outbound.OutboundError as exc:
        raise AppError(str(exc)) from None
    answer = reply.json() if reply.status in (200, 201) else None
    client = {key: answer[key] for key in ("client_id", "client_secret")
              if isinstance(answer.get(key), str) and answer[key]} if answer else {}
    if "client_id" not in client:
        raise AppError("The sign-in server of this app did not accept NEX AI.")
    return client


def begin(url, challenge="", extra_scope="", usual_scopes=(), listed_issuer=None):
    """Return the address to open in the browser, the state, and what to remember until then."""
    if outbound.https_address(origin()) is None:
        raise AppError("Sign-in needs NEX_PUBLIC_ORIGIN to be the public https address of NEX AI.")
    resource = _resource(url, challenge)
    issuers = resource["authorization_servers"]
    server = _server(issuers[0] if issuers else None)
    client = _client(server, listed_issuer)
    wanted = challenged_scope(challenge).split() or list(usual_scopes)
    if not wanted:
        offered = resource.get("scopes_supported")
        wanted = [item for item in offered if isinstance(item, str) and re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]{1,200}", item)
                  ] if isinstance(offered, list) else []
    wanted += extra_scope.split()
    if "offline_access" in (server.get("scopes_supported") or []):
        wanted.append("offline_access")
    verifier, state = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    query = {
        "response_type": "code", "client_id": client["client_id"], "redirect_uri": origin() + RETURN_PATH,
        "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode(),
        "code_challenge_method": "S256", "state": state, "resource": resource["resource"],
    }
    if wanted:
        query["scope"] = " ".join(dict.fromkeys(wanted))
    if urlsplit(server["issuer"]).hostname == "accounts.google.com":
        query.update(access_type="offline", prompt="consent")  # Google's way to ask for renewal.
    address = server["authorization_endpoint"]
    return address + ("&" if urlsplit(address).query else "?") + urlencode(query), state, {
        "verifier": verifier, "issuer": server["issuer"], "token_endpoint": server["token_endpoint"],
        "names_itself": server.get("authorization_response_iss_parameter_supported") is True,
        "basic": "client_secret_basic" in (server.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]),
        "client": client, "resource": resource["resource"],
    }


def _token(grant, fields):
    client, headers = grant["client"], {
        "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    fields = {**fields, "resource": grant["resource"]}
    secret = client.get("client_secret")
    if secret and grant["basic"]:
        pair = quote(client["client_id"], safe="") + ":" + quote(secret, safe="")
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        fields["client_id"] = client["client_id"]
        if secret:
            fields["client_secret"] = secret
    try:
        reply = outbound.request("POST", grant["token_endpoint"], body=urlencode(fields).encode(),
                                 headers=headers, timeout=20, limit=256 * 1024)
    except outbound.OutboundError as exc:
        raise AppError(str(exc)) from None
    answer = reply.json() or {}
    access = answer.get("access_token")
    if reply.status >= 500 or reply.status == 429:
        raise AppError("The sign-in server is not available. Try again later.")
    if (reply.status != 200 or not isinstance(access, str) or not re.fullmatch(r"[\x21-\x7e]{1,16000}", access)
            or str(answer.get("token_type", "")).lower() != "bearer"):
        raise SignInNeeded("The sign-in was not accepted. Sign in again.")
    seconds, renewal = answer.get("expires_in"), answer.get("refresh_token")
    return {
        **{key: grant[key] for key in ("issuer", "token_endpoint", "basic", "client", "resource")},
        "access": access,
        "refresh": renewal if isinstance(renewal, str) and re.fullmatch(r"[\x21-\x7e]{1,16000}", renewal)
        else grant.get("refresh"),
        "expires_at": int(time.time()) + int(seconds) if isinstance(seconds, (int, float)) and 0 < seconds < 10**9 else None,
    }


def finish(grant, code, issuer=None):
    """Exchange the code once. A reply from another sign-in server is refused before that."""
    if issuer != grant["issuer"] if issuer is not None else grant["names_itself"]:
        raise SignInNeeded("The sign-in answer came from an unexpected server. Sign in again.")
    return _token(grant, {"grant_type": "authorization_code", "code": code,
                          "redirect_uri": origin() + RETURN_PATH, "code_verifier": grant["verifier"]})


def renew(grant):
    if not grant.get("refresh"):
        raise SignInNeeded
    return _token(grant, {"grant_type": "refresh_token", "refresh_token": grant["refresh"]})
