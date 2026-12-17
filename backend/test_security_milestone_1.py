import json
import os
import sqlite3
import tempfile
import threading
import time

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient


# Importing main initializes its SQLite schema. Redirect that bootstrap to a
# temporary database so this test module can never touch a repository database.
_BOOTSTRAP_DIR = tempfile.TemporaryDirectory()
_BOOTSTRAP_DB = str(Path(_BOOTSTRAP_DIR.name) / "bootstrap.db")
_original_connect = sqlite3.connect


def _isolated_connect(*args, **kwargs):
    return _original_connect(_BOOTSTRAP_DB, **kwargs)


os.environ["NEX_ENV"] = "development"
os.environ["NEX_JWT_SECRET"] = (
    "test-secret-key-for-nex-ai-security-tests-only-123456"
)

with patch("sqlite3.connect", side_effect=_isolated_connect):
    import main


CUSTOMER_A = {
    "id": "CUSTOMER-A",
    "email": "a@test.local",
    "role": "customer",
    "is_active": 1,
}
CUSTOMER_B = {
    "id": "CUSTOMER-B",
    "email": "b@test.local",
    "role": "customer",
    "is_active": 1,
}


@pytest.fixture
def isolated_database():
    temp_dir = tempfile.TemporaryDirectory()
    original_database = main.DATABASE
    main.DATABASE = str(Path(temp_dir.name) / "workforce-test.db")

    try:
        main.init_db()
        connection = main.get_db()
        try:
            for customer in (CUSTOMER_A, CUSTOMER_B):
                connection.execute(
                    """
                    INSERT INTO customers
                        (id, email, password_hash, role, is_active)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        customer["id"],
                        customer["email"],
                        "not-used",
                        customer["role"],
                        customer["is_active"],
                    ),
                )
            connection.commit()
        finally:
            connection.close()

        yield
    finally:
        main.DATABASE = original_database
        temp_dir.cleanup()


def insert_project(project_id, owner_id, name="Private project"):
    connection = main.get_db()
    try:
        connection.execute(
            """
            INSERT INTO projects (id, name, goal, owner_id)
            VALUES (?, ?, ?, ?)
            """,
            (project_id, name, "Test goal", owner_id),
        )
        connection.commit()
    finally:
        connection.close()


def insert_task(
    task_id,
    owner_id,
    status="pending",
    approval_status="not_required",
    project_id=None,
    dependencies=None,
    assigned_to="Writer",
):
    connection = main.get_db()
    try:
        connection.execute(
            """
            INSERT INTO tasks
                (id, title, owner_id, status, approval_status,
                 project_id, assigned_to, dependencies)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                f"Task {task_id}",
                owner_id,
                status,
                approval_status,
                project_id,
                assigned_to,
                json.dumps(dependencies or []),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def get_task_row(task_id):
    connection = main.get_db()
    try:
        return connection.execute(
            """
            SELECT id, owner_id, status, approval_status, project_id
            FROM tasks
            WHERE id = ?
            """,
            (task_id,),
        ).fetchone()
    finally:
        connection.close()


def count_rows(table_name, task_id):
    connection = main.get_db()
    try:
        return connection.execute(
            f"SELECT COUNT(*) FROM {table_name} WHERE task_id = ?",
            (task_id,),
        ).fetchone()[0]
    finally:
        connection.close()


def completed_execution(*args, **kwargs):
    return {
        "status": "completed",
        "agent": "Writer",
        "provider": "mock",
        "result": "mock result",
    }


def test_awaiting_approval_task_cannot_execute(isolated_database):
    insert_task(
        "TASK-AWAITING",
        CUSTOMER_A["id"],
        approval_status="awaiting_approval",
    )

    with patch.object(
        main,
        "execute_agent",
        side_effect=completed_execution,
    ) as execute_agent:
        with pytest.raises(HTTPException) as exc_info:
            main.execute_task("TASK-AWAITING", CUSTOMER_A)

    assert exc_info.value.status_code == 409
    assert "approval" in str(exc_info.value.detail).lower()
    execute_agent.assert_not_called()

    row = get_task_row("TASK-AWAITING")
    assert row["status"] == "pending"
    assert row["approval_status"] == "awaiting_approval"
    assert count_rows("execution_history", "TASK-AWAITING") == 0


def test_approved_task_follows_normal_execution_path(isolated_database):
    insert_task(
        "TASK-APPROVED",
        CUSTOMER_A["id"],
        approval_status="awaiting_approval",
    )

    approved = main.approve_task("TASK-APPROVED", CUSTOMER_A)
    assert approved["message"] == "Task approved"
    assert approved["task"].status == "pending"
    assert approved["task"].approval_status == "approved"

    with patch.object(
        main,
        "execute_agent",
        side_effect=completed_execution,
    ) as execute_agent:
        result = main.execute_task("TASK-APPROVED", CUSTOMER_A)

    assert result["message"] == "Task executed successfully"
    assert result["task"].status == "completed"
    assert result["task"].approval_status == "approved"
    execute_agent.assert_called_once()

    row = get_task_row("TASK-APPROVED")
    assert row["status"] == "completed"
    assert row["approval_status"] == "approved"
    assert count_rows("execution_history", "TASK-APPROVED") == 1
    assert count_rows("agent_memory", "TASK-APPROVED") == 1


def test_task_not_requiring_approval_retains_execution_behavior(
    isolated_database,
):
    insert_task(
        "TASK-NORMAL",
        CUSTOMER_A["id"],
        approval_status="not_required",
    )

    with patch.object(
        main,
        "execute_agent",
        side_effect=completed_execution,
    ) as execute_agent:
        result = main.execute_task("TASK-NORMAL", CUSTOMER_A)

    assert result["message"] == "Task executed successfully"
    execute_agent.assert_called_once()
    assert get_task_row("TASK-NORMAL")["status"] == "completed"


def test_unknown_approval_state_fails_closed(isolated_database):
    with pytest.raises(sqlite3.IntegrityError):
        insert_task("TASK-UNKNOWN-APPROVAL", CUSTOMER_A["id"],
                    approval_status="unexpected_approval_state")
    # Simulate corruption on a separate connection to test defense in depth.
    insert_task("TASK-UNKNOWN-APPROVAL", CUSTOMER_A["id"])
    with main.database().transaction() as conn:
        conn.execute("PRAGMA ignore_check_constraints=ON")
        conn.execute("UPDATE tasks SET approval_status='unexpected_approval_state'")

    with patch.object(
        main,
        "execute_agent",
        side_effect=completed_execution,
    ) as execute_agent:
        with pytest.raises(HTTPException) as exc_info:
            main.execute_task("TASK-UNKNOWN-APPROVAL", CUSTOMER_A)

    assert exc_info.value.status_code == 409
    execute_agent.assert_not_called()
    assert get_task_row("TASK-UNKNOWN-APPROVAL")["status"] == "pending"


def test_unauthorized_customer_cannot_approve_or_execute_task(
    isolated_database,
):
    insert_task(
        "TASK-B",
        CUSTOMER_B["id"],
        approval_status="awaiting_approval",
    )

    with patch.object(
        main,
        "execute_agent",
        side_effect=completed_execution,
    ) as execute_agent:
        with pytest.raises(HTTPException) as approve_error:
            main.approve_task("TASK-B", CUSTOMER_A)

        with pytest.raises(HTTPException) as execute_error:
            main.execute_task("TASK-B", CUSTOMER_A)

    assert approve_error.value.status_code == 404
    assert execute_error.value.status_code == 404
    execute_agent.assert_not_called()

    row = get_task_row("TASK-B")
    assert row["status"] == "pending"
    assert row["approval_status"] == "awaiting_approval"


def test_concurrent_attempts_cannot_bypass_pending_approval(
    isolated_database,
):
    insert_task(
        "TASK-CONCURRENT-AWAITING",
        CUSTOMER_A["id"],
        approval_status="awaiting_approval",
    )

    def attempt_execution():
        try:
            main.execute_task("TASK-CONCURRENT-AWAITING", CUSTOMER_A)
        except HTTPException as exc:
            return exc.status_code
        except Exception as exc:
            return type(exc).__name__
        return 200

    with patch.object(
        main,
        "execute_agent",
        side_effect=completed_execution,
    ) as execute_agent:
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _: attempt_execution(), range(8)))

    assert results == [409] * 8
    execute_agent.assert_not_called()

    row = get_task_row("TASK-CONCURRENT-AWAITING")
    assert row["status"] == "pending"
    assert row["approval_status"] == "awaiting_approval"


