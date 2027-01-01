"""Export and permanent deletion, checked against every table that the schema has."""

import io
import json
import re
import time
import zipfile
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from starlette.websockets import WebSocketDisconnect

import account_data
import main
from database import atomic
from database.repositories import Customers
from database.schema import ACCOUNTING_TABLES, OWNED_TABLES, verify_integrity
from database.tasks import Tasks
from models import Task
from test_identity import auth, client, credentials, login, provision  # noqa: F401 (client is a fixture)

OWNED = {name for names in OWNED_TABLES.values() for name in names}
# Values that triggers check. Everything else is filled in by type.
FIXED = {
    "agents": {"name": "Helper", "paused": 0, "specialty": "writer", "retries": 1, "timeout_seconds": 30},
    "devices": {"status": "active", "revoked_at": None},
    "agent_devices": {"status": "active"},
    "approval_requests": {"status": "pending"},
    "pairing_codes": {"used_at": None},
    "sessions": {"revoked_at": None},
    "refresh_tokens": {"used_at": None},
    "account_tokens": {"used_at": None, "purpose": "reset"},
    "two_step_sign_in": {"enabled_at": None},
    "tasks": {"status": "pending", "approval_status": "approved", "run_id": None, "control": "active",
              "idempotency_key": None, "tool": None, "arguments": None},
    "organization_members": {"role": "owner"},
    "billing_checkout_sessions": {"status": "expired", "completed_at": None, "payment_provider": "mock"},
    "billing_subscriptions": {"status": "canceled", "payment_provider": "mock"},
    "billing_invoices": {"status": "paid", "payment_provider": "mock"},
    "billing_refunds": {"status": "requested", "payment_provider": "mock"},
    "billing_provider_operation_events": {
        "sequence": 1, "status": "prepared", "provider": "stripe", "operation": "subscription_cancel",
        "checkout_id": None, "refund_id": None, "network_attempts": 0, "provider_resource_id": None,
        "provider_event_id": None, "payload_sha256": None, "source": "application"},
}


@pytest.fixture(autouse=True)
def no_background_work(monkeypatch):
    # The worker would pick up the made-up rows and change them.
    monkeypatch.setattr(main.WorkflowWorker, "start", lambda self: None)


