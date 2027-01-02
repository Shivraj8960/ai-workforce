"""Sharing inside a team: what teammates see, and what nobody else ever does."""

import hashlib
import json
import sqlite3
import uuid

import pytest

import main
from test_identity import auth, client, credentials, login, provision  # noqa: F401 (fixture)
from workspace import store_file


class Person:
    def __init__(self, http, name):
        self.http, self.name, self.body = http, name, credentials(name)
        self.id = provision(self.body)
        self.session = login(http, self.body)

    def __call__(self, method, path, body=None, status=200):
        response = self.http.request(method, path, json=body, headers=auth(self.session))
        assert response.status_code == status, (path, response.status_code, response.text)
        return response.json() if "json" in response.headers.get("content-type", "") else response.content

    def share(self, kind, item, status=201):
        return self("POST", "/team/shares", {"kind": kind, "item_id": item}, status).get("id")

    def shares(self):
        data = self("GET", "/team/shares")
        return {item["name"] for item in data["shared"]}

    def file(self, name="report.txt", content=b"numbers"):
        with main.database().transaction() as conn:
            return store_file(conn, self.id, name, content)

    def agent(self, name="Poet", **changes):
        self("POST", "/agents", {"name": name, "specialty": "writer", "role": "Poet", "goal": "Write poems",
                                 "instructions": "Rhyme always", **changes}, 201)
        return name

    def project(self, name="Launch"):
        """A project with a running workflow, one finished file and plenty of private details."""
        project = self("POST", "/projects", {"name": name, "goal": "Sell more"})["project"]["id"]
        workflow, task, file = "WF-" + uuid.uuid4().hex, "TASK-" + uuid.uuid4().hex, self.file(name + ".md", b"# Plan")
        with main.database().transaction() as conn:
            conn.execute("""INSERT INTO workflows(id,owner_id,project_id,objective,status,analysis_json,plan_json,deadline_at)
                VALUES (?,?,?,'Write the plan','completed','{"note":"PRIVATE"}','{"note":"PRIVATE"}',1)""",
                         (workflow, self.id, project))
            conn.execute("""INSERT INTO tasks(id,owner_id,title,description,assigned_to,project_id,workflow_id,status,result)
                VALUES (?,?,'Draft','PRIVATE','Writer',?,?,'completed','PRIVATE')""", (task, self.id, project, workflow))
            conn.execute("""INSERT INTO workflow_deliverables(id,owner_id,workflow_id,task_id,file_id,agent,format,
                content_type,size,sha256,criteria_json,accepted) VALUES (?,?,?,?,?,'Writer','md','text/markdown',6,?,'[]',1)
            """, ("DEL-" + uuid.uuid4().hex, self.id, workflow, task, file, hashlib.sha256(b"# Plan").hexdigest()))
        return project, file


def execute(sql, *values):
    with main.database().transaction() as conn:
        return [tuple(row) for row in conn.execute(sql, values).fetchall()]


def team(boss, *members):
    execute("INSERT INTO organizations(id,owner_id,name) VALUES (?,?,?)", "org-" + boss.id, boss.id, boss.name + " team")
    for person in (boss, *members):
        execute("INSERT INTO organization_members(owner_id,organization_id,member_id,role) VALUES (?,?,?,?)",
                boss.id, "org-" + boss.id, person.id, "owner" if person is boss else "member")


@pytest.fixture
def people(client):  # noqa: F811
    """Ann's team with Ben, Cid's team with Dan, and Eve alone."""
    ann, ben, cid, dan, eve = (Person(client, name) for name in ("ann", "ben", "cid", "dan", "eve"))
    team(ann, ben)
    team(cid, dan)
    return ann, ben, cid, dan, eve


def test_nothing_is_shared_until_its_owner_says_so(people):
    ann, ben, *_ = people
    ann.file(), ann.agent(), ann.project()
    assert ben("GET", "/team/shares") == {"team": "ann team", "mine": [], "shared": []}


