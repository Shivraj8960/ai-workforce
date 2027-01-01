"""End-to-end account, tenant and access-control regressions."""

import base64
import logging
import os
import secrets
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import bcrypt
import jwt
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import main
from auth import password_hasher
from bootstrap_admin import bootstrap
from database import Database, atomic, identity, schema
from database.maintenance import backup, migrate, restore
from database.repositories import Customers
from database.tasks import Tasks
from models import Task
from security import cors_origins


@pytest.fixture
def client(identity_env):
    with TestClient(main.app, base_url="https://testserver") as http:
        yield http


def credentials(name="member"):
    return {"email": name + "@test.invalid", "password": secrets.token_urlsafe(20)}


def provision(body, *, verified=True):
    owner = body["email"].split("@")[0]
    digest = bcrypt.hashpw(body["password"].encode(), bcrypt.gensalt(4)).decode()
    with main.database().transaction() as conn:
        Customers(conn).create(owner, body["email"], digest)
        if verified:
            conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id=?", (owner,))
    return owner


def login(client, body):
    result = client.post("/auth/login", json=body)
    assert result.status_code == 200
    return result.json()


def auth(session):
    return {"Authorization": "Bearer " + session["access_token"]}


def refresh(client, session):
    return client.post("/auth/refresh", json={"refresh_token": session["refresh_token"]})


def link_token(inbox, purpose):
    url = urlsplit(inbox.get(timeout=5))
    assert url.hostname == "testserver" and not url.query
    return parse_qs(url.fragment)[purpose][0]


def test_registration_email_verification_reset_and_single_use(client, inbox):
    body = credentials()
    address = {"email": body["email"]}
    response = client.post("/auth/register", json=body)
    assert response.status_code == 201
    assert response.json() == {"status": "verification_required"}
    assert client.post("/auth/login", json=body).status_code == 403
    first = link_token(inbox, "verify")
    assert client.post("/auth/resend-verification", json=address).status_code == 202
    verify = link_token(inbox, "verify")
    assert client.post("/auth/verify-email", json={"token": first}).status_code == 400
    assert client.post("/auth/verify-email", json={"token": verify}).status_code == 200
    assert client.post("/auth/verify-email", json={"token": verify}).status_code == 400
    session = login(client, body)
    assert client.get("/auth/me", headers=auth(session)).json()["email_verified"]
    with main.database().read() as conn:
        digest = Customers(conn).for_login(body["email"])["password_hash"]
        assert digest.startswith("$2b$12$")
        assert bcrypt.checkpw(body["password"].encode(), digest.encode())
    unknown = client.post("/auth/forgot-password", json={"email": "unknown@test.invalid"})
    known = client.post("/auth/forgot-password", json=address)
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json() == {"status": "accepted"}
    reset = link_token(inbox, "reset")
    assert client.post("/auth/verify-email", json={"token": reset}).status_code == 400
    replacement = secrets.token_urlsafe(24)
    payload = {"token": reset, "new_password": replacement}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: client.post("/auth/reset-password", json=payload).status_code, range(2)))
    assert sorted(results) == [200, 400]
    assert client.get("/tasks", headers=auth(session)).status_code == 401
    assert refresh(client, session).status_code == 401
    assert client.post("/auth/login", json=body).status_code == 401
    new = login(client, {**address, "password": replacement})
    assert client.post("/auth/logout", headers=auth(new)).status_code == 200
    assert client.get("/auth/me", headers=auth(new)).status_code == 401
    assert refresh(client, new).status_code == 401
    with main.database().read() as conn:
        contents = "\n".join(conn.iterdump())
        for secret in (body["password"], replacement, verify, reset, session["access_token"], session["refresh_token"]):
            assert secret not in contents


def test_expired_links_and_delivery_failure(client, inbox, monkeypatch):
    body = credentials()
    client.post("/auth/register", json=body)
    verify = link_token(inbox, "verify")
    with main.database().transaction() as conn:
        conn.execute("UPDATE account_tokens SET expires_at=unixepoch()-1")
    assert client.post("/auth/verify-email", json={"token": verify}).status_code == 400
    client.post("/auth/forgot-password", json={"email": body["email"]})
    reset = link_token(inbox, "reset")
    with main.database().transaction() as conn:
        conn.execute("UPDATE account_tokens SET expires_at=unixepoch()-1")
    assert client.post("/auth/reset-password", json={
        "token": reset, "new_password": secrets.token_urlsafe(20),
    }).status_code == 400
    monkeypatch.delenv("NEX_SMTP_HOST")
    assert client.post("/auth/resend-verification", json={"email": body["email"]}).status_code == 202
    with main.database().read() as conn:
        assert conn.execute("SELECT 1 FROM security_events WHERE event='verify.delivery_failed'").fetchone()
    assert client.post("/auth/login", json=body).status_code == 403


