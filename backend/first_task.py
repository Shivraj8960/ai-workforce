"""The guide that leads a new customer from sign-up to the first finished file.

Nothing here is stored: every step is read from what the customer really did. Approving and
starting a plan stay the customer's own decisions, in the workforce view.
"""

import time

from fastapi import APIRouter, Depends

from agent_executor import FAILURES
from model_gateway import ModelRoutingError, select


SHOW_RESULT = 7 * 86400  # How long the first result stays on the dashboard.
EXAMPLES = [
    {"label": "Welcome guide", "format": "md", "objective":
        "Write a one-page welcome guide for a new employee in a small company, "
        "with a checklist for the first week."},
    {"label": "Payment reminder", "format": "md", "objective":
        "Write a polite email to a customer whose invoice is two weeks late. "
        "Add a second, firmer version."},
    {"label": "Simple web page", "format": "html", "objective":
        "Create a simple web page that introduces a small bakery, "
        "with opening hours and contact details that I can fill in."},
]


def _model(db, owner):
    """Whether an employee could work now. Without this, the first plan fails only after approval."""
    with db.read() as conn:
        agent = conn.execute("""
            SELECT name,provider FROM agents WHERE owner_id=? ORDER BY name<>'Writer',name LIMIT 1
        """, (owner,)).fetchone()
        allowed = conn.execute(
            "SELECT external_context_allowed FROM knowledge_settings WHERE owner_id=?", (owner,)).fetchone()
    allowed = bool(allowed and allowed["external_context_allowed"])

    def refusal(external):
        try:
            select(db, owner, dict(agent), external_context_allowed=external)
        except ModelRoutingError as exc:
            return str(exc)

    code = refusal(allowed)
    if code in (None, "provider_paused"):  # A pause is over before the first plan is approved.
        return {"ready": True, "problem": None, "message": None}
    if not allowed and code == "no_eligible_model" and refusal(True) != code:
        return {"ready": False, "problem": "permission", "message": (
            "The AI models here run at an outside provider. Your employees can start "
            "as soon as you allow your texts to be sent there.")}
    return {"ready": False, "problem": "model",
            "message": FAILURES.get(code, "No AI model can work for you yet. Look under AI Models.")}


def router(database, current_customer):
    api = APIRouter()

    @api.get("/first-task")
    def first_task(customer=Depends(current_customer)):
        db, owner = database(), customer["id"]
        with db.read() as conn:
            finished = conn.execute("""
                SELECT id,completed_at FROM workflows WHERE owner_id=? AND status='completed' LIMIT 2
            """, (owner,)).fetchall()
            if len(finished) > 1 or finished and (finished[0]["completed_at"] or 0) < time.time() - SHOW_RESULT:
                return {"show": False}
            work = conn.execute("""
                SELECT id,status,objective,
                    status='approved' AND coalesce(approved_until,0)<=unixepoch() AS approval_expired
                FROM workflows WHERE owner_id=? AND status<>'cancelled'
                ORDER BY status='completed' DESC,created_at DESC,rowid DESC LIMIT 1
            """, (owner,)).fetchone()
            file = conn.execute("""
                SELECT d.id,f.name FROM workflow_deliverables d
                JOIN customer_files f ON f.owner_id=d.owner_id AND f.id=d.file_id
                WHERE d.owner_id=? AND d.workflow_id=? AND d.accepted=1 ORDER BY d.created_at,d.id LIMIT 1
            """, (owner, work["id"])).fetchone() if finished else None
        return {
            "show": True, "customer": owner, "model": _model(db, owner),
            "work": {**dict(work), "approval_expired": bool(work["approval_expired"])} if work else None,
            "file": {"name": file["name"], "download": f"/workflows/{work['id']}/deliverables/{file['id']}"}
            if file else None,
            "examples": EXAMPLES,
        }

    return api
