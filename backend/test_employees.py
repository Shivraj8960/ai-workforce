"""The employee roster: who gets which work, and what each specialty may use."""

import json

import pytest

import providers
from agent_executor import AGENT_CONFIG
from test_deliverables import HANDOFF, Model, block, deliver  # noqa: F401 - shared fixture
from test_workforce import team  # noqa: F401 - shared fixture
from workforce import agent_tools, planning, tools
from workforce.store import CAPABILITIES

NEW = {"Developer": "developer", "QA Engineer": "qa", "Project Manager": "project_manager",
       "Marketer": "marketer", "Sales": "sales"}


@pytest.fixture
def plan(team):  # noqa: F811
    def make(objective, **body):
        workflow = team("/workflows/analyze", {"objective": objective, **body}, status=201)["workflow"]
        team(f"/workflows/{workflow['id']}/approve")
        return [(t["assigned_to"], sorted(d["format"] for d in t["deliverables"])) for t in workflow["plan"]["tasks"]]
    return make


@pytest.mark.parametrize("objective,expected", [
    ("Build a small html page for a bakery", [("Analyst", []), ("Developer", ["html"])]),
    ("Build a mobile app that tracks deliveries", [("Analyst", []), ("Developer", ["zip"])]),
    ("Write a python script that adds two numbers", [("Analyst", []), ("Developer", ["py"])]),
    ("Design and build a website, define acceptance criteria, and write a report as pdf",
     [("Designer", []), ("QA Engineer", []), ("Developer", ["html"]), ("Writer", ["pdf"])]),
    ("Write a project plan with milestones for an office move",
     [("Project Manager", []), ("Writer", ["md"])]),
    ("Write a newsletter campaign for a bakery", [("Marketer", []), ("Writer", ["md"])]),
    ("Write a sales pitch for a bakery", [("Sales", []), ("Writer", ["md"])]),
    # Work that only mentions software still goes to the people who did it before.
    ("Research the market for bakery software and write a report", [("Researcher", []), ("Writer", ["md"])]),
    ("Write a market report for investors", [("Researcher", []), ("Writer", ["md"])]),
    ("Build a calculation result for the customer", [("Analyst", []), ("Executor", [])]),
])
def test_work_goes_to_the_matching_employee(plan, objective, expected):
    assert plan(objective) == expected


def test_selected_team_is_respected(plan):
    assert plan("Build a small html page for a bakery", agent_names=["Writer", "Reviewer"]) == [
        ("Writer", []), ("Writer", ["html"])]


def test_custom_employee_can_fill_a_specialty(team, plan):  # noqa: F811
    team("/agents", {"name": "Ada", "role": "Engineer", "goal": "Ship", "specialty": "developer"}, status=201)
    assert plan("Build a small html page for a bakery", agent_names=["Ada", "Analyst"])[-1] == ("Ada", ["html"])


def test_developer_delivers_a_multi_file_project(deliver):  # noqa: F811
    draft = (block("result.zip/index.html", "<!doctype html><html></html>")
             + block("result.zip/js/app.js", "console.log(1);") + HANDOFF)
    model = Model([draft])
    _, files, _ = deliver("Build a web app for a bakery", model)
    assert files["result.zip"][1].content.startswith(b"PK")
    assert "You are the Developer in" in model.author_prompts[0]
    assert "never claim that it was run or tested" in model.author_prompts[0]


@pytest.mark.parametrize("name,specialty", NEW.items())
def test_every_new_employee_is_complete(team, monkeypatch, name, specialty):  # noqa: F811
    agent = next(a for a in team.get("/agents")["agents"] if a["name"] == name)
    assert agent["specialty"] == specialty and agent["base_instructions"]
    assert specialty in AGENT_CONFIG and specialty in CAPABILITIES
    prompts = []

    def generate(prompt, **_):
        prompts.append(prompt)
        return {"result": "Done." + HANDOFF, "provider": "ollama", "model": "m", "tool_calls": [],
                "input_tokens": 1, "output_tokens": 1, "estimated": False}

    monkeypatch.setattr(providers, "generate", generate)
    task = team.job("Prepare it", assigned_to=name)
    assert json.loads(team.run(task)["result"])["status"] == "completed"
    assert f"You are the {name} in" in prompts[0] and AGENT_CONFIG[specialty]["instruction"] in prompts[0]


def test_new_employees_get_no_device_or_network_tools():
    for specialty in NEW.values():
        assert not {"browser", "local_agent", "api_get", "web_research"}.intersection(tools.permissions(specialty))


def test_model_planner_sees_specialties_and_tools(team, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NEX_AI_PLAN_WITH_PROVIDER", "true")
    prompts = []
    monkeypatch.setattr(providers, "generate", lambda prompt, **_: prompts.append(prompt) or {"result": "{}"})
    team("/workflows/analyze", {"objective": "Build a website for a bakery"}, status=201)
    listed = json.loads(next(line for line in prompts[0].splitlines() if line.startswith("Available agents: "))[18:])
    assert listed["QA Engineer"] == {"specialty": "qa", "tools": []}
    assert listed["Developer"]["tools"] == ["calculate", "ask_colleague"]


def test_planner_without_a_roster_still_works():
    analysis = planning.analyze_objective("Write a market report")
    assert planning.build_plan("Write a market report", analysis, ["Writer"]).tasks[-1].assigned_to == "Writer"
    assert set(agent_tools.TOOLS) == {"web_search", "open_page", "calculate", "statistics", "read_attachment", "ask_colleague", "run_code"}