def test_session_rotation_replay_and_independent_sessions(client):
    body = credentials()
    provision(body)
    first, other = login(client, body), login(client, body)
    rotated = refresh(client, first)
    assert rotated.status_code == 200
    current = rotated.json()
    assert current["refresh_token"] != first["refresh_token"]
    assert client.get("/auth/me", headers=auth(first)).status_code == 401
    assert client.get("/auth/me", headers=auth(current)).status_code == 200
    assert refresh(client, first).status_code == 401
    assert client.get("/auth/me", headers=auth(current)).status_code == 401
    assert refresh(client, current).status_code == 401
    sessions = client.get("/auth/sessions", headers=auth(other)).json()["sessions"]
    assert len(sessions) == 1 and sessions[0]["current"]
    assert not {"access_id", "digest", "refresh_token"}.intersection(sessions[0])
    with main.database().read() as conn:
        assert conn.execute("SELECT 1 FROM security_events WHERE event='refresh.replay'").fetchone()
    concurrent = login(client, body)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: refresh(client, concurrent), range(2)))
    assert sorted(result.status_code for result in results) == [200, 401]
    winner = next(result.json() for result in results if result.status_code == 200)
    assert client.get("/auth/me", headers=auth(winner)).status_code == 401


def test_forged_expired_unbound_and_idle_tokens(client):
    body = credentials()
    provision(body)
    session = login(client, body)
    secret = os.environ["NEX_JWT_SECRET"]
    claims = jwt.decode(session["access_token"], secret, algorithms=["HS256"], audience="nex-customer")
    invalid = [
        jwt.encode(claims, secrets.token_hex(32), algorithm="HS256"),
        jwt.encode({**claims, "exp": int(time.time()) - 1}, secret, algorithm="HS256"),
        jwt.encode({**claims, "exp": int(time.time()) + 86400}, secret, algorithm="HS256"),
        jwt.encode({**claims, "sub": "other"}, secret, algorithm="HS256"),
        jwt.encode({**claims, "type": "refresh"}, secret, algorithm="HS256"),
        jwt.encode({k: v for k, v in claims.items() if k != "sid"}, secret, algorithm="HS256"),
    ]
    for token in invalid:
        assert client.get("/tasks", headers=auth({"access_token": token})).status_code == 401
    client.cookies.set("access_token", session["access_token"])
    assert client.get("/tasks").status_code == 401
    assert client.post("/projects", json={"name": "X", "goal": "Y"}).status_code == 401
    with main.database().transaction() as conn:
        conn.execute("UPDATE sessions SET last_seen=unixepoch()-86401")
    assert client.get("/tasks", headers=auth(session)).status_code == 401
    assert refresh(client, session).status_code == 401


def test_rotation_does_not_extend_session_lifetime(client, monkeypatch):
    body = credentials()
    provision(body)
    monkeypatch.setattr(identity, "SESSION_SECONDS", 120)
    first = login(client, body)
    deadline = first["session_expires_at"]
    monkeypatch.setattr(identity, "time", SimpleNamespace(time=lambda: deadline - 10))
    last = refresh(client, first).json()
    assert last["session_expires_at"] == deadline and last["expires_in"] == 10
    monkeypatch.setattr(identity, "time", SimpleNamespace(time=lambda: deadline))
    assert refresh(client, last).status_code == 401
    assert client.get("/auth/me", headers=auth(last)).status_code == 401


def test_login_rate_limit_is_persistent_and_redacted(identity_env):
    body = credentials()
    with TestClient(main.app) as client:
        provision(body)
        for _ in range(6):
            logged_in = login(client, body)
            assert client.post("/auth/logout", headers=auth(logged_in)).status_code == 200
        for _ in range(5):
            failed = client.post("/auth/login", json={"email": body["email"].upper(), "password": "wrong"})
            assert failed.status_code == 401
    with TestClient(main.app) as restarted:
        result = restarted.post("/auth/login", json=body, headers={"X-Forwarded-For": "192.0.2.1"})
        assert result.status_code == 429 and int(result.headers["Retry-After"]) > 0
        with main.database().transaction() as conn:
            assert conn.execute("SELECT COUNT(*) FROM security_events WHERE event='login.failed'").fetchone()[0] == 5
            assert conn.execute("SELECT COUNT(*) FROM security_events WHERE event='login.throttled'").fetchone()[0] == 1
            assert all(len(row[0]) == 64 for row in conn.execute("SELECT identifier_hash FROM rate_limit_events"))
            conn.execute("UPDATE rate_limit_events SET attempted_at=1")
        login(restarted, body)


