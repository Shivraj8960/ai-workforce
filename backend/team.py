"""Sharing inside a team.

Everything in the workspace belongs to one customer, and all other routes only find the
customer's own things. This module is the one place that reads across that border. It finds
things only through a share that their owner made for the team, and never changes them.
"""

import uuid
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import Field, ValidationError

from accounts import Input, recheck
from database.repositories import Conflict, audit
from workforce.api import Agent
from workforce.store import Workforce
from workspace import store_file


MAX_SHARES = 500
SYSTEM_NAMES = ("Manager", "Planner", "Queue", "Computer Agent")
COLUMNS = {"project": "project_id", "employee": "agent_name", "file": "file_id"}
_THINGS = {  # The name of a thing, if it belongs to this customer.
    "project": "SELECT name FROM projects WHERE owner_id=? AND id=?",
    "employee": "SELECT name FROM agents WHERE owner_id=? AND name=?",
    "file": "SELECT name FROM customer_files WHERE owner_id=? AND id=?",
}
_SHARES = """
    SELECT s.id,s.owner_id,s.project_id,s.agent_name,s.file_id,s.created_at,c.email AS shared_by,
        CASE WHEN s.project_id IS NOT NULL THEN 'project' WHEN s.agent_name IS NOT NULL THEN 'employee'
             ELSE 'file' END AS kind,
        coalesce(p.name,a.name,f.name) AS name
    FROM organization_members me
    JOIN team_shares s ON s.team_owner_id=me.owner_id AND s.organization_id=me.organization_id
    JOIN customers c ON c.id=s.owner_id AND c.is_active=1
    LEFT JOIN projects p ON p.owner_id=s.owner_id AND p.id=s.project_id
    LEFT JOIN agents a ON a.owner_id=s.owner_id AND a.name=s.agent_name
    LEFT JOIN customer_files f ON f.owner_id=s.owner_id AND f.id=s.file_id
    WHERE me.member_id=?
"""
# The files that one share opens: the shared file itself, or the finished files of the shared project.
_FILES = """
    FROM customer_files f JOIN team_shares s ON s.owner_id=f.owner_id
    WHERE s.id=? AND (f.id=s.file_id OR (s.project_id IS NOT NULL AND EXISTS(
        SELECT 1 FROM workflow_deliverables d JOIN workflows w ON w.owner_id=d.owner_id AND w.id=d.workflow_id
        WHERE d.owner_id=s.owner_id AND d.file_id=f.id AND d.accepted=1 AND w.project_id=s.project_id)))
"""


class Share(Input):
    kind: Literal["project", "employee", "file"]
    item_id: str = Field(min_length=1, max_length=128)


class Copy(Input):
    file_id: str | None = Field(default=None, min_length=1, max_length=128)


def _membership(conn, member):
    return conn.execute("""
        SELECT m.owner_id,m.organization_id,o.name FROM organization_members m
        JOIN organizations o ON o.owner_id=m.owner_id AND o.id=m.organization_id WHERE m.member_id=?
    """, (member,)).fetchone()


def _share(conn, member, share_id):
    row = conn.execute(_SHARES + " AND s.id=?", (member, share_id)).fetchone()
    if not row:
        raise HTTPException(404, "This is not shared with you")
    return row


def _employee(conn, share):
    """What a copy gets. The provider, the memory and the history stay with the owner."""
    row = conn.execute("""
        SELECT name,role,goal,specialty,instructions,timeout_seconds,retries FROM agents WHERE owner_id=? AND name=?
    """, (share["owner_id"], share["agent_name"])).fetchone()
    try:
        return Agent(**dict(row))
    except ValidationError:
        raise HTTPException(409, "This employee cannot be shared. Only employees that you can create yourself can.") from None


def _file(conn, share, file_id):
    row = conn.execute("SELECT f.name,f.content" + _FILES + " AND f.id=?", (share["id"], file_id)).fetchone()
    if not row:
        raise HTTPException(404, "File not found")
    return row


def _free_name(name, taken, limit):
    """The name, or the name with a number in front of its ending."""
    taken = {value.casefold() for value in taken}
    stem, dot, ending = name.rpartition(".")
    if not stem or len(ending) > 10:
        stem, dot, ending = name, "", ""
    number, free = 1, name
    while free.casefold() in taken:
        number += 1
        tail = f" {number}{dot}{ending}"
        free = stem[:limit - len(tail)].rstrip() + tail
    return free


def _public(row, *fields):
    return {name: row[name] for name in ("id", "kind", "name", "created_at", *fields)}


