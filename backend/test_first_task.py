"""The guide for a customer's first piece of work."""

import json

import pytest

import first_task
import main
from agent_executor import FAILURES
from test_identity import client  # noqa: F401 (fixture)
from test_team import Person, execute
from workforce import planning

SPECIALISTS = ["Analyst", "Designer", "Developer", "Marketer", "Project Manager", "Researcher", "Reviewer", "Sales", "Writer"]


@pytest.fixture
def ann(client, monkeypatch):  # noqa: F811
    """A new customer on a server with a model of its own."""
    for name in ("NEX_AI_FALLBACKS", "NEX_AI_MODEL_METADATA", "NEX_AI_MONTHLY_LIMIT_USD", "NEX_AI_CUSTOMER_PROVIDERS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
    return Person(client, "ann")


def guide(person):
    return person("GET", "/first-task")


def start(person, objective=first_task.EXAMPLES[0]["objective"]):
    return person("POST", "/workflows/analyze", {"objective": objective}, 201)["workflow"]["id"]


def status(workflow, value):
    execute("UPDATE workflows SET status=?,completed_at=CASE WHEN ?='completed' THEN unixepoch() END WHERE id=?",
            value, value, workflow)


def external(monkeypatch):
    monkeypatch.setenv("NEX_AI_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")


def test_a_new_customer_sees_the_guide_with_examples(ann, client):  # noqa: F811
    data = guide(ann)
    assert data == {"show": True, "customer": ann.id,
                    "model": {"ready": True, "problem": None, "message": None},
                    "work": None, "file": None, "examples": first_task.EXAMPLES}
    assert client.get("/first-task").status_code == 401


@pytest.mark.parametrize("example", first_task.EXAMPLES, ids=lambda item: item["label"])
def test_every_example_makes_a_small_plan_with_a_file(example):
    analysis = planning.analyze_objective(example["objective"])
    assert not analysis["missing_information"] and not analysis["constraints"]
    plan = planning.build_plan(example["objective"], analysis, SPECIALISTS,
                               {name: {"specialty": name.casefold().replace(" ", "_")} for name in SPECIALISTS})
    assert [item.format for task in plan.tasks for item in task.deliverables] == [example["format"]]
    assert len(plan.tasks) <= 3


def test_work_is_followed_from_plan_to_file(ann):
    workflow = start(ann)
    assert guide(ann)["work"] == {"id": workflow, "status": "draft", "approval_expired": False,
                                  "objective": first_task.EXAMPLES[0]["objective"]}
    ann("POST", f"/workflows/{workflow}/approve")
    assert guide(ann)["work"]["status"] == "approved"
    execute("UPDATE workflows SET approved_until=unixepoch()-1 WHERE id=?", workflow)
    assert guide(ann)["work"]["approval_expired"] is True
    for value in ("running", "paused", "failed", "stopped"):
        status(workflow, value)
        data = guide(ann)
        assert data["show"] and data["work"]["status"] == value and data["file"] is None


def test_a_cancelled_plan_does_not_count(ann):
    first, second = start(ann), start(ann)
    execute("UPDATE workflows SET created_at=created_at-5 WHERE id=?", first)
    assert guide(ann)["work"]["id"] == second
    status(second, "cancelled")
    assert guide(ann)["work"]["id"] == first
    status(first, "cancelled")
    assert guide(ann)["work"] is None


def test_plans_made_in_the_same_second_keep_their_order(ann):
    first, second = start(ann), start(ann)
    execute("UPDATE workflows SET created_at=1 WHERE id IN (?,?)", first, second)
    assert guide(ann)["work"]["id"] == second


def test_the_newest_plan_counts(ann):
    first, second = start(ann), start(ann)
    execute("UPDATE workflows SET created_at=created_at-5 WHERE id=?", second)
    assert guide(ann)["work"]["id"] == first


def test_the_file_belongs_to_the_finished_work(ann):
    ann.project("Running")
    execute("UPDATE workflows SET status='running'")
    execute("UPDATE workflow_deliverables SET created_at=1")
    ann.project("Finished")
    execute("UPDATE workflows SET completed_at=unixepoch() WHERE status='completed'")
    assert guide(ann)["file"]["name"] == "Finished.md"


def test_the_finished_file_can_be_downloaded(ann):
    ann.project()
    execute("UPDATE workflows SET completed_at=unixepoch()")
    start(ann)  # A second plan does not hide the result of the first.
    data = guide(ann)
    assert data["show"] and data["work"]["status"] == "completed"
    assert data["file"]["name"] == "Launch.md"
    assert ann("GET", data["file"]["download"]) == b"# Plan"
    execute("UPDATE workflow_deliverables SET accepted=0")
    assert guide(ann)["file"] is None


def test_work_without_a_file_is_finished_too(ann):
    workflow = start(ann)
    status(workflow, "completed")
    data = guide(ann)
    assert data["show"] and data["work"]["status"] == "completed" and data["file"] is None


def test_the_guide_goes_away_with_experience(ann):
    ann.project()
    execute("UPDATE workflows SET completed_at=unixepoch()-6*86400")
    assert guide(ann)["show"]
    execute("UPDATE workflows SET completed_at=unixepoch()-8*86400")
    assert guide(ann) == {"show": False}
    execute("UPDATE workflows SET completed_at=unixepoch()")
    ann.project("Second")
    assert guide(ann) == {"show": False}


def test_nobody_sees_the_work_of_somebody_else(ann, client):  # noqa: F811
    ben = Person(client, "ben")
    ann.project()
    execute("UPDATE workflows SET completed_at=unixepoch()")
    data = guide(ben)
    assert data["show"] and data["work"] is None and data["file"] is None
    start(ann)
    assert guide(ben)["work"] is None


def test_an_outside_provider_needs_permission_first(ann, monkeypatch):
    external(monkeypatch)
    model = guide(ann)["model"]
    assert model["ready"] is False and model["problem"] == "permission"
    settings = ann("GET", "/knowledge/settings")["settings"]
    ann("PUT", "/knowledge/settings", {
        "memory_retention_days": settings.get("memory_retention_days") or 365,
        "document_retention_days": settings.get("document_retention_days") or 365,
        "external_context_allowed": True, "confirm_external_sharing": True})
    assert guide(ann)["model"] == {"ready": True, "problem": None, "message": None}


def test_no_model_at_all(ann, monkeypatch):
    external(monkeypatch)
    monkeypatch.delenv("OPENAI_API_KEY")
    model = guide(ann)["model"]
    assert model["ready"] is False and model["problem"] == "model"
    assert "AI Models" in model["message"]


def test_other_reasons_keep_their_own_words(ann, monkeypatch):
    external(monkeypatch)
    execute("INSERT OR IGNORE INTO knowledge_settings(owner_id) VALUES (?)", ann.id)
    execute("UPDATE knowledge_settings SET external_context_allowed=1 WHERE owner_id=?", ann.id)
    ann("PUT", "/models/spending", {"limit_micros": 1_000_000})
    assert guide(ann)["model"] == {"ready": False, "problem": "model", "message": FAILURES["unpriced_model"]}


def test_the_guide_works_without_a_writer(ann, client):  # noqa: F811
    Person(client, "ben")  # Still has one.
    execute("UPDATE agents SET name='Author' WHERE owner_id=? AND name='Writer'", ann.id)
    assert guide(ann)["model"]["ready"]


def test_looking_changes_nothing(ann):
    start(ann)

    def everything():
        with main.database().read() as conn:
            return json.dumps({table: [list(map(str, row)) for row in conn.execute(f"SELECT * FROM {table}")]
                               for table in ("workflows", "workflow_events", "audit_events", "knowledge_settings")})
    before = everything()
    guide(ann)
    assert everything() == before