def test_logout_during_workforce_run_fences_response_and_next_claim(client, monkeypatch):
    body = credentials()
    owner = provision(body)
    session = login(client, body)
    with main.database().transaction() as conn:
        for key in ("first", "second"):
            Tasks(conn, owner).create(Task(id=key, title=key, owner_id=owner, assigned_to="Writer"))

    def provider(*args):
        with main.database().transaction() as conn:
            identity.revoke(conn, owner)
        return {"status": "completed", "result": "private result", "agent": "Writer"}

    monkeypatch.setattr(main, "execute_agent", provider)
    result = client.post("/workforce/run", headers=auth(session))
    assert result.status_code == 401 and "private result" not in result.text
    with main.database().read() as conn:
        assert [task.status for task in Tasks(conn, owner).list()] == ["completed", "pending"]


def test_deactivation_revokes_live_device_and_pending_grants(client):
    body = credentials()
    owner = provision(body)
    headers = auth(login(client, body))
    with main.database().transaction() as conn:
        Tasks(conn, owner).create(Task(id="unspent", title="Hold", owner_id=owner, approval_status="approved"))
        token = identity.challenge(conn, owner, "reset")
    pairing = client.post("/computer/agent/pairing-codes", headers=headers).json()
    device = client.post("/computer/agent/pair", json={
        "device_id": str(uuid4()), "device_name": "Synthetic", "pairing_code": pairing["pairing_code"],
    }).json()
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/computer/agent/ws", headers=headers):
        pytest.fail("A customer session is not a device")
    device_auth = {"Authorization": "Bearer " + device["device_token"]}
    with client.websocket_connect("/computer/agent/ws", headers=device_auth) as ws:
        ws.send_json({"type": "agent_hello", "protocol_version": 1, "device_id": device["device_id"],
                      "capabilities": {}})
        assert ws.receive_json()["status"] == "connected"
        assert ws.receive_json()["type"] == "ping"
        assert client.post("/auth/deactivate", headers=headers, json={
            "current_password": body["password"],
        }).status_code == 200
        assert ws.receive_json()["type"] == "device_revoked"
        with pytest.raises(WebSocketDisconnect) as close:
            ws.receive_json()
        assert close.value.code == 4410
    with main.database().transaction() as conn:
        Customers(conn).update(owner, active=True)
        assert Tasks(conn, owner).get("unspent").approval_status == "awaiting_approval"
        assert identity.consume_challenge(conn, token, "reset") is None
    assert main.get_device_registry().authenticate_device(device["device_token"]) is None
    assert client.get("/auth/me", headers=headers).status_code == 401