def test_concurrent_approved_execution_runs_only_once(isolated_database):
    insert_task(
        "TASK-CONCURRENT-APPROVED",
        CUSTOMER_A["id"],
        approval_status="approved",
    )

    call_count = 0
    call_lock = threading.Lock()

    def slow_execution(*args, **kwargs):
        nonlocal call_count
        with call_lock:
            call_count += 1
        time.sleep(0.05)
        return completed_execution()

    def attempt_execution():
        try:
            main.execute_task("TASK-CONCURRENT-APPROVED", CUSTOMER_A)
        except HTTPException as exc:
            return exc.status_code
        except Exception as exc:
            return type(exc).__name__
        return 200

    with patch.object(main, "execute_agent", side_effect=slow_execution):
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _: attempt_execution(), range(8)))

    assert results.count(200) == 1
    assert results.count(409) == 7
    assert call_count == 1
    assert get_task_row("TASK-CONCURRENT-APPROVED")["status"] == "completed"
    assert count_rows("execution_history", "TASK-CONCURRENT-APPROVED") == 1


def test_workforce_runner_enforces_approval_and_preserves_blocked_task(
    isolated_database,
):
    insert_task(
        "TASK-WORKFORCE-AWAITING",
        CUSTOMER_A["id"],
        approval_status="awaiting_approval",
    )
    insert_task(
        "TASK-WORKFORCE-APPROVED",
        CUSTOMER_A["id"],
        approval_status="approved",
    )

    with patch.object(
        main,
        "execute_agent",
        side_effect=completed_execution,
    ) as execute_agent:
        result = main.run_workforce(CUSTOMER_A)

    assert "TASK-WORKFORCE-APPROVED" in result["executed"]
    assert "TASK-WORKFORCE-AWAITING" not in result["executed"]
    assert "TASK-WORKFORCE-AWAITING" in result["blocked"]
    execute_agent.assert_called_once()

    awaiting_row = get_task_row("TASK-WORKFORCE-AWAITING")
    assert awaiting_row["status"] == "pending"
    assert awaiting_row["approval_status"] == "awaiting_approval"