def test_a_shared_file_can_be_downloaded_and_copied(people):
    ann, ben, *_ = people
    file = ben.file()
    share = ben.share("file", file)
    assert ann.shares() == {"report.txt"} and ben.shares() == set()
    assert ann("GET", "/team/shares")["mine"] == []
    mine = ben("GET", "/team/shares")["mine"]
    assert [(item["id"], item["kind"], item["name"]) for item in mine] == [(share, "file", "report.txt")]
    assert ann("GET", "/team/shares")["shared"][0]["shared_by"] == ben.body["email"]
    assert ann("GET", f"/team/shares/{share}")["files"] == [{"id": file, "name": "report.txt", "size": 7}]
    assert ann("GET", f"/team/shares/{share}/files/{file}") == b"numbers"
    first = ann("POST", f"/team/shares/{share}/copy", {"file_id": file}, 201)
    second = ann("POST", f"/team/shares/{share}/copy", {"file_id": file}, 201)
    assert (first["name"], second["name"]) == ("report.txt", "report 2.txt")
    assert execute("SELECT count(*) FROM audit_events WHERE owner_id='ann' AND event='share.copied'") == [(2,)]
    # The copy is Ann's own: it stays when Ben deletes the file, and the share ends.
    ben("DELETE", "/files/" + file)
    assert ann.shares() == set()
    assert ann("GET", "/files/" + first["id"]) == b"numbers"
    ann("GET", f"/team/shares/{share}/files/{file}", status=404)


def test_a_shared_employee_shows_its_instructions_and_can_be_copied(people):
    ann, ben, *_ = people
    share = ann.share("employee", ann.agent(timeout_seconds=120, retries=2))
    execute("UPDATE agents SET provider='openai' WHERE owner_id=? AND name='Poet'", ann.id)
    shown = ben("GET", f"/team/shares/{share}")
    assert shown["employee"] == {"name": "Poet", "role": "Poet", "goal": "Write poems", "specialty": "writer",
                                 "instructions": "Rhyme always"}
    assert ben("POST", f"/team/shares/{share}/copy", {}, 201)["name"] == "Poet"
    assert ben("POST", f"/team/shares/{share}/copy", {}, 201)["name"] == "Poet 2"
    row = execute("SELECT role,goal,specialty,instructions,timeout_seconds,retries,provider,paused FROM agents "
                  "WHERE owner_id=? AND name='Poet'", ben.id)
    assert row == [("Poet", "Write poems", "writer", "Rhyme always", 120, 2, None, 0)]
    # Later changes of the original do not reach the copy.
    ann("POST", "/agents/Poet/configure", {"instructions": "Changed"})
    assert execute("SELECT instructions FROM agents WHERE owner_id=? AND name='Poet'", ben.id) == [("Rhyme always",)]


def test_employees_that_only_the_system_makes_are_not_shared(people):
    ann, ben, *_ = people
    execute("INSERT INTO agents(owner_id,name,role,goal,specialty) VALUES (?,'Computer Agent','x','x','computer_agent')", ann.id)
    ann.share("employee", "Computer Agent", 409)
    share = ann.share("employee", ann.agent())
    execute("UPDATE agents SET specialty='computer_agent' WHERE owner_id=? AND name='Poet'", ann.id)
    ben("POST", f"/team/shares/{share}/copy", {}, 409)


def test_a_shared_project_shows_progress_and_finished_files_only(people):
    ann, ben, *_ = people
    project, file = ann.project()
    other_project, other_file = ann.project("Secret")
    execute("UPDATE workflows SET objective='Secret objective' WHERE project_id=?", other_project)
    private = ann.file("private.txt", b"PRIVATE")
    share = ann.share("project", project)
    shown = ben("GET", f"/team/shares/{share}")
    assert shown["name"] == "Launch" and shown["project"]["goal"] == "Sell more"
    assert shown["project"]["workflows"][0]["objective"] == "Write the plan"
    assert shown["project"]["tasks"] == [{"title": "Draft", "assigned_to": "Writer", "status": "completed"}]
    assert shown["files"] == [{"id": file, "name": "Launch.md", "size": 6}]
    assert "PRIVATE" not in json.dumps(shown) and "Secret" not in json.dumps(shown)
    assert ben("GET", f"/team/shares/{share}/files/{file}") == b"# Plan"
    assert ben("POST", f"/team/shares/{share}/copy", {"file_id": file}, 201)["name"] == "Launch.md"
    for unrelated in (other_file, private):
        ben("GET", f"/team/shares/{share}/files/{unrelated}", status=404)
        ben("POST", f"/team/shares/{share}/copy", {"file_id": unrelated}, 404)
    ben("POST", f"/team/shares/{share}/copy", {}, 422)
    execute("UPDATE workflow_deliverables SET accepted=0")
    assert ben("GET", f"/team/shares/{share}")["files"] == []
    ben("GET", f"/team/shares/{share}/files/{file}", status=404)