def router(database, current_customer):
    api = APIRouter(prefix="/team/shares")
    current = Depends(current_customer)

    @api.get("")
    def shares(customer=current):
        with database().read() as conn:
            team = _membership(conn, customer["id"])
            rows = conn.execute(_SHARES + " ORDER BY s.created_at DESC,s.id", (customer["id"],)).fetchall()
        return {"team": team["name"] if team else None,
                "mine": [{**_public(row), "item_id": row[COLUMNS[row["kind"]]]} for row in rows if row["owner_id"] == customer["id"]],
                "shared": [_public(row, "shared_by") for row in rows if row["owner_id"] != customer["id"]]}

    @api.post("", status_code=201)
    def create(body: Share, response: Response, customer=current):
        owner, column = customer["id"], COLUMNS[body.kind]
        with database().transaction() as conn:
            recheck(conn, customer)
            team = _membership(conn, owner)
            if not team:
                raise HTTPException(409, "Create or join a team under Billing & Team first")
            if not conn.execute(_THINGS[body.kind], (owner, body.item_id)).fetchone():
                raise HTTPException(404, "You can only share your own projects, employees and files")
            existing = conn.execute(f"SELECT id FROM team_shares WHERE owner_id=? AND {column}=?",
                                    (owner, body.item_id)).fetchone()
            if existing:
                response.status_code = 200
                return {"id": existing["id"]}
            if conn.execute("SELECT count(*) FROM team_shares WHERE owner_id=?", (owner,)).fetchone()[0] >= MAX_SHARES:
                raise HTTPException(409, f"You can share up to {MAX_SHARES} things")
            share_id = uuid.uuid4().hex
            conn.execute(f"INSERT INTO team_shares(id,owner_id,team_owner_id,organization_id,{column}) VALUES (?,?,?,?,?)",
                         (share_id, owner, team["owner_id"], team["organization_id"], body.item_id))
            if body.kind == "employee":
                _employee(conn, _share(conn, owner, share_id))  # Refuses what nobody could copy.
            audit(conn, owner, "share.created", share_id)
        return {"id": share_id}

    @api.delete("/{share_id}")
    def remove(share_id: str, customer=current):
        with database().transaction() as conn:
            recheck(conn, customer)
            if not conn.execute("DELETE FROM team_shares WHERE id=? AND owner_id=?", (share_id, customer["id"])).rowcount:
                raise HTTPException(404, "Share not found")
            audit(conn, customer["id"], "share.removed", share_id)
        return {"status": "removed"}

    @api.get("/{share_id}")
    def details(share_id: str, customer=current):
        with database().read() as conn:
            share = _share(conn, customer["id"], share_id)
            result = _public(share, "shared_by")
            if share["kind"] == "employee":
                return {**result, "files": [], "employee": _employee(conn, share).model_dump(
                    include={"name", "role", "goal", "specialty", "instructions"})}
            result["files"] = [dict(row) for row in conn.execute(
                "SELECT f.id,f.name,length(f.content) AS size" + _FILES + " ORDER BY f.created_at DESC,f.id", (share_id,))]
            if share["kind"] == "project":
                key = (share["owner_id"], share["project_id"])
                project = conn.execute("SELECT goal FROM projects WHERE owner_id=? AND id=?", key).fetchone()
                result["project"] = {
                    "goal": project["goal"],
                    "workflows": [dict(row) for row in conn.execute("""
                        SELECT objective,status,created_at,completed_at FROM workflows
                        WHERE owner_id=? AND project_id=? ORDER BY created_at DESC,id LIMIT 100
                    """, key)],
                    "tasks": [dict(row) for row in conn.execute("""
                        SELECT title,assigned_to,status FROM tasks
                        WHERE owner_id=? AND project_id=? ORDER BY rowid DESC LIMIT 200
                    """, key)],
                }
        return result

    @api.get("/{share_id}/files/{file_id}")
    def download(share_id: str, file_id: str, customer=current):
        with database().read() as conn:
            row = _file(conn, _share(conn, customer["id"], share_id), file_id)
        return Response(row["content"], media_type="application/octet-stream", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row["name"], safe=""),
            "Cache-Control": "no-store"})

    @api.post("/{share_id}/copy", status_code=201)
    def copy(share_id: str, body: Copy, customer=current):
        """An own copy. It works with the limits, keys and approvals of the person who copies."""
        owner = customer["id"]
        with database().transaction() as conn:
            recheck(conn, customer)
            share = _share(conn, owner, share_id)
            if share["kind"] == "employee":
                employee = _employee(conn, share)
                name = _free_name(employee.name, [*SYSTEM_NAMES, *(row[0] for row in conn.execute(
                    "SELECT name FROM agents WHERE owner_id=?", (owner,)))], 100)
                try:
                    Workforce(conn, owner).register(name, employee.specialty, employee.model_dump(
                        exclude={"name", "specialty", "provider"}))
                except Conflict as problem:
                    raise HTTPException(409, problem.args[0]) from None
                copied = {"kind": "employee", "id": name, "name": name}
            else:
                if not body.file_id:
                    raise HTTPException(422, "Choose a file")
                file = _file(conn, share, body.file_id)
                name = _free_name(file["name"], [row[0] for row in conn.execute(
                    "SELECT name FROM customer_files WHERE owner_id=?", (owner,))], 150)
                copied = {"kind": "file", "id": store_file(conn, owner, name, file["content"]), "name": name}
            audit(conn, owner, "share.copied", share_id)
        return copied

    return api
