"""Tenant-owned files, API usage and workspace administration."""

import base64
import binascii
import sqlite3
import unicodedata
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import Field, field_validator

from accounts import Input, require_admin, recheck
from database.repositories import Agents, NotFound, audit


MAX_FILE_BYTES = 10 * 1024 * 1024


class Upload(Input):
    name: str = Field(min_length=1, max_length=150)
    content_base64: str = Field(max_length=(MAX_FILE_BYTES + 2) // 3 * 4, repr=False)

    @field_validator("name")
    @classmethod
    def safe_name(cls, value):
        if (value != value.strip() or value in (".", "..") or "/" in value or "\\" in value
                or any(unicodedata.category(c).startswith("C") for c in value)):
            raise ValueError("Invalid file name")
        return value


def store_file(conn, owner, name, content):
    """Caller owns the transaction, including a producing task's completion."""
    used = conn.execute("""
        SELECT count(*),coalesce(sum(length(content)),0) FROM customer_files WHERE owner_id=?
    """, (owner,)).fetchone()
    if used[0] >= 1000 or used[1] + len(content) > 100 * 1048576:
        raise HTTPException(409, "Workspace file quota exceeded")
    file_id = uuid.uuid4().hex
    try:
        conn.execute("INSERT INTO customer_files(id,owner_id,name,content) VALUES (?,?,?,?)",
                     (file_id, owner, name, content))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "File name already in use") from None
    audit(conn, owner, "file.created", file_id)
    return file_id


def router(database, current_customer):
    api = APIRouter()
    current = Depends(current_customer)

    @api.get("/usage")
    def usage(customer=current):
        with database().read() as conn:
            rows = conn.execute("""
                SELECT day,method,route,requests FROM api_usage
                WHERE owner_id=? AND day>=date('now','-29 days') ORDER BY day DESC,route,method
            """, (customer["id"],))
            return {"usage": [dict(row) for row in rows]}

    @api.get("/files")
    def files(customer=current):
        with database().read() as conn:
            rows = conn.execute("""
                SELECT id,name,length(content) AS size,created_at FROM customer_files
                WHERE owner_id=? ORDER BY created_at DESC,id
            """, (customer["id"],))
            return {"files": [dict(row) for row in rows]}

    @api.post("/files", status_code=201)
    def upload(body: Upload, customer=current):
        try:
            content = base64.b64decode(body.content_base64, validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(422, "Invalid file encoding") from None
        if len(content) > MAX_FILE_BYTES:
            raise HTTPException(413, "File exceeds 10 MiB")
        owner = customer["id"]
        with database().transaction() as conn:
            recheck(conn, customer)
            file_id = store_file(conn, owner, body.name, content)
        return {"id": file_id, "name": body.name, "size": len(content)}

    @api.get("/files/{file_id}")
    def download(file_id: str, customer=current):
        with database().read() as conn:
            row = conn.execute("SELECT name, content FROM customer_files WHERE id=? AND owner_id=?",
                               (file_id, customer["id"])).fetchone()
        if not row:
            raise HTTPException(404, "File not found")
        return Response(row["content"], media_type="application/octet-stream", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(row["name"], safe=""),
        })

    @api.delete("/files/{file_id}")
    def delete(file_id: str, customer=current):
        with database().transaction() as conn:
            recheck(conn, customer)
            try:
                if not conn.execute("DELETE FROM customer_files WHERE id=? AND owner_id=?",
                                    (file_id, customer["id"])).rowcount:
                    raise HTTPException(404, "File not found")
            except sqlite3.IntegrityError:
                raise HTTPException(409, "Delete the linked knowledge document before its source file") from None
            audit(conn, customer["id"], "file.deleted", file_id)
        return {"status": "deleted"}

    @api.get("/workspace/audit")
    def workspace_audit(customer=current):
        require_admin(customer)
        with database().read() as conn:
            changes = conn.execute("""
                SELECT event,resource_id,created_at FROM audit_events WHERE owner_id=? ORDER BY id DESC LIMIT 100
            """, (customer["id"],)).fetchall()
            security = conn.execute("""
                SELECT event,created_at FROM security_events WHERE owner_id=? ORDER BY id DESC LIMIT 100
            """, (customer["id"],)).fetchall()
        return {"changes": [dict(r) for r in changes], "security": [dict(r) for r in security]}

    @api.delete("/employees/{name}")
    def delete_employee(name: str, customer=current):
        require_admin(customer)
        with database().transaction() as conn:
            require_admin(recheck(conn, customer))
            if name.lower() in {"researcher", "writer", "analyst", "reviewer", "designer", "executor",
                                "developer", "qa engineer", "project manager", "marketer", "sales"}:
                raise HTTPException(409, "Built-in employees cannot be deleted")
            try:
                Agents(conn, customer["id"]).delete(name)
            except NotFound:
                raise HTTPException(404, "Employee not found") from None
            except sqlite3.IntegrityError:
                raise HTTPException(409, "Employee still has associated records") from None
        return {"status": "deleted"}

    return api