def test_customer_cannot_access_another_customers_task(isolated_database):
    insert_task("TASK-A", CUSTOMER_A["id"])
    insert_task("TASK-B", CUSTOMER_B["id"])

    task = main.get_task("TASK-A", CUSTOMER_A)
    assert task.id == "TASK-A"

    with pytest.raises(HTTPException) as exc_info:
        main.get_task("TASK-B", CUSTOMER_A)

    assert exc_info.value.status_code == 404


def test_customer_cannot_access_another_customers_project(isolated_database):
    insert_project("PROJECT-A", CUSTOMER_A["id"])
    insert_project("PROJECT-B", CUSTOMER_B["id"])

    project = main.get_project("PROJECT-A", CUSTOMER_A)
    assert project["project"]["id"] == "PROJECT-A"

    with pytest.raises(HTTPException) as exc_info:
        main.get_project("PROJECT-B", CUSTOMER_A)

    assert exc_info.value.status_code == 404


def test_cross_customer_project_task_references_do_not_leak(isolated_database):
    insert_project("PROJECT-A", CUSTOMER_A["id"])
    insert_project("PROJECT-B", CUSTOMER_B["id"])
    insert_task(
        "TASK-A",
        CUSTOMER_A["id"],
        project_id="PROJECT-A",
    )
    with pytest.raises(sqlite3.IntegrityError):
        insert_task("TASK-B-CROSS-REFERENCE", CUSTOMER_B["id"], project_id="PROJECT-A")
    insert_task("TASK-B-CROSS-REFERENCE", CUSTOMER_B["id"], project_id="PROJECT-B")

    projects = main.get_projects(CUSTOMER_A)
    assert len(projects["projects"]) == 1
    assert projects["projects"][0]["total_tasks"] == 1

    project = main.get_project("PROJECT-A", CUSTOMER_A)
    assert project["total_tasks"] == 1
    assert [task.id for task in project["tasks"]] == ["TASK-A"]
    assert "TASK-B-CROSS-REFERENCE" not in str(project)


