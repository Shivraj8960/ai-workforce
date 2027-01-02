"""Regression coverage for the two protocols sharing the same HTTP service."""

import json
import os
import uuid

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import main
import phase4_agent
from database.repositories import Customers
from migrations import payload_hash
from test_vision_engine import screenshot_bytes
from workforce.store import Workforce


@pytest.fixture
def clients(identity_env):
    main.init_db()
    with main.database().transaction() as conn:
        for owner in ("a", "b"):
            Customers(conn).create(owner, f"{owner}@test.invalid", "unused")
    client = TestClient(main.app, base_url="https://testserver")
    bearer = {"Authorization": f"Bearer {main.create_access_token('a')}"}
    trusted = {**bearer, "X-API-Key": os.environ["NEX_API_KEY"]}
    try:
        yield client, bearer, trusted
    finally:
        client.close()


def pair(client, headers):
    response = client.post("/computer/agent/devices", headers=headers,
                           json={"name": "Synthetic", "permissions": ["capture_screen"]})
    assert response.status_code == 201
    data = response.json()
    return data["device"]["id"], data["device_credential"]


def test_shared_paths_isolate_device_registries_envelopes_and_sessions(clients, monkeypatch):
    client, bearer, trusted = clients
    devices = "/computer/agent/devices"
    monkeypatch.setattr(phase4_agent, "AGENT_PAIRINGS_PER_HOUR", 1)
    for headers in (bearer, {"X-API-Key": trusted["X-API-Key"]}):
        assert client.post(devices, headers=headers, json={"name": "test"}).status_code == 401
    device, credential = pair(client, trusted)
    assert client.post(devices, headers=trusted, json={"name": "again"}).status_code == 429
    code = client.post("/computer/agent/pairing-codes", headers=bearer).json()["pairing_code"]
    release = client.post("/computer/agent/pair", json={
        "pairing_code": code, "device_name": "Release", "device_id": str(uuid.uuid4())
    }).json()
    assert [d["device_id"] for d in client.get(devices, headers=bearer).json()["devices"]] == [release["device_id"]]
    assert [d["id"] for d in client.get(devices, headers=trusted).json()["devices"]] == [device]
    assert client.get(devices + "?protocol=phase4", headers=bearer).status_code == 401
    path = f"{devices}/{device}/commands"
    body = {"action": "capture_screen", "payload": {}, "client_request_id": uuid.uuid4().hex}
    assert client.post(path, headers=bearer, json=body).status_code == 401
    assert client.post(path, headers=trusted, json={**body, "parameters": {}}).status_code == 422
    assert client.post(path, headers=bearer, json={"action": "capture_screen"}).status_code == 404
    assert client.post(f"{devices}/{release['device_record_id']}/commands",
                       headers=trusted, json=body).status_code == 404
    other = {**trusted, "Authorization": f"Bearer {main.create_access_token('b')}"}
    assert client.post(path, headers=other, json=body).status_code == 404
    assert client.get(devices, headers=other).json()["devices"] == []
    with pytest.raises(WebSocketDisconnect) as denied:
        with client.websocket_connect("/computer/agent/ws", headers={
            "Authorization": f"Bearer {credential}"
        }):
            pytest.fail("Phase 4 credential accepted by the release protocol")
    assert denied.value.code == 4401
    with client.websocket_connect(f"wss://testserver/computer/agent/ws/{device}") as ws:
        ws.send_json({"type": "authenticate", "credential": release["device_token"]})
        assert ws.receive()["code"] == 1008
    assert client.post("/auth/logout", headers=bearer).status_code == 200
    assert client.get(devices, headers=trusted).status_code == 401