def fill(conn, owner, mark):
    """One row in every owned table, with a mark in every text and no gap in any reference."""
    conn.execute("PRAGMA ignore_check_constraints=ON")
    conn.execute("PRAGMA defer_foreign_keys=ON")
    conn.execute("""
        INSERT OR IGNORE INTO billing_plans(id,slug,name,description,amount_minor,currency,billing_interval,
            credits_per_period,seat_limit) VALUES ('PLAN','plan','Plan','',100,'USD','month',10,5)
    """)
    made = {"customers": {"id": owner}, "billing_plans": {"id": "PLAN"}}
    parents = {table: {row[2] for row in conn.execute(f"PRAGMA foreign_key_list({table})")} - {table, *made}
               for table in OWNED}
    while parents:
        table = min(name for name, needed in parents.items() if not needed & set(parents))
        del parents[table]
        row = {}
        for _, name, kind, _, _, key in conn.execute(f"PRAGMA table_info({table})"):
            value = f"{mark}-{table}-{name}"
            if kind == "INTEGER":
                # Numbered rows get their number from SQLite.
                value = None if key and name == "id" else 1
            elif kind == "REAL":
                value = 1.0
            elif name.endswith("_json") or name in ("dependencies", "payload", "capabilities", "permissions", "details"):
                value = "[]" if name == "dependencies" else json.dumps({"mark": value})
            elif kind == "BLOB":
                value = value.encode()
            row[name] = value
        for link in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall():
            if link[2] in made:
                row[link[3]] = made[link[2]][link[4]]
        if table == "task_dependencies":
            # Made by changing the task, as the application does.
            conn.execute("""INSERT INTO tasks(id,owner_id,title,assigned_to,dependencies)
                SELECT id||'-2',owner_id,title,assigned_to,json_array(id) FROM tasks WHERE owner_id=?""", (owner,))
            continue
        row |= FIXED.get(table, {}) | {"owner_id": owner}
        conn.execute(f"INSERT OR REPLACE INTO {table}({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                     list(row.values()))
        made[table] = dict(conn.execute(f"SELECT * FROM {table} WHERE owner_id=? ORDER BY rowid DESC", (owner,)).fetchone())
    conn.execute("PRAGMA ignore_check_constraints=OFF")


def count(conn, owner):
    return {table: conn.execute(f"SELECT count(*) FROM {table} WHERE owner_id=?", (owner,)).fetchone()[0]
            for table in sorted(OWNED)}


def filled(name):
    body = credentials(name)
    owner = provision(body)
    with closing(main.database().connect()) as conn, atomic(conn):
        fill(conn, owner, "MARK" + name)
    return body, owner


def leftovers(mark):
    """The mark in any file of the database, also where rows were deleted."""
    path = Path(main.DATABASE)
    return [file.name for file in path.parent.glob(path.name + "*") if mark.encode() in file.read_bytes()]


def delete(http, session, body, **changes):
    return http.post("/auth/delete", headers=auth(session), json={
        "current_password": body["password"], "email": body["email"]} | changes)


def test_every_table_with_an_owner_is_known():
    db = main.database()
    db.initialize()
    with db.read() as conn:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")]
        found = {table for table in tables
                 if "owner_id" in [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]}
        assert found == OWNED
        assert ACCOUNTING_TABLES | account_data.NOT_EXPORTED <= OWNED
        # Other columns that point to a person, beside the owner.
        people = {(table, row[3]) for table in tables for row in conn.execute(f"PRAGMA foreign_key_list({table})")
                  if row[2] == "customers" and row[3] != "owner_id"}
        assert people == {
            ("automation_permissions", "granted_by"), ("knowledge_permissions", "granted_by"),  # Always the owner.
            ("billing_refunds", "requested_by"),  # Accounting.
            ("billing_notifications", "recipient_id"), ("organization_invites", "accepted_by"),
            ("organization_members", "member_id"), ("ai_spending", "member_id"),
        }


def test_nothing_secret_can_reach_an_export():
    db = main.database()
    db.initialize()
    with db.read() as conn:
        suspicious = {name for table in OWNED - account_data.NOT_EXPORTED for name in account_data._columns(conn, table)
                      if re.search(r"hash|sha\d|digest|cipher|secret|password|credential|token|key|vector", name)}
    # Look at a new name here before adding it: everything in this list is given to the customer.
    assert suspicious == {
        "idempotency_key", "event_key", "scope_key", "citation_key",
        "input_tokens", "output_tokens", "max_output_tokens", "reserved_tokens", "tokens_used", "token_budget",
        "rate_limit_tokens_per_minute",
    }


def test_export_has_all_data_of_this_customer_only(client):
    body, owner = filled("member")
    filled("other")
    session = login(client, body)
    with main.database().transaction() as conn:
        conn.execute("DELETE FROM organization_members WHERE member_id=?", (owner,))  # One team for each person.
        conn.execute("UPDATE customer_files SET name='../../evil\\name?.txt',content=? WHERE owner_id=?", (b"\0\xff", owner))
        conn.execute("INSERT INTO organization_members(owner_id,organization_id,member_id,role) "
                     "SELECT owner_id,id,?,'member' FROM organizations WHERE owner_id='other'", (owner,))
    assert client.post("/auth/export", headers=auth(session), json={"current_password": "wrong"}).status_code == 403
    assert client.post("/auth/export", json={"current_password": body["password"]}).status_code == 401
    result = client.post("/auth/export", headers=auth(session), json={"current_password": body["password"]})
    assert result.status_code == 200, result.text
    assert result.headers["content-type"] == "application/zip" and result.headers["cache-control"] == "no-store"
    with zipfile.ZipFile(io.BytesIO(result.content)) as archive:
        assert archive.testzip() is None
        names = set(archive.namelist())
        assert {f"data/{table}.json" for table in OWNED - account_data.NOT_EXPORTED
                - {"organization_members", "team_shares"}} == {
            name for name in names if name.startswith("data/")}
        file = next(name for name in names if name.startswith("files/"))
        assert archive.read(file) == b"\0\xff" and file.count("/") == 2 and file.endswith("/_.._evil_name_.txt")
        account = json.loads(archive.read("account.json"))
        assert account["email"] == body["email"] and len(account["teams"]) == 1
        everything = b"".join(archive.read(name) for name in names).decode("utf-8", "replace")
        task = json.loads(archive.read("data/tasks.json"))[0]
        assert task["title"] == "MARKmember-tasks-title" and "owner_id" not in task
        assert json.loads(archive.read("data/workflows.json"))[0]["plan"] == {"mark": "MARKmember-workflows-plan_json"}
    # The name of the other team is the only thing from somebody else.
    assert set(re.findall(r"MARKother[\w-]*", everything)) == {"MARKother-organizations-name"}
    with main.database().read() as conn:
        hashed = conn.execute("SELECT password_hash FROM customers WHERE id=?", (owner,)).fetchone()[0]
    for secret in (body["password"], hashed, session["access_token"], session["refresh_token"],
                   "ciphertext", "token_hash", "key_sha256", "credential_hash"):
        assert secret not in everything


def test_exports_are_limited(client):
    body = credentials()
    provision(body)
    session = login(client, body)
    codes = [client.post("/auth/export", headers=auth(session), json={"current_password": body["password"]}).status_code
             for _ in range(6)]
    assert codes == [200] * 5 + [429]


def test_deletion_erases_one_customer_and_keeps_the_others_and_the_books(client, caplog):
    body, owner = filled("member")
    other_body, other = filled("other")
    with main.database().transaction() as conn:
        assert min(count(conn, owner).values()) > 0
        conn.execute("DELETE FROM organization_members WHERE member_id=?", (owner,))  # One team for each person.
        conn.execute("UPDATE organization_invites SET email=? WHERE owner_id='other'", (body["email"].upper(),))
        conn.execute("INSERT INTO organization_members(owner_id,organization_id,member_id,role) "
                     "SELECT owner_id,id,?,'member' FROM organizations WHERE owner_id='other'", (owner,))
        conn.execute("INSERT INTO billing_notifications(id,owner_id,recipient_id,kind,title,detail) "
                     "VALUES (?,'other',?,'k','MARKmember','d')", ("a" * 32, owner))
        before = count(conn, other)
    session, other_session = login(client, body), login(client, other_body)
    assert leftovers("MARKmember")
    assert delete(client, session, body).json() == {"status": "deleted"}
    with main.database().read() as conn:
        after = count(conn, owner)
        assert {table for table, rows in after.items() if rows} == ACCOUNTING_TABLES
        assert dict(conn.execute("SELECT * FROM customers WHERE id=?", (owner,)).fetchone()).items() >= {
            "email": "deleted-" + owner, "password_hash": "", "role": "customer", "is_active": 0,
            "email_verified_at": None}.items()
        left = count(conn, other)
        # Only what named the deleted person is gone, and the sign-in above added its own entries.
        changed = {table for table in OWNED if left[table] != before[table]}
        assert changed <= {"organization_members", "billing_notifications", "organization_invites",
                           "security_events", "sessions", "refresh_tokens", "api_usage"}
        assert not conn.execute("SELECT 1 FROM organization_members WHERE member_id=?", (owner,)).fetchone()
        assert not conn.execute("SELECT 1 FROM organization_invites").fetchone()
        assert not conn.execute("SELECT 1 FROM billing_notifications WHERE recipient_id=?", (owner,)).fetchone()
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is None
    found = "\n".join(re.findall(r"MARKmember-(\w+?)-", "\n".join(
        file.read_bytes().decode("latin-1") for file in Path(main.DATABASE).parent.glob("workforce.db*"))))
    assert set(found.split()) <= ACCOUNTING_TABLES
    assert not leftovers(body["email"])
    assert leftovers("MARKother")
    assert "Account deleted: member" in caplog.text and body["email"] not in caplog.text
    # The account is closed for good, and the address is free again.
    assert client.get("/auth/me", headers=auth(session)).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token": session["refresh_token"]}).status_code == 401
    assert client.post("/auth/login", json=body).status_code == 401
    assert client.get("/auth/me", headers=auth(other_session)).status_code == 200
    with main.database().transaction() as conn:
        Customers(conn).create("again", body["email"], "unused")


def test_words_of_deleted_documents_leave_the_search_index(client):
    body = credentials()
    provision(body)
    session = login(client, body)
    words = ["zebrafinch" + str(number) for number in range(300)]
    for number, word in enumerate(words):
        with main.database().transaction() as conn:
            conn.execute("INSERT INTO memory_records_fts(rowid,content) VALUES (?,?)", (10**6 + number, word))
            conn.execute("INSERT INTO memory_records_fts(memory_records_fts,rowid,content) VALUES ('delete',?,?)",
                         (10**6 + number, word))
    assert leftovers("zebrafinch")
    assert delete(client, session, body).status_code == 200
    assert not leftovers("zebrafinch")


def test_deletion_needs_the_password_and_the_address(client):
    body = credentials()
    provision(body)
    session = login(client, body)
    assert delete(client, session, body, current_password="wrong").status_code == 403
    assert delete(client, session, body, email="other@test.invalid").status_code == 409
    assert client.post("/auth/delete", json={"current_password": body["password"], "email": body["email"]}).status_code == 401
    assert client.get("/auth/me", headers=auth(session)).status_code == 200
    assert delete(client, session, body, email=body["email"].upper()).status_code == 200


def test_a_session_that_ended_meanwhile_cannot_delete(client, monkeypatch):
    import accounts
    body = credentials()
    provision(body)
    session = login(client, body)
    check = accounts.reauthenticate

    def then_sign_out(db, customer, *rest):
        check(db, customer, *rest)
        with db.transaction() as conn:
            accounts.identity.revoke(conn, customer["id"])

    monkeypatch.setattr(accounts, "reauthenticate", then_sign_out)
    assert delete(client, session, body).status_code == 401
    assert client.post("/auth/login", json=body).status_code == 200


def test_team_and_money_come_first(client):
    body = credentials()
    owner = provision(body)
    provision(credentials("other"))
    session = login(client, body)

    def change(*statements):
        with main.database().transaction() as conn:
            for statement in statements:
                conn.execute(statement)

    change("INSERT INTO organizations(id,owner_id,name) VALUES ('o','member','Team')",
           "INSERT INTO organization_members(owner_id,organization_id,member_id,role) VALUES ('member','o','member','owner')",
           "INSERT INTO organization_members(owner_id,organization_id,member_id,role) VALUES ('member','o','other','member')")
    result = delete(client, session, body)
    assert result.status_code == 409 and "team" in result.json()["detail"]
    change("DELETE FROM organization_members WHERE member_id='other'",
           """INSERT INTO billing_plans(id,slug,name,description,amount_minor,currency,billing_interval,credits_per_period,
              seat_limit) VALUES ('P','plan','Plan','',100,'USD','month',10,5)""",
           f"""INSERT INTO billing_checkout_sessions(id,owner_id,plan_id,payment_provider,expires_at)
              VALUES ('c','member','P','mock',{int(time.time()) + 600})""")
    result = delete(client, session, body)
    assert result.status_code == 409 and "payment" in result.json()["detail"]
    change("UPDATE billing_checkout_sessions SET status='cancelled'",
           """INSERT INTO billing_subscriptions(id,owner_id,plan_id,status,payment_provider,external_subscription_id,
              current_period_start,current_period_end) VALUES ('s','member','P','active','mock','stripe:sub_1',1,9999999999)""")
    result = delete(client, session, body)
    assert result.status_code == 409 and "plan" in result.json()["detail"]
    # Marked as cancelled here, but the payment provider never heard of it.
    change("UPDATE billing_subscriptions SET cancel_at_period_end=1")
    assert delete(client, session, body).status_code == 409
    event = """INSERT INTO billing_provider_operation_events(id,owner_id,provider,operation,subscription_id,sequence,
        idempotency_key_sha256,request_sha256,status,source,event_type) VALUES ('{0}','member','stripe','subscription_cancel',
        's',{1},'{2}','{2}','{3}','{4}','cancel')"""
    change(event.format("1" * 32, 1, "a" * 64, "prepared", "application"))
    assert delete(client, session, body).status_code == 409
    change(event.format("2" * 32, 2, "a" * 64, "pending", "synthetic_transport"))
    assert delete(client, session, body).status_code == 200
    with main.database().read() as conn:
        verify_integrity(conn)
        assert conn.execute("SELECT count(*) FROM billing_subscriptions WHERE owner_id=?", (owner,)).fetchone()[0] == 1


def test_administrators_delete_only_deactivated_accounts(client):
    admin, member, clerk = credentials("admin"), credentials("member"), credentials("clerk")
    provision(admin), provision(member), provision(clerk)
    with main.database().transaction() as conn:
        conn.execute("UPDATE customers SET role='platform_admin' WHERE id='admin'")
        conn.execute("UPDATE customers SET role='workspace_admin' WHERE id='clerk'")
    session = login(client, admin)

    def change(action, body, by=None, password=admin["password"], target="member"):
        return client.post(f"/admin/customers/{target}/{action}", headers=auth(by or session),
                           json={"current_password": password, **body})

    address = {"email": member["email"]}
    assert change("delete", address, by=login(client, clerk), password=clerk["password"]).status_code == 403
    assert change("delete", address).status_code == 409
    assert change("status", {"active": False}).status_code == 200
    assert change("delete", address, password="wrong").status_code == 403
    assert change("delete", {"email": clerk["email"]}).status_code == 409
    assert change("delete", address).status_code == 200
    assert change("delete", address).status_code == 404
    assert change("status", {"active": True}).status_code == 404
    assert change("role", {"role": "workspace_admin"}).status_code == 404
    assert change("delete", {"email": admin["email"]}, target="admin").status_code in (403, 409)
    assert delete(client, session, admin).status_code == 403
    listed = client.get("/admin/customers", headers=auth(session)).json()["customers"]
    assert [row["id"] for row in listed] == ["admin", "clerk"]
    with main.database().read() as conn:
        assert conn.execute("SELECT resource_id FROM audit_events WHERE event='admin.deleted'").fetchall()[0][0] == "member"


def test_a_failure_leaves_the_account_as_it_was(client, monkeypatch):
    body, owner = filled("member")
    session = login(client, body)
    with main.database().read() as conn:
        before = count(conn, owner)
    order = account_data._erase_order
    monkeypatch.setattr(account_data, "_erase_order", lambda conn: [*order(conn), "no_such_table"])
    response = delete(client, session, body)
    assert response.status_code == 500 and "no_such_table" not in response.text
    with main.database().read() as conn:
        after = count(conn, owner)
    assert {table for table in OWNED if after[table] < before[table]} == set()
    assert client.post("/auth/login", json=body).status_code == 200


def test_a_connected_computer_is_disconnected(client):
    body = credentials()
    provision(body)
    session = login(client, body)
    pairing = client.post("/computer/agent/pairing-codes", headers=auth(session)).json()
    device = client.post("/computer/agent/pair", json={
        "device_id": str(uuid4()), "device_name": "Synthetic", "pairing_code": pairing["pairing_code"],
    }).json()
    device_auth = {"Authorization": "Bearer " + device["device_token"]}
    with client.websocket_connect("/computer/agent/ws", headers=device_auth) as socket:
        socket.send_json({"type": "agent_hello", "protocol_version": 1, "device_id": device["device_id"],
                          "capabilities": {}})
        assert [socket.receive_json()["type"] for _ in range(2)][1] == "ping"
        assert delete(client, session, body).status_code == 200
        assert socket.receive_json()["type"] == "device_revoked"
        with pytest.raises(WebSocketDisconnect) as close:
            socket.receive_json()
        assert close.value.code == 4410
    assert main.get_device_registry().authenticate_device(device["device_token"]) is None


def test_work_that_ends_after_the_deletion_stores_nothing(client, monkeypatch):
    body = credentials()
    owner = provision(body)
    session = login(client, body)
    with main.database().transaction() as conn:
        Tasks(conn, owner).create(Task(id="late", title="Late", owner_id=owner, assigned_to="Writer"))
    calls = []

    def provider(*args, **kwargs):
        calls.append(1)
        account_data.delete(main.database(), owner, body["email"], lambda conn, account: None)
        return {"status": "completed", "result": "LATERESULT", "provider": "test"}

    monkeypatch.setattr(main, "execute_agent", provider)
    result = client.post("/tasks/late/execute", headers=auth(session))
    assert calls == [1] and result.status_code in (401, 404, 409)
    with main.database().read() as conn:
        assert not any(count(conn, owner).values())
    assert not leftovers("LATERESULT")