def test_workspace_admin_and_platform_boundaries(identity_env):
    admin, user, other = credentials("operator"), credentials("member"), credentials("other")
    main.init_db()
    provision(admin)
    provision(user)
    provision(other, verified=False)
    with pytest.raises(ValueError):
        bootstrap(main.DATABASE, "other")
    bootstrap(main.DATABASE, "operator")
    with pytest.raises(ValueError):
        bootstrap(main.DATABASE, "member")
    with TestClient(main.app) as client:
        assert client.post("/auth/register", json={**credentials("new"), "role": "platform_admin"}).status_code == 422
        root, member, unrelated = [auth(login(client, account)) for account in (admin, user, other)]
        assert client.get("/admin/customers", headers=member).status_code == 403
        assert client.get("/workspace/audit", headers=member).status_code == 403
        assert client.get("/admin/customers", headers=root).status_code == 200
        assert client.get("/admin/customers?offset=99999999999999999999", headers=root).status_code == 422
        route = "/admin/customers/member"
        change = {"role": "workspace_admin", "current_password": admin["password"]}
        assert client.post(route + "/role", headers=member, json=change).status_code == 403
        assert client.post(route + "/role", headers=root, json={**change, "role": "platform_admin"}).status_code == 422
        assert client.post(route + "/role", headers=root, json={**change, "current_password": "wrong"}).status_code == 403
        assert client.post("/admin/customers/other/role", headers=root, json=change).status_code == 409
        assert client.post(route + "/role", headers=root, json=change).status_code == 200
        assert client.get("/tasks", headers=member).status_code == 401
        member = auth(login(client, user))
        assert client.get("/workspace/audit", headers=member).status_code == 200
        assert client.get("/admin/customers", headers=member).status_code == 403
        employee = {"name": "Archivist", "goal": "Record", "role": "Records"}
        for headers in (member, unrelated):
            assert client.post("/employees", headers=headers, json=employee).status_code == 200
        assert client.delete("/employees/Archivist", headers=unrelated).status_code == 403
        assert client.delete("/employees/Archivist", headers=member).status_code == 200
        assert client.get("/employees", headers=unrelated).json()["total_employees"] == 12
        for name in ("Developer", "QA Engineer", "Project Manager", "Marketer", "Sales"):
            assert client.delete(f"/employees/{name}", headers=member).status_code == 409
        project = client.post("/projects", headers=member, json={"name": "X", "goal": "Y"}).json()["project"]
        assert client.get("/projects/" + project["id"], headers=root).status_code == 404
        for active in (False, True):
            payload = {"active": active, "current_password": admin["password"]}
            assert client.post(route + "/status", headers=root, json=payload).status_code == 200
            assert client.get("/tasks", headers=member).status_code == 401
            assert client.post("/auth/login", json=user).status_code == (200 if active else 401)
        audit = client.get("/workspace/audit", headers=root).json()["changes"]
        assert {row["event"] for row in audit if row["resource_id"] == "member"} == {
            "admin.role.workspace_admin", "admin.deactivated", "admin.activated",
        }


def test_files_usage_and_session_isolation(client):
    one, two = credentials("a"), credentials("b")
    provision(one)
    provision(two)
    a, b = auth(login(client, one)), auth(login(client, two))
    payload = {"name": "notes.txt", "content_base64": base64.b64encode(b"Private").decode()}
    for invalid in ({**payload, "owner_id": "b"}, {**payload, "name": "../notes"}, {**payload, "content_base64": "!"}):
        assert client.post("/files", headers=a, json=invalid).status_code == 422
    result = client.post("/files", headers=a, json=payload)
    assert result.status_code == 201
    path = "/files/" + result.json()["id"]
    assert client.get(path, headers=a).content == b"Private"
    assert client.get("/files?owner_id=a", headers=b).json()["files"] == []
    assert client.get(path, headers=b).status_code == 404
    assert client.delete(path, headers=b).status_code == 404
    assert client.get(path, headers=a).status_code == 200
    assert client.delete(path, headers=a).status_code == 200
    assert client.get(path, headers=a).status_code == 404
    usage = client.get("/usage?owner_id=a", headers=b).json()["usage"]
    assert not any(row["method"] == "POST" for row in usage)
    assert any(row["route"] == "/files/{file_id}" for row in usage)
    session = client.get("/auth/sessions", headers=a).json()["sessions"][0]
    route = "/auth/sessions/" + session["id"]
    assert client.delete(route, headers=b).status_code == 404
    assert client.delete(route, headers=a).status_code == 200
    assert client.get("/tasks", headers=a).status_code == 401
    assert client.get("/tasks", headers=b).status_code == 200


def test_legacy_argon2_change_password_logout_all_and_deactivation(client):
    body = credentials()
    with main.database().transaction() as conn:
        Customers(conn).create("legacy", body["email"], password_hasher.hash(body["password"]))
    first, second = login(client, body), login(client, body)
    assert client.post("/auth/logout-all", headers=auth(first)).status_code == 200
    assert refresh(client, first).status_code == refresh(client, second).status_code == 401
    current = login(client, body)
    update = {"current_password": body["password"], "new_password": secrets.token_urlsafe(20)}
    assert client.post("/auth/change-password", json=update, headers=auth(current)).status_code == 200
    assert refresh(client, current).status_code == 401
    body["password"] = update["new_password"]
    updated = login(client, body)
    assert client.post("/auth/deactivate", headers=auth(updated), json={"current_password": body["password"]}).status_code == 200
    assert client.get("/auth/me", headers=auth(updated)).status_code == 401
    assert refresh(client, updated).status_code == 401
    assert client.post("/auth/login", json=body).status_code == 401