def test_observation_is_binary_device_only_bound_to_one_live_capture(clients, monkeypatch):
    client, bearer, trusted = clients
    device, credential = pair(client, trusted)
    command = str(uuid.uuid4())
    path = f"/computer/agent/devices/{device}/commands/{command}/observation"
    headers = {"Content-Type": "application/octet-stream", "X-Device-Credential": credential}
    image = screenshot_bytes()
    assert client.post(path, content=image, headers=bearer).status_code == 401
    assert client.post(path, content=image, headers={**headers, **trusted}).status_code == 401
    assert client.post(path, headers={"X-Device-Credential": credential}, json={}).status_code == 415
    assert client.post(path, headers=headers, content=image).status_code == 404
    assert client.post("/computer/agent/devices", headers=trusted, content=image).status_code == 415
    with main.database().transaction() as conn:
        conn.execute("UPDATE agent_devices SET status='connected' WHERE id=?", (device,))
        conn.execute("""
            INSERT INTO agent_commands(id,owner_id,device_id,client_request_id,action,payload,
                                       status,created_at,updated_at,deadline_at)
            VALUES(?,'a',?,'capture','capture_screen','{}','executing','2025','2025','2099')
        """, (command, device))
        conn.execute("""
            INSERT INTO agent_approvals(id,owner_id,command_id,token_hash,payload_hash,status,expires_at,created_at)
            VALUES('approval','a',?,'unused',?,'approved','2099','2025')
        """, (command, payload_hash("capture_screen", {}, device)))
    monkeypatch.setattr(phase4_agent, "DESKTOP_EXECUTION_ENABLED", True)
    monkeypatch.setenv("NEX_VISION_PROVIDER", "mock")
    assert client.post(path, headers={**headers, "X-Device-Credential": uuid.uuid4().hex},
                       content=image).status_code == 404
    assert client.post(path, headers=headers, content=image).status_code == 201
    assert client.post(path, headers=headers, content=image).status_code == 404
    with main.database().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM computer_observations WHERE owner_id='a'").fetchone()[0] == 1


def test_stop_and_deactivation_invalidate_both_protocols(clients):
    client, bearer, trusted = clients
    device, _ = pair(client, trusted)
    assert client.post("/computer/agent/emergency-stop", headers=bearer, json={}).status_code == 200
    assert client.get("/computer/agent/status", headers=bearer).json()["emergency_stop"]
    assert client.post("/computer/agent/emergency-stop/reset", headers=bearer).status_code == 401
    assert client.post("/computer/agent/emergency-resume", headers=bearer).status_code == 200
    with main.database().read() as conn:
        assert phase4_agent._agent_safety_stopped(conn, "a")
        assert not phase4_agent._agent_safety_stopped(conn, "b")
    assert client.post("/computer/agent/emergency-stop/reset", headers=trusted).status_code == 200
    with main.database().transaction() as conn:
        assert not phase4_agent._agent_safety_stopped(conn, "a")
        conn.execute("UPDATE customers SET is_active=0 WHERE id='a'")
        assert conn.execute("SELECT status FROM agent_devices WHERE id=?", (device,)).fetchone()[0] == "revoked"
    assert client.get("/computer/agent/approvals", headers=trusted).status_code == 401


def test_stop_rolls_back_both_protocols_if_audit_fails(clients, monkeypatch):
    client, bearer, _ = clients

    def fail_audit(*args, **kwargs):
        raise RuntimeError("Synthetic audit failure")

    monkeypatch.setattr(phase4_agent, "_agent_audit", fail_audit)
    response = client.post("/computer/agent/emergency-stop", headers=bearer, json={})
    assert response.status_code == 500 and "Synthetic" not in response.text
    assert not client.get("/computer/agent/status", headers=bearer).json()["emergency_stop"]
    with main.database().read() as conn:
        assert not phase4_agent._agent_safety_stopped(conn, "a")
        assert not conn.execute("SELECT 1 FROM automation_audit_events WHERE event='emergency_stop'").fetchone()


def test_phase4_plan_roles_are_tenant_local_and_never_grant_tools(clients, monkeypatch):
    client, bearer, _ = clients
    roles = ["Planner", "Computer Agent", "Reviewer"]
    monkeypatch.setattr(main, "generate_plan", lambda goal, observe: json.dumps([
        {"title": name, "description": goal, "assigned_to": name, "dependencies": []}
        for name in roles
    ]))
    response = client.post("/plan", headers=bearer, json={"goal": "Describe the proposed interaction"})
    assert [task["assigned_to"] for task in response.json()["plan"]["tasks"]] == roles
    with main.database().read() as conn:
        profiles = {p["name"]: p for p in Workforce(conn, "a").profiles()}
        for role in roles[:2]:
            assert profiles[role]["permissions"] == []
        assert len(Workforce(conn, "b").profiles()) == 11
        assert conn.execute("SELECT count(*) FROM agent_commands").fetchone()[0] == 0
