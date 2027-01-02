"""The operator's privacy policy and terms, and who accepted which version.

The texts are the operator's own. They come from the folder NEX_LEGAL_DIR, which starts as a
copy of deploy/legal. Without that folder nothing is shown and nobody is asked. A draft with open
places in double brackets is refused at startup, so that it can never be shown by accident.
"""

import hashlib
import logging
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from markdown_it import MarkdownIt
from pydantic import BaseModel, ConfigDict, Field


log = logging.getLogger("nex.legal")
DOCUMENTS = {"privacy": "Privacy policy", "terms": "Terms of service"}
MAX_BYTES = 200_000
CHANGED = "The terms or the privacy policy changed a moment ago. Reload the page and read them again."
_current = None


class LegalDocumentError(ValueError):
    pass


def load(env=None):
    """Both texts with one version for the pair, or None if the operator has not set any."""
    folder = (os.environ if env is None else env).get("NEX_LEGAL_DIR", "").strip()
    if not folder:
        return None
    if not Path(folder).is_absolute():
        raise LegalDocumentError("NEX_LEGAL_DIR must be an absolute path")
    # Raw HTML stays text, and links to scripts are refused by the parser.
    parser = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
    digest, documents = hashlib.sha256(), {}
    for kind in DOCUMENTS:
        name = f"{kind}.md"
        try:
            with (Path(folder) / name).open("rb") as stream:
                content = stream.read(MAX_BYTES + 1)
            text = content.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            raise LegalDocumentError(f"NEX_LEGAL_DIR must contain a readable {name}") from None
        if len(content) > MAX_BYTES or len(text.strip()) < 200:
            raise LegalDocumentError(f"{name} in NEX_LEGAL_DIR is empty, too short or too long")
        if "[[" in text or "]]" in text:
            raise LegalDocumentError(
                f"{name} in NEX_LEGAL_DIR is still a draft: fill in everything in double brackets")
        digest.update(hashlib.sha256(content).digest())
        documents[kind] = parser.render(text)
    return {"version": digest.hexdigest()[:32], "documents": documents}


def start():
    """Read the texts once, so that they change only with a restart."""
    global _current
    _current = load()
    if _current is None and os.getenv("NEX_ALLOW_PUBLIC_REGISTRATION", "").lower() == "true":
        log.warning("Customers can register, but NEX_LEGAL_DIR has no privacy policy and terms")


def check(version):
    """Called before an account is created. The customer must have seen the current texts."""
    if _current and version != _current["version"]:
        raise HTTPException(409 if version else 422,
                            CHANGED if version else "Accept the terms to create an account")


def record(conn, owner):
    if _current:
        conn.execute("INSERT OR IGNORE INTO legal_acceptances(owner_id,version) VALUES (?,?)",
                     (owner, _current["version"]))


class Acceptance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: str = Field(min_length=1, max_length=64)


def router(database, current_customer):
    api = APIRouter()

    def state(conn, owner):
        if not _current:
            return {"available": False, "accepted_at": None, "asked_before": False}
        rows = dict(conn.execute(
            "SELECT version,accepted_at FROM legal_acceptances WHERE owner_id=?", (owner,)).fetchall())
        return {"available": True, "version": _current["version"],
                "accepted_at": rows.get(_current["version"]), "asked_before": bool(rows)}

    @api.get("/legal")
    def texts():
        if not _current:
            return {"available": False}
        return {"available": True, "version": _current["version"], "documents": [
            {"kind": kind, "title": title, "html": _current["documents"][kind]}
            for kind, title in DOCUMENTS.items()]}

    @api.get("/legal/acceptance")
    def acceptance(customer=Depends(current_customer)):
        with database().read() as conn:
            return state(conn, customer["id"])

    @api.post("/legal/acceptance")
    def accept(body: Acceptance, customer=Depends(current_customer)):
        if not _current:
            raise HTTPException(404, "There is nothing to accept")
        check(body.version)
        with database().transaction() as conn:
            record(conn, customer["id"])
            return state(conn, customer["id"])

    return api
