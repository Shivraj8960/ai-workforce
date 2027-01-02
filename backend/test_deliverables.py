"""End-to-end workflow file delivery with model replies that follow the real prompt."""

import io
import json
import zipfile

import pypdf
import pytest

import main
import providers
from model_gateway import ModelRoutingError
from test_workforce import team, wait_for_workflow  # noqa: F401 - shared fixture

HANDOFF = "\n\n## NEXT AGENT CONTEXT\n\nInternal: client budget is tight, upsell later."
ACCEPT = '{"verdict":"accept","feedback":"Meets the stated criteria."}'


def block(name, content):
    return f"=== FILE: {name} ===\n{content}\n=== END FILE ===\n"


class Model:
    """Synthetic provider that meters usage the way a real one does."""

    def __init__(self, drafts, review=ACCEPT):
        self.drafts, self.review = list(drafts), review
        self.author_prompts, self.review_options = [], []
        self.review_prompts, self.other_prompts = [], []

    def __call__(self, prompt, **options):
        if "For this verification step" in prompt:
            self.review_options.append(options)
            self.review_prompts.append(prompt)
            text = self.review
        elif "Task title:\nPrepare the requested deliverable" in prompt:
            self.author_prompts.append(prompt)
            draft = self.drafts.pop(0) if len(self.drafts) > 1 else self.drafts[0]
            text = draft(prompt) if callable(draft) else draft
        else:
            self.other_prompts.append(prompt)
            text = "1. SUMMARY\nRequirements recorded." + HANDOFF
        usage = {"input_tokens": len(prompt) // 4, "output_tokens": len(text) // 4, "estimated": False}
        if options.get("observe"):
            options["observe"]({"provider": "ollama", "model": "test-model", "outcome": "completed",
                                "duration_ms": 1, **usage})
        return {"result": text, "provider": "ollama", "model": "test-model", "tool_calls": [], **usage}


@pytest.fixture
def deliver(team, monkeypatch):  # noqa: F811
    def run(objective, model, status="completed", rename=None, **body):
        monkeypatch.setattr(providers, "generate", model)
        created = team("/workflows/analyze", {"objective": objective, **body}, status=201)["workflow"]
        route = f"/workflows/{created['id']}"
        plan = json.loads(json.dumps(created["plan"]))
        task = next(t for t in plan["tasks"] if t["deliverables"])
        for item in task["deliverables"]:
            item["name"] = (rename or {}).get(item["format"], f"result.{item['format']}")
        team(route + "/plan", plan, method="PUT")
        team(route + "/approve")
        team(route + "/start")
        finished = wait_for_workflow(team, created["id"], status, timeout=25)
        files = {
            item["name"]: (item, team.client.get(item["download"], headers=team.auth["a"]))
            for item in team.get(route + "/deliverables")["deliverables"]
        }
        with main.database().read() as conn:
            results = [json.loads(row[0]) for row in conn.execute(
                "SELECT result FROM tasks WHERE workflow_id=? AND result IS NOT NULL", (created["id"],))]
        return finished, files, results
    return run


@pytest.mark.parametrize("fmt,objective,content", [
    ("md", "Write a market report for investors as markdown", "# Report\n\nRevenue grew."),
    ("csv", "Prepare a csv of the customer regions", "region,total\nnorth,3\nsouth,4"),
    ("json", "Prepare a json summary of customer regions", '{"regions": ["north", "south"]}'),
    ("py", "Write a python script that adds two numbers", "def add(a, b):\n    return a + b"),
    ("js", "Write a javascript helper that adds two numbers", "const add = (a, b) => a + b;"),
    ("html", "Build a small html page for a bakery", "<!doctype html>\n<html><body><h1>Bakery</h1></body></html>"),
])
@pytest.mark.parametrize("style", ["block", "fenced"])
def test_text_files_contain_only_the_deliverable(deliver, fmt, objective, content, style):
    if style == "block":
        reply = "1. SUMMARY\nDone.\n\n" + block(f"result.{fmt}", content) + HANDOFF
    elif fmt == "md":
        reply = content + HANDOFF
    else:
        reply = f"1. SUMMARY\nDone.\n\n```{fmt}\n{content}\n```" + HANDOFF
    _, files, results = deliver(objective, Model([reply]))
    item, response = files[f"result.{fmt}"]
    assert response.content.decode().strip() == content
    assert item["size"] == len(response.content)
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"].startswith("attachment")
    # The handoff still reaches the workforce through the task result.
    assert any("Internal: client budget" in result["result"] for result in results)


def test_pdf_is_rendered_from_reviewed_markdown(deliver):
    draft = block("result.pdf", "# Market report\n\n| Region | Total |\n|---|---|\n| North | 42 |\n\n"
                  "<script>document.title='x'</script>\n\n![remote](https://tracker.invalid/p.png)") + HANDOFF
    _, files, _ = deliver("Write a market report for investors as a pdf", Model([draft]))
    _, response = files["result.pdf"]
    assert response.content.startswith(b"%PDF-")
    text = "\n".join(page.extract_text() for page in pypdf.PdfReader(io.BytesIO(response.content)).pages)
    assert "Market report" in text and "42" in text
    assert "NEXT AGENT" not in text and "upsell" not in text


def test_the_team_knows_that_the_server_makes_the_pdf(deliver):
    # With a real model the reviewer refused every PDF, because the draft "is only Markdown".
    draft = block("result.pdf", "# Report\n\n" + "A line of text.\n\n" * 60) + HANDOFF
    model = Model([draft])
    _, files, _ = deliver("Write a two-page report about bread as PDF", model)
    pages = len(pypdf.PdfReader(io.BytesIO(files["result.pdf"][1].content)).pages)
    assert pages > 1
    assert f"The server makes the real PDF from it, which has {pages} pages." in model.review_prompts[0]
    assert "never ask for a converted or binary file" in model.review_prompts[0]
    assert all("The server itself makes PDF and ZIP files" in prompt for prompt in model.other_prompts)


def test_zip_is_built_from_declared_files(deliver):
    draft = (block("result.zip/index.html", "<!doctype html><html></html>")
             + block("result.zip/css/site.css", "body { margin: 0 }") + HANDOFF)
    _, files, _ = deliver("Write a starter site as a zip archive", Model([draft]))
    with zipfile.ZipFile(io.BytesIO(files["result.zip"][1].content)) as archive:
        assert archive.testzip() is None
        assert sorted(archive.namelist()) == ["css/site.css", "index.html"]
        assert archive.read("css/site.css") == b"body { margin: 0 }\n"


def test_several_files_from_one_task_have_their_own_content(deliver):
    draft = block("result.csv", "region,total\nnorth,3") + block("result.json", '{"total": 3}') + HANDOFF
    _, files, _ = deliver("Write the customer regions as csv and json", Model([draft]))
    assert files["result.csv"][1].text == "region,total\nnorth,3\n"
    assert files["result.json"][1].json() == {"total": 3}


def test_invalid_file_goes_back_to_the_author_with_the_reason(deliver):
    model = Model([block("result.json", "{broken") + HANDOFF, block("result.json", '{"ok": true}') + HANDOFF])
    _, files, _ = deliver("Prepare a json summary of customer regions", model)
    assert files["result.json"][1].json() == {"ok": True}
    assert len(model.author_prompts) == 2
    assert "result.json is not valid JSON" in model.author_prompts[1]
    # Nothing invalid is ever spent on or shown to the reviewer.
    assert len(model.review_options) == 1


def test_persistently_invalid_file_publishes_nothing_and_explains_why(deliver):
    _, files, results = deliver("Prepare a json summary of customer regions",
                                Model(["No file here." + HANDOFF]), status="failed")
    assert files == {}
    failed = next(r for r in results if r["status"] == "failed")
    assert failed["failure_analysis"]["failure_type"] == "deliverable_qa"
    assert "result.json" in failed["result"]


def test_default_budget_leaves_room_to_write_and_review_a_long_file(deliver):
    body = "# Report\n\n" + "Evidence and analysis for the board. " * 400
    _, files, _ = deliver("Write a market report for investors as markdown",
                          Model([block("result.md", body) + HANDOFF]))
    assert len(files["result.md"][1].content) > 14000


@pytest.mark.parametrize("review", [ACCEPT, f"```json\n{ACCEPT}\n```"])
def test_review_works_before_any_model_evaluation(deliver, review):
    model = Model([block("result.md", "# Report") + HANDOFF], review=review)
    _, files, _ = deliver("Write a market report for investors as markdown", model)
    assert "result.md" in files
    # An unverified capability is never requested from the provider.
    assert model.review_options[0].get("response_format") is None


def test_review_uses_json_mode_once_the_model_is_verified(deliver):
    with main.database().transaction() as conn:
        conn.execute("""
            INSERT INTO ai_models(owner_id,provider,model,availability,capabilities_json,source)
            VALUES ('a','ollama',?,'available','["text_generation","structured_output"]','verification')
        """, (providers.model_for("ollama"),))
    model = Model([block("result.md", "# Report") + HANDOFF])
    deliver("Write a market report for investors as markdown", model)
    assert model.review_options[0]["response_format"] == "json"


@pytest.mark.parametrize("review", ["Looks good to me, accept.", ACCEPT + " trailing", '{"verdict":"accept"}'])
def test_unstructured_review_never_counts_as_acceptance(deliver, review):
    _, files, _ = deliver("Write a market report for investors as markdown",
                          Model([block("result.md", "# Report")], review=review), status="failed")
    assert files == {}


def test_missing_model_is_explained(deliver, monkeypatch):
    import model_gateway

    def none(*args, **kwargs):
        raise ModelRoutingError("no_eligible_model")

    monkeypatch.setattr(model_gateway, "select", none)
    _, _, results = deliver("Write a market report for investors as markdown", Model(["x"]), status="failed")
    assert any("No enabled AI model" in result["result"] for result in results)


def test_same_file_name_in_a_later_workflow_does_not_replace_the_first(deliver):
    for number, name in ((1, "result.md"), (2, "result 2.md")):
        _, files, _ = deliver("Write a market report for investors as markdown",
                              Model([block("result.md", f"# Report {number}") + HANDOFF]))
        assert files[name][1].text == f"# Report {number}\n"


SITE_PLAN = {
    "objective": "a paraphrase of the request", "requirements": ["A bakery site"], "constraints": [],
    "tasks": [{
        "key": "site", "title": "Build the site", "description": "Write the page.", "assigned_to": "Writer",
        "dependencies": [], "priority": "high", "tool": None, "arguments": {}, "review": True,
        "completion_criteria": ["Opens in a browser"],
        "deliverables": [{"name": "index.html", "format": "html", "criteria": []}],
        "estimated_tokens": 8000, "estimated_seconds": 60, "retry_limit": 1,
    }],
    "expected_deliverables": [{"name": "index.html", "format": "html", "criteria": []}],
    "completion_criteria": ["Reviewed"], "estimated_tokens": 8000, "estimated_seconds": 60,
    "estimated_cost_micros": None,
}


@pytest.mark.parametrize("change,method", [
    ({}, "configured_provider"),
    ({"review": False}, "bounded_rules_fallback"),
    ({"assigned_to": "Nobody"}, "bounded_rules_fallback"),
    ({"estimated_tokens": 90000}, "bounded_rules_fallback"),
    ({"tool": "shell"}, "bounded_rules_fallback"),
])
def test_model_plan_is_used_when_valid_and_replaced_when_not(team, monkeypatch, change, method):  # noqa: F811
    monkeypatch.setenv("NEX_AI_PLAN_WITH_PROVIDER", "true")
    reply = {**SITE_PLAN, "tasks": [{**SITE_PLAN["tasks"][0], **change}]}
    monkeypatch.setattr(providers, "generate", lambda prompt, **_: {
        "result": "```json\n" + json.dumps(reply) + "\n```"})
    objective = "Build a small website for a bakery"
    created = team("/workflows/analyze", {"objective": objective}, status=201)["workflow"]
    assert created["analysis"]["planning_method"] == method
    assert created["plan"]["objective"] == objective
    assert any(item["format"] == "html" for task in created["plan"]["tasks"] for item in task["deliverables"])
    team(f"/workflows/{created['id']}/approve")


@pytest.mark.parametrize("budget,shares", [(50000, (12500, 37500)), (5000, (2500, 2500))])
def test_a_file_gets_most_of_the_budget_because_it_is_reviewed_and_corrected(team, budget, shares):
    workflow = team("/workflows/analyze", {
        "objective": "Write a report about bread as PDF.", "token_budget": budget}, status=201)["workflow"]
    team(f"/workflows/{workflow['id']}/approve")
    with main.database().read() as conn:
        rows = conn.execute("""
            SELECT token_budget FROM tasks WHERE workflow_id=? ORDER BY rowid
        """, (workflow["id"],)).fetchall()
    assert tuple(row[0] for row in rows) == shares