def test_sharing_gives_no_control_over_the_original(people):
    ann, ben, *_ = people
    project, file = ann.project()
    shares = [ann.share("project", project), ann.share("file", file), ann.share("employee", ann.agent())]
    workflow = execute("SELECT id FROM workflows")[0][0]
    task = execute("SELECT id FROM tasks")[0][0]
    for method, path in (("GET", f"/projects/{project}"), ("GET", f"/files/{file}"), ("DELETE", f"/files/{file}"),
                         ("GET", f"/workflows/{workflow}"), ("POST", f"/workflows/{workflow}/approve"),
                         ("POST", f"/workflows/{workflow}/start"), ("POST", f"/tasks/{task}/approve"),
                         ("POST", f"/projects/{project}/emergency-stop"), ("POST", "/agents/Poet/pause")):
        ben(method, path, None if method != "POST" else {"active": True} if "emergency" in path else {}, 404)
    for share in shares:
        ben("DELETE", f"/team/shares/{share}", status=404)
    assert ben("GET", "/files")["files"] == [] and ben("GET", "/projects")["projects"] == []
    assert len(ann("GET", "/team/shares")["mine"]) == 3


def test_other_teams_and_people_without_a_team_see_nothing(people):
    ann, _, cid, dan, eve = people
    project, file = ann.project()
    shares = [(ann.share("project", project), file), (ann.share("file", file), file),
              (ann.share("employee", ann.agent()), None)]
    for stranger in (cid, dan, eve):
        assert stranger.shares() == set()
        for share, content in shares:
            stranger("GET", f"/team/shares/{share}", status=404)
            stranger("GET", f"/team/shares/{share}/files/{file}", status=404)
            stranger("POST", f"/team/shares/{share}/copy", {"file_id": content} if content else {}, 404)
            stranger("DELETE", f"/team/shares/{share}", status=404)
    assert eve("GET", "/team/shares")["team"] is None
    eve.share("file", eve.file(), 409)


def test_only_own_things_can_be_shared_and_only_once(people):
    ann, ben, *_ = people
    project, file = ann.project()
    ann.agent()
    for kind, item in (("project", project), ("file", file), ("employee", "Poet"), ("file", "nothing")):
        ben.share(kind, item, 404)
    assert ann.share("file", file) == ann.share("file", file, 200)
    ann.share("memory", file, 422)
    assert execute("SELECT count(*) FROM team_shares") == [(1,)]


def test_sharing_ends_when_its_owner_stops_it(people):
    ann, ben, *_ = people
    file = ann.file()
    share = ann.share("file", file)
    assert ann("DELETE", f"/team/shares/{share}") == {"status": "removed"}
    assert ben.shares() == set()
    ben("GET", f"/team/shares/{share}/files/{file}", status=404)
    assert {"share.created", "share.removed"} <= {row[0] for row in execute(
        "SELECT event FROM audit_events WHERE owner_id=?", ann.id)}


@pytest.mark.parametrize("leaves", [False, True])
def test_leaving_the_team_ends_sharing_in_both_directions(people, leaves):
    ann, ben, *_ = people
    of_ann, of_ben = ann.file(), ben.file("ben.txt")
    first, second = ann.share("file", of_ann), ben.share("file", of_ben)
    (ben if leaves else ann)("DELETE", f"/billing/organization/members/{ben.id}")
    ben("GET", f"/team/shares/{first}/files/{of_ann}", status=404)
    ann("GET", f"/team/shares/{second}/files/{of_ben}", status=404)
    assert ann.shares() == ben.shares() == set()
    assert execute("SELECT owner_id FROM team_shares") == [(ann.id,)]
    # Coming back does not bring old shares back.
    execute("INSERT INTO organization_members(owner_id,organization_id,member_id,role) VALUES (?,?,?,'member')",
            ann.id, "org-" + ann.id, ben.id)
    assert ann.shares() == set() and ben.shares() == {"report.txt"}