def test_execution_history_is_tenant_scoped(isolated_database):
    insert_task("TASK-A", CUSTOMER_A["id"])
    insert_task("TASK-B", CUSTOMER_B["id"])

    connection = main.get_db()
    try:
        connection.execute(
            """
            INSERT INTO execution_history
                (owner_id, task_id, agent, attempt, status, result)
            VALUES ('CUSTOMER-A', 'TASK-A', 'Researcher', 1, 'completed', 'A result')
            """
        )
        connection.execute(
            """
            INSERT INTO execution_history
                (owner_id, task_id, agent, attempt, status, result)
            VALUES ('CUSTOMER-B', 'TASK-B', 'Researcher', 1, 'completed', 'B result')
            """
        )
        connection.commit()
    finally:
        connection.close()

    task_history = main.get_task_history("TASK-A", CUSTOMER_A)
    assert task_history["total_executions"] == 1
    assert task_history["history"][0]["result"] == "A result"

    with pytest.raises(HTTPException) as exc_info:
        main.get_task_history("TASK-B", CUSTOMER_A)
    assert exc_info.value.status_code == 404

    agent_history = main.get_agent_history("Researcher", CUSTOMER_A)
    assert agent_history["total_executions"] == 1
    assert agent_history["history"][0]["task_id"] == "TASK-A"
    assert "B result" not in str(agent_history)


def test_agent_memory_is_tenant_scoped(isolated_database):
    insert_task("TASK-A", CUSTOMER_A["id"])
    insert_task("TASK-B", CUSTOMER_B["id"])

    connection = main.get_db()
    try:
        connection.execute(
            """
            INSERT INTO agent_memory (owner_id, agent, task_id, memory)
            VALUES ('CUSTOMER-A', 'Researcher', 'TASK-A', 'A memory')
            """
        )
        connection.execute(
            """
            INSERT INTO agent_memory (owner_id, agent, task_id, memory)
            VALUES ('CUSTOMER-B', 'Researcher', 'TASK-B', 'B memory')
            """
        )
        connection.commit()
    finally:
        connection.close()

    memories = main.get_agent_memory_endpoint("Researcher", CUSTOMER_A)
    assert memories["total_memories"] == 1
    assert memories["memories"][0]["memory"] == "A memory"
    assert "B memory" not in str(memories)


def test_task_id_collision_cannot_overwrite_another_owner_or_ownerless_task(
    isolated_database,
):
    insert_task("TASK-OWNER-B", CUSTOMER_B["id"])

    with pytest.raises(sqlite3.IntegrityError):
        insert_task("TASK-OWNERLESS", None)
    insert_task("TASK-OWNER-A", CUSTOMER_A["id"])

    for task_id in ("TASK-OWNER-B", "TASK-OWNER-A"):
        conflicting_task = main.Task(
            id=task_id,
            title="Unauthorized overwrite",
            owner_id=CUSTOMER_A["id"],
        )

        with pytest.raises(sqlite3.IntegrityError):
            main.save_task(conflicting_task)

    connection = main.get_db()
    try:
        owner_b_row = connection.execute(
            """
            SELECT title, owner_id
            FROM tasks
            WHERE id = 'TASK-OWNER-B'
            """
        ).fetchone()
        ownerless_row = connection.execute(
            """
            SELECT title, owner_id
            FROM tasks
            WHERE id = 'TASK-OWNERLESS'
            """
        ).fetchone()
    finally:
        connection.close()

    assert owner_b_row["title"] == "Task TASK-OWNER-B"
    assert owner_b_row["owner_id"] == CUSTOMER_B["id"]
    assert ownerless_row is None
    assert main.get_task("TASK-OWNER-A", CUSTOMER_A).title == "Task TASK-OWNER-A"