def test_http_limits_cors_redaction_and_class_separation(client, monkeypatch, caplog):
    response = client.get("/health", headers={"Origin": "https://external.invalid"})
    assert "access-control-allow-origin" not in response.headers
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "strict-transport-security" in response.headers
    caplog.set_level(logging.INFO, logger="nex.security")
    monkeypatch.setenv("NEX_CORS_ORIGINS", "*")
    with pytest.raises(ValueError):
        cors_origins()
    monkeypatch.setenv("NEX_CORS_ORIGINS", "https://workspace.test.invalid")
    assert cors_origins() == ["https://workspace.test.invalid"]
    body = credentials()
    provision(body)
    customer = auth(login(client, body))
    assert client.get("/", headers=customer).status_code == 401
    service = {"X-API-Key": os.environ["NEX_API_KEY"]}
    assert client.get("/", headers=service).status_code == 200
    assert client.get("/auth/me", headers=service).status_code == 401
    assert client.post("/auth/logout", headers={**customer, "Origin": "https://external.invalid"}).status_code == 403
    assert client.post("/auth/logout", headers={**customer, "Origin": "null"}).status_code == 403
    assert client.get("/auth/me", headers=customer).status_code == 200
    assert client.post("/auth/login", content=b"{}", headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.post("/auth/login", content=b"x"*20000).status_code == 413
    assert client.post("/auth/login", content=iter([b"x"*10000]*2)).status_code == 413
    invalid = client.post("/auth/register", json={**body, "password": "é"*40})
    assert invalid.status_code == 422
    invalid = client.post("/auth/login", json={**body, body["password"]: body["password"]})
    assert invalid.status_code == 422 and body["password"] not in invalid.text
    assert client.post("/admin/customers/untrusted-target/role", headers=customer,
                       json={"role": "customer", "current_password": body["password"]}).status_code == 403
    logged = "\n".join(record.getMessage() for record in caplog.records if record.name == "nex.security")
    assert "/admin/customers/{target}/role" in logged
    assert not any(value in logged for value in ("untrusted-target", *body.values(), *customer.values(), *service.values()))
    assert client.post("/auth/logout", headers={**customer, "Origin": "https://testserver"}).status_code == 200


def test_registration_and_key_configuration_fail_closed(identity_env, monkeypatch):
    monkeypatch.delenv("NEX_ALLOW_PUBLIC_REGISTRATION")
    with TestClient(main.app, root_path="/api") as client:
        body = credentials()
        provision(body)
        assert client.post("/api/auth/register", json=body).status_code == 403
        assert client.post("/api/auth/login", json=body).status_code == 200
        monkeypatch.setenv("NEX_RATE_LIMIT_SECRET", "short")
        assert client.post("/api/auth/login", json=body).status_code == 503
        monkeypatch.delenv("NEX_RATE_LIMIT_SECRET")
        monkeypatch.delenv("NEX_JWT_SECRET")
        assert client.post("/api/auth/login", json=body).status_code == 503


def test_v2_upgrade_and_current_restore_invalidate_grants(identity_env, tmp_path, monkeypatch):
    old, snap, target = [tmp_path / filename for filename in ("task1.db", "verified", "task2.db")]
    with monkeypatch.context() as previous:
        previous.setattr(schema, "REVISIONS", schema.REVISIONS[:2])
        with closing(sqlite3.connect(old)) as conn, atomic(conn):
            schema.install(conn)
            conn.execute("INSERT INTO customers(id,email,password_hash) VALUES ('a','a@test.invalid','unused')")
            conn.execute("INSERT INTO projects(id,name,goal,owner_id) VALUES ('p','P','G','a')")
    with pytest.raises(RuntimeError):
        Database(old).initialize()
    backup(old, snap)
    migrate(snap, target, approved=True)
    db = Database(target)
    with db.transaction() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == schema.VERSION
        assert conn.execute("SELECT owner_id FROM projects").fetchone()[0] == "a"
        assert Customers(conn).get("a")["email_verified_at"] is None
        session = identity.start_session(conn, "a")
        token = identity.challenge(conn, "a", "reset")
    backup(target, tmp_path / "snapshot")
    restore(tmp_path / "snapshot", tmp_path / "restored.db")
    with Database(tmp_path / "restored.db").transaction() as conn:
        assert identity.rotate(conn, session["refresh_token"]) is None
        assert identity.consume_challenge(conn, token, "reset") is None
        schema.verify_integrity(conn)
    with closing(sqlite3.connect(old)) as conn, atomic(conn):
        conn.execute("UPDATE customers SET role='platform_admin'")
    backup(old, tmp_path / "legacy_roles")
    with pytest.raises(ValueError, match="role requires review"):
        migrate(tmp_path / "legacy_roles", tmp_path / "unsafe.db", approved=True)
    assert not (tmp_path / "unsafe.db").exists()