def test_a_member_may_leave_but_not_remove_others(people):
    ann, ben, *_ = people
    ben("DELETE", f"/billing/organization/members/{ann.id}", status=403)
    ann("DELETE", f"/billing/organization/members/{ann.id}", status=404)
    ben("DELETE", f"/billing/organization/members/{ben.id}")
    assert ben("GET", "/team/shares")["team"] is None


def test_a_deactivated_teammate_shares_nothing(people):
    ann, ben, *_ = people
    file = ben.file()
    share = ben.share("file", file)
    execute("UPDATE customers SET is_active=0 WHERE id=?", ben.id)
    assert ann.shares() == set()
    ann("GET", f"/team/shares/{share}/files/{file}", status=404)


def test_a_copy_respects_the_limits_of_the_person_who_copies(people, monkeypatch):
    import team as team_module
    ann, ben, *_ = people
    file = ann.file()
    share = ann.share("file", file)
    from fastapi import HTTPException

    def full(*_):
        raise HTTPException(409, "Workspace file quota exceeded")
    monkeypatch.setattr(team_module, "store_file", full)
    assert ben("POST", f"/team/shares/{share}/copy", {"file_id": file}, 409)["detail"] == "Workspace file quota exceeded"


def test_a_copied_employee_counts_and_never_takes_a_name_of_the_system(people):
    ann, ben, *_ = people
    execute("INSERT INTO agents(owner_id,name,role,goal) VALUES (?,'Planner','x','x')", ann.id)
    share = ann.share("employee", "planner")
    assert ben("POST", f"/team/shares/{share}/copy", {}, 201)["name"] == "Planner 2"
    with main.database().transaction() as conn:
        conn.executemany("INSERT INTO agents(owner_id,name,role,goal) VALUES (?,?,'x','x')",
                         [(ben.id, f"Extra {number}") for number in range(100)])
    assert "limit" in ben("POST", f"/team/shares/{share}/copy", {}, 409)["detail"]


@pytest.mark.parametrize("name,taken,result", [
    ("a.txt", [], "a.txt"), ("a.txt", ["A.TXT"], "a 2.txt"), ("a.txt", ["a.txt", "a 2.txt"], "a 3.txt"),
    (".env", [".env"], ".env 2"), ("v1. Long ending of a name", ["v1. long ending of a name"], "v1. Long ending of a name 2"),
    ("x" * 146 + ".txt", ["x" * 146 + ".txt"], "x" * 144 + " 2.txt"),
])
def test_copies_get_a_free_name(name, taken, result):
    from team import _free_name
    assert _free_name(name, taken, 150) == result


def test_the_number_of_shares_is_limited(people, monkeypatch):
    import team as team_module
    monkeypatch.setattr(team_module, "MAX_SHARES", 1)
    ann, *_ = people
    ann.share("file", ann.file())
    ann.share("file", ann.file("two.txt"), 409)


def test_the_database_refuses_shares_that_cross_a_border(people):
    ann, _, cid, _, eve = people
    file = ann.file()
    insert = ("INSERT INTO team_shares(id,owner_id,team_owner_id,organization_id,file_id,project_id) "
              "VALUES (lower(hex(randomblob(16))),?,?,?,?,?)")
    for values in ((ann.id, cid.id, "org-cid", file, None),       # A team she does not belong to.
                   (cid.id, cid.id, "org-cid", file, None),       # A file of somebody else.
                   (eve.id, ann.id, "org-ann", eve.file(), None),  # A person without a team.
                   (ann.id, ann.id, "org-ann", None, None)):      # Nothing at all.
        with pytest.raises(sqlite3.IntegrityError):
            execute(insert, *values)
    execute(insert, ann.id, ann.id, "org-ann", file, None)
    with pytest.raises(sqlite3.IntegrityError):
        execute("UPDATE team_shares SET file_id=?", ann.file("other.txt"))


def test_all_routes_need_a_session(client):  # noqa: F811
    for method, path in (("GET", "/team/shares"), ("POST", "/team/shares"), ("GET", "/team/shares/x"),
                         ("DELETE", "/team/shares/x"), ("GET", "/team/shares/x/files/y"), ("POST", "/team/shares/x/copy")):
        assert client.request(method, path, json={}).status_code == 401