def test_client_supplied_owner_id_cannot_override_authenticated_owner(
    isolated_database,
):
    planned_tasks = [
        {
            "title": "First task",
            "description": "First task",
            "assigned_to": "Writer",
            "dependencies": [],
        },
        {
            "title": "Second task",
            "description": "Second task",
            "assigned_to": "Writer",
            "dependencies": [1],
        },
        {
            "title": "Third task",
            "description": "Third task",
            "assigned_to": "Writer",
            "dependencies": [1, 2],
        },
    ]

    token = main.create_access_token(CUSTOMER_A["id"])
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(main.app) as client:
        with patch.object(
            main,
            "generate_plan",
            return_value=json.dumps(planned_tasks),
        ):
            response = client.post(
                "/plan",
                json={
                    "goal": "Verify authenticated ownership",
                    "owner_id": CUSTOMER_B["id"],
                },
                headers=headers,
            )

    assert response.status_code == 200, response.text
    created_tasks = response.json()["plan"]["tasks"]
    assert created_tasks
    assert all(task["owner_id"] == CUSTOMER_A["id"] for task in created_tasks)
    assert all(task["owner_id"] != CUSTOMER_B["id"] for task in created_tasks)

    connection = main.get_db()
    try:
        rows = connection.execute(
            "SELECT owner_id FROM tasks ORDER BY id"
        ).fetchall()
    finally:
        connection.close()

    assert rows
    assert all(row["owner_id"] == CUSTOMER_A["id"] for row in rows)


def test_public_health_response_does_not_disclose_global_task_data(
    isolated_database,
):
    insert_task("TASK-A", CUSTOMER_A["id"])
    insert_task("TASK-B", CUSTOMER_B["id"])

    with TestClient(main.app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}

    serialized = response.text
    assert "tasks" not in serialized.lower()
    assert "total_tasks" not in serialized.lower()
    assert CUSTOMER_A["id"] not in serialized
    assert CUSTOMER_B["id"] not in serialized


def test_employees_endpoints_require_authentication(isolated_database):
    with TestClient(main.app) as client:
        assert client.get("/employees").status_code == 401
        assert client.post(
            "/employees",
            json={"name": "Rogue", "role": "Test", "goal": "Test"},
        ).status_code == 401


def test_plan_rejects_empty_goal_cycles_and_invalid_agents(isolated_database):
    token = main.create_access_token(CUSTOMER_A["id"])
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(main.app) as client:
        empty_res = client.post("/plan", json={"goal": "   "}, headers=headers)
        assert empty_res.status_code == 422

        cyclic_plan = [
            {"title": "T1", "description": "D1", "assigned_to": "Researcher", "dependencies": [2]},
            {"title": "T2", "description": "D2", "assigned_to": "Analyst", "dependencies": [1]},
            {"title": "T3", "description": "D3", "assigned_to": "Writer", "dependencies": []},
        ]
        with patch.object(main, "generate_plan", return_value=json.dumps(cyclic_plan)):
            cycle_res = client.post("/plan", json={"goal": "Test cycle"}, headers=headers)
        assert cycle_res.status_code == 200
        assert cycle_res.json()["status"] == "planning_failed"

        invalid_agent_plan = [
            {"title": "T1", "description": "D1", "assigned_to": "Hacker", "dependencies": []},
            {"title": "T2", "description": "D2", "assigned_to": "Analyst", "dependencies": [1]},
            {"title": "T3", "description": "D3", "assigned_to": "Writer", "dependencies": [2]},
        ]
        with patch.object(main, "generate_plan", return_value=json.dumps(invalid_agent_plan)):
            agent_res = client.post("/plan", json={"goal": "Test agent"}, headers=headers)
        assert agent_res.status_code == 200
        assert agent_res.json()["status"] == "planning_failed"

        fenced_plan = "```json\n" + json.dumps([
            {"title": "T1", "description": "D1", "assigned_to": "Researcher", "dependencies": []},
            {"title": "T2", "description": "D2", "assigned_to": "Analyst", "dependencies": [1]},
            {"title": "T3", "description": "D3", "assigned_to": "Writer", "dependencies": [1, 2]},
        ]) + "\n```"
        with patch.object(main, "generate_plan", return_value=fenced_plan):
            ok_res = client.post("/plan", json={"goal": "Test fenced"}, headers=headers)
        assert ok_res.status_code == 200
        assert ok_res.json()["status"] == "plan_created"
        assert len(ok_res.json()["plan"]["tasks"]) == 3
