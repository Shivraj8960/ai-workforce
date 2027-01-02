"""Customer authentication and privileged account operations."""

import os
import re
import secrets
import uuid
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

import account_data
import legal
import spending
import two_step
import work_updates
from ai_credentials import CredentialStorageError
from auth import hash_password, verify_password
from database import identity
from database.repositories import Customers, audit
from mailer import send_link, send_two_step_notice
from security import limit_auth, password_accepted


PUBLIC_AUTH = {
    "/auth/register", "/auth/login", "/auth/refresh", "/auth/forgot-password",
    "/auth/reset-password", "/auth/resend-verification", "/auth/verify-email",
}
_DUMMY = hash_password(secrets.token_urlsafe(32))


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Address(Input):
    email: str = Field(min_length=5, max_length=254)

    @field_validator("email")
    @classmethod
    def normalize(cls, value):
        email = value.strip().lower()
        local, _, domain = email.partition("@")
        if (not re.fullmatch(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}", local)
                or local.startswith(".") or local.endswith(".") or ".." in local
                or "." not in domain or any(not re.fullmatch(
                    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part
                ) for part in domain.split("."))):
            raise ValueError("Invalid email address")
        return email


class CustomerLogin(Address):
    password: str = Field(min_length=1, max_length=1024, repr=False)
    # Of the authenticator app, or a recovery code. Asked for with the answer "code_required".
    code: str | None = Field(default=None, min_length=1, max_length=40, repr=False)


class CustomerRegister(Address):
    password: str = Field(min_length=12, max_length=72, repr=False)
    # Version of the terms and privacy policy that the customer saw, where the operator has any.
    accepted_version: str | None = Field(default=None, min_length=1, max_length=64)


class Refresh(Input):
    refresh_token: str = Field(min_length=1, max_length=256, repr=False)


class Confirmation(Input):
    token: str = Field(min_length=1, max_length=256, repr=False)


class Reset(Confirmation):
    new_password: str = Field(min_length=12, max_length=72, repr=False)


class Reauthenticate(Input):
    current_password: str = Field(min_length=1, max_length=1024, repr=False)


class TwoStepCode(Input):
    code: str = Field(min_length=1, max_length=40, repr=False)


class ChangeTwoStep(Reauthenticate, TwoStepCode):
    pass


class DeleteAccount(Reauthenticate):
    email: str = Field(min_length=1, max_length=254)


class ChangePassword(Reauthenticate):
    new_password: str = Field(min_length=12, max_length=72, repr=False)


class ChangeRole(Reauthenticate):
    role: Literal["customer", "workspace_admin"]


class ChangeStatus(Reauthenticate):
    active: bool


class ChangeSpendingLimit(Reauthenticate):
    limit_micros: int | None = Field(ge=0, le=spending.MAX_LIMIT)


class EmailSettings(Input):
    work_updates: bool


def new_hash(password):
    try:
        return hash_password(password)
    except ValueError:
        raise HTTPException(422, "Use at least 12 characters and at most 72 UTF-8 bytes.") from None


def require_admin(customer, *, platform=False):
    allowed = {"platform_admin"} if platform else {"workspace_admin", "platform_admin"}
    if customer["role"] not in allowed or customer["email_verified_at"] is None:
        raise HTTPException(403, "Administrator permission required")
    return customer


def reauthenticate(db, customer, request, password):
    reservation = limit_auth(db, request, "reauth", customer["id"])
    with db.read() as conn:
        row = conn.execute("SELECT password_hash FROM customers WHERE id=? AND is_active=1",
                           (customer["id"],)).fetchone()
    valid = row and verify_password(password, row["password_hash"])
    with db.transaction() as conn:
        if valid:
            password_accepted(conn, reservation)
            return
        identity.event(conn, "reauth.failed", customer["id"])
    raise HTTPException(403, "Current password is incorrect")


def limit_codes(db, request, owner, password_hash):
    """A guesser who knows the password gets few codes a day.

    The budget belongs to the password. After a reset the guesser cannot lock the customer out.
    """
    return limit_auth(db, request, "code", f"{owner}:{identity.digest(password_hash).hex()}",
                      per_identity=20, per_ip=200, window=86400)


WRONG_CODE = "This code is not correct or was used before. Wait for the next code and try again."
NO_TWO_STEP = "Two-step sign-in is not available on this server at the moment."


def recheck(conn, customer):
    # Fence concurrent logout, password/role changes and deactivation while
    # bcrypt was running outside the SQLite writer.
    fresh = identity.revalidate(conn, customer)
    if not fresh:
        raise HTTPException(401, "Session expired")
    return fresh


def router(database, current_customer, disconnect):
    api = APIRouter()
    current = Depends(current_customer)

    def queue(conn, background, owner, email, purpose):
        token = identity.challenge(conn, owner, purpose)
        background.add_task(send_link, database(), owner, email, purpose, token)

    def notify(background, account, kind):
        background.add_task(send_two_step_notice, database(), account["id"], account["email"], kind)

    def use_code(conn, owner, code, reservation):
        try:
            method = two_step.check(conn, owner, code)
        except CredentialStorageError:
            # Never let anybody in with the password alone because a key is missing.
            raise HTTPException(503, NO_TWO_STEP) from None
        if method:
            password_accepted(conn, reservation)
        return method

    def code_budget(db, customer, request):
        with db.read() as conn:
            row = conn.execute("SELECT password_hash FROM customers WHERE id=?", (customer["id"],)).fetchone()
        return limit_codes(db, request, customer["id"], row["password_hash"])

    @api.post("/auth/register", status_code=201)
    def register(body: CustomerRegister, request: Request, background: BackgroundTasks):
        if (os.getenv("NEX_ENV", "production").lower() != "development" and
                os.getenv("NEX_ALLOW_PUBLIC_REGISTRATION", "").lower() != "true"):
            raise HTTPException(403, "Registration is disabled")
        db = database()
        limit_auth(db, request, "register", body.email, per_ip=10, window=900)
        legal.check(body.accepted_version)
        required = os.getenv("NEX_REQUIRE_EMAIL_VERIFICATION", "true").lower() != "false"
        password_hash = new_hash(body.password)
        owner = "CUSTOMER-" + uuid.uuid4().hex.upper()
        with db.transaction() as conn:
            customers = Customers(conn)
            if customers.for_login(body.email):
                if required:
                    return {"status": "verification_required"}
                raise HTTPException(409, "Email is already registered")
            customers.create(owner, body.email, password_hash, verification_required=required)
            legal.record(conn, owner)
            identity.event(conn, "customer.registered", owner)
            if required:
                queue(conn, background, owner, body.email, "verify")
                return {"status": "verification_required"}
            return {"status": "registered", **identity.start_session(conn, owner)}

    @api.post("/auth/login")
    def login(body: CustomerLogin, request: Request, background: BackgroundTasks):
        db = database()
        reservation = limit_auth(db, request, "login", body.email)
        with db.read() as conn:
            row = Customers(conn).for_login(body.email)
            second = row is not None and two_step.enabled(conn, row["id"])
        valid = verify_password(body.password, row["password_hash"] if row else _DUMMY)
        code_reservation = (limit_codes(db, request, row["id"], row["password_hash"])
                            if valid and second and body.code else None)
        problem = "Invalid email or password"
        with db.transaction() as conn:
            account = Customers(conn).for_login(body.email)
            if (valid and row and account and account["id"] == row["id"]
                    and account["password_hash"] == row["password_hash"] and account["is_active"]):
                if identity.enabled(account):
                    method = None
                    if two_step.enabled(conn, account["id"]):
                        if not code_reservation:
                            password_accepted(conn, reservation)
                            return {"status": "code_required"}
                        method = use_code(conn, account["id"], body.code, code_reservation)
                        if not method:
                            problem = WRONG_CODE
                    if problem != WRONG_CODE:
                        password_accepted(conn, reservation)
                        if method == "recovery":
                            notify(background, account, "recovery")
                        return {"status": "authenticated", **identity.start_session(conn, account["id"])}
                elif account["verification_required"] and account["email_verified_at"] is None:
                    raise HTTPException(403, "Verify your email before signing in")
            identity.event(conn, "login.code_failed" if problem == WRONG_CODE else "login.failed",
                           account["id"] if account else None)
        raise HTTPException(401, problem)

    @api.post("/auth/refresh")
    def refresh(body: Refresh, request: Request):
        db = database()
        limit_auth(db, request, "refresh", per_ip=90)
        with db.transaction() as conn:
            result = identity.rotate(conn, body.refresh_token)
        if not result:
            raise HTTPException(401, "Invalid or expired refresh token")
        return {"status": "refreshed", **result}

    @api.get("/auth/me")
    def me(customer=current):
        return {"id": customer["id"], "email": customer["email"], "role": customer["role"],
                "email_verified": customer["email_verified_at"] is not None,
                "session_expires_at": customer["expires_at"]}

    @api.get("/auth/two-step")
    def two_step_status(customer=current):
        with database().read() as conn:
            return two_step.status(conn, customer["id"])

    @api.post("/auth/two-step/start")
    def start_two_step(body: Reauthenticate, request: Request, customer=current):
        db = database()
        reauthenticate(db, customer, request, body.current_password)
        with db.transaction() as conn:
            recheck(conn, customer)
            try:
                setup = two_step.start(conn, customer["id"], customer["email"])
            except CredentialStorageError:
                raise HTTPException(503, NO_TWO_STEP) from None
            if not setup:
                raise HTTPException(409, "Two-step sign-in is already on")
        return setup

    @api.post("/auth/two-step/confirm")
    def confirm_two_step(body: TwoStepCode, request: Request, background: BackgroundTasks, customer=current):
        db = database()
        reservation = code_budget(db, customer, request)
        with db.transaction() as conn:
            recheck(conn, customer)
            try:
                codes = two_step.confirm(conn, customer["id"], body.code)
            except CredentialStorageError:
                raise HTTPException(503, NO_TWO_STEP) from None
            if codes:
                password_accepted(conn, reservation)
                # The other sessions were opened with the password alone.
                for row in conn.execute("SELECT id FROM sessions WHERE owner_id=? AND id<>? AND revoked_at IS NULL",
                                        (customer["id"], customer["session_id"])).fetchall():
                    identity.revoke(conn, customer["id"], row["id"])
        if not codes:
            raise HTTPException(403, "This code is not correct. Check the time on your phone, or start again.")
        notify(background, customer, "on")
        return {"recovery_codes": codes}

    def change_two_step(body, request, background, customer, change):
        db = database()
        reauthenticate(db, customer, request, body.current_password)
        reservation = code_budget(db, customer, request)
        with db.transaction() as conn:
            recheck(conn, customer)
            method = use_code(conn, customer["id"], body.code, reservation)
            if method:
                result = change(conn, customer["id"])
            else:
                identity.event(conn, "two_step.code_failed", customer["id"])
        if not method:
            raise HTTPException(403, WRONG_CODE)
        if method == "recovery":
            notify(background, customer, "recovery")
        return result

    @api.post("/auth/two-step/recovery-codes")
    def replace_recovery_codes(body: ChangeTwoStep, request: Request, background: BackgroundTasks, customer=current):
        return {"recovery_codes": change_two_step(body, request, background, customer, two_step.new_recovery_codes)}

    @api.post("/auth/two-step/disable")
    def disable_two_step(body: ChangeTwoStep, request: Request, background: BackgroundTasks, customer=current):
        change_two_step(body, request, background, customer, two_step.disable)
        notify(background, customer, "off")
        return {"status": "disabled"}

    @api.get("/auth/emails")
    def emails(customer=current):
        with database().read() as conn:
            return work_updates.status(conn, customer["id"])

    @api.put("/auth/emails")
    def change_emails(body: EmailSettings, customer=current):
        with database().transaction() as conn:
            recheck(conn, customer)
            work_updates.choose(conn, customer["id"], body.work_updates)
            return work_updates.status(conn, customer["id"])

    @api.get("/auth/sessions")
    def sessions(customer=current):
        with database().read() as conn:
            rows = conn.execute("""
                SELECT id,created_at,last_seen,expires_at FROM sessions
                WHERE owner_id=? AND revoked_at IS NULL AND expires_at>unixepoch()
                  AND last_seen>unixepoch()-? ORDER BY created_at DESC
            """, (customer["id"], identity.IDLE_SECONDS))
            return {"sessions": [dict(row, current=row["id"] == customer["session_id"]) for row in rows]}

    @api.delete("/auth/sessions/{session_id}")
    def revoke_session(session_id: str, customer=current):
        with database().transaction() as conn:
            recheck(conn, customer)
            if not identity.revoke(conn, customer["id"], session_id):
                raise HTTPException(404, "Session not found")
        return {"status": "revoked"}

    @api.post("/auth/logout")
    def logout(customer=current):
        with database().transaction() as conn:
            identity.revoke(conn, customer["id"], customer["session_id"])
        return {"status": "logged_out"}

    @api.post("/auth/logout-all")
    def logout_all(customer=current):
        with database().transaction() as conn:
            recheck(conn, customer)
            identity.revoke(conn, customer["id"])
        return {"status": "logged_out"}

    def request_link(body, request, background, purpose):
        db = database()
        limit_auth(db, request, purpose + "_request", body.email, per_identity=3, window=900)
        with db.transaction() as conn:
            account = Customers(conn).for_login(body.email)
            if account and account["is_active"] and (purpose == "reset" or account["email_verified_at"] is None):
                queue(conn, background, account["id"], account["email"], purpose)
        return {"status": "accepted"}

    @api.post("/auth/forgot-password", status_code=202)
    def forgot(body: Address, request: Request, background: BackgroundTasks):
        return request_link(body, request, background, "reset")

    @api.post("/auth/resend-verification", status_code=202)
    def resend(body: Address, request: Request, background: BackgroundTasks):
        return request_link(body, request, background, "verify")

    @api.post("/auth/verify-email")
    def verify(body: Confirmation, request: Request):
        db = database()
        limit_auth(db, request, "verify")
        with db.transaction() as conn:
            owner = identity.consume_challenge(conn, body.token, "verify")
            if owner:
                conn.execute("UPDATE customers SET email_verified_at=unixepoch() WHERE id=?", (owner,))
                identity.revoke(conn, owner)
        if not owner:
            raise HTTPException(400, "Invalid or expired link")
        return {"status": "verified"}

    @api.post("/auth/reset-password")
    def reset(body: Reset, request: Request):
        db = database()
        limit_auth(db, request, "reset", per_ip=10)
        password_hash = new_hash(body.new_password)
        with db.transaction() as conn:
            owner = identity.consume_challenge(conn, body.token, "reset")
            if owner:
                Customers(conn).update(owner, password_hash=password_hash)
        if not owner:
            raise HTTPException(400, "Invalid or expired link")
        return {"status": "password_reset"}

    @api.post("/auth/change-password")
    def change_password(body: ChangePassword, request: Request, customer=current):
        db = database()
        reauthenticate(db, customer, request, body.current_password)
        password_hash = new_hash(body.new_password)
        with db.transaction() as conn:
            recheck(conn, customer)
            Customers(conn).update(customer["id"], password_hash=password_hash)
            identity.event(conn, "password.changed", customer["id"])
        return {"status": "password_changed"}

    def update_status(conn, target, active, background):
        if not active:
            for row in conn.execute("SELECT id FROM devices WHERE owner_id=? AND status='active'", (target,)):
                background.add_task(disconnect, row["id"])
        Customers(conn).update(target, active=active)
        identity.event(conn, "account.activated" if active else "account.deactivated", target)

    @api.post("/auth/deactivate")
    def deactivate(body: Reauthenticate, request: Request, background: BackgroundTasks, customer=current):
        db = database()
        reauthenticate(db, customer, request, body.current_password)
        with db.transaction() as conn:
            if recheck(conn, customer)["role"] == "platform_admin":
                raise HTTPException(403, "Platform administrators cannot deactivate themselves")
            update_status(conn, customer["id"], False, background)
        return {"status": "deactivated"}

    @api.post("/auth/export")
    def export(body: Reauthenticate, request: Request, customer=current):
        db = database()
        reauthenticate(db, customer, request, body.current_password)
        limit_auth(db, request, "export", customer["id"], window=3600)
        with db.transaction() as conn:
            recheck(conn, customer)
            audit(conn, customer["id"], "account.exported", customer["id"])
        archive = account_data.export(db, customer["id"])
        size = archive.seek(0, 2)
        archive.seek(0)

        def chunks():
            with archive:
                while chunk := archive.read(1 << 16):
                    yield chunk

        return StreamingResponse(chunks(), media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="nex-ai-data.zip"',
            "Content-Length": str(size), "Cache-Control": "no-store",
        })

    def erase(db, target, body, background, authorize):
        for device in account_data.delete(db, target, body.email.strip(), authorize):
            background.add_task(disconnect, device)
        return {"status": "deleted"}

    @api.post("/auth/delete")
    def delete(body: DeleteAccount, request: Request, background: BackgroundTasks, customer=current):
        db = database()
        reauthenticate(db, customer, request, body.current_password)
        return erase(db, customer["id"], body, background, lambda conn, account: recheck(conn, customer))

    @api.get("/admin/customers")
    def customers(customer=current, offset: int = Query(default=0, ge=0, le=2147483647)):
        require_admin(customer, platform=True)
        with database().read() as conn:
            rows = conn.execute("""
                SELECT c.id,c.email,c.role,c.is_active,c.email_verified_at IS NOT NULL AS email_verified,
                    l.platform_micros AS ai_limit_micros,
                    EXISTS(SELECT 1 FROM two_step_sign_in t
                           WHERE t.owner_id=c.id AND t.enabled_at IS NOT NULL) AS two_step,
                    (SELECT coalesce(sum(s.platform_micros),0) FROM ai_spending s
                     WHERE s.owner_id=c.id AND s.month=strftime('%Y-%m','now')) AS ai_spent_micros
                FROM customers c LEFT JOIN ai_spending_limits l ON l.owner_id=c.id
                WHERE c.deleted_at IS NULL ORDER BY c.id LIMIT 51 OFFSET ?
            """, (offset,)).fetchall()
            return {"customers": [dict(row) for row in rows[:50]], "has_more": len(rows) > 50,
                    "default_ai_limit_micros": spending.default_limit()}

    def admin_change(target, body, request, customer, background=None):
        require_admin(customer, platform=True)
        db = database()
        reauthenticate(db, customer, request, body.current_password)
        with db.transaction() as conn:
            require_admin(recheck(conn, customer), platform=True)
            account = Customers(conn).get(target)
            if not account or account["deleted_at"] is not None:
                raise HTTPException(404, "Account not found")
            if account["role"] == "platform_admin":
                raise HTTPException(403, "Protected platform account")
            if isinstance(body, ChangeStatus):
                update_status(conn, target, body.active, background)
                operation = "activated" if body.active else "deactivated"
            elif isinstance(body, ChangeSpendingLimit):
                spending.set_limit(conn, target, "platform_micros", body.limit_micros)
                operation = "ai_limit_changed"
            elif type(body) is Reauthenticate:
                if not two_step.disable(conn, target):
                    raise HTTPException(409, "Two-step sign-in is not on for this account")
                notify(background, account, "off_by_operator")
                operation = "two_step_disabled"
            else:
                if body.role != "customer" and (not account["is_active"] or account["email_verified_at"] is None):
                    raise HTTPException(409, "An active verified account is required")
                conn.execute("UPDATE customers SET role=? WHERE id=?", (body.role, target))
                identity.event(conn, "account.role_changed", target)
                operation = "role." + body.role
            audit(conn, customer["id"], "admin." + operation, target)
        return {"status": "updated"}

    @api.post("/admin/customers/{target}/role")
    def change_role(target: str, body: ChangeRole, request: Request, customer=current):
        return admin_change(target, body, request, customer)

    @api.post("/admin/customers/{target}/ai-limit")
    def change_ai_limit(target: str, body: ChangeSpendingLimit, request: Request, customer=current):
        """The operator's own limit for calls with the operator's keys. Null returns to the default."""
        return admin_change(target, body, request, customer)

    @api.post("/admin/customers/{target}/two-step/disable")
    def disable_customer_two_step(target: str, body: Reauthenticate, request: Request, background: BackgroundTasks,
                                  customer=current):
        """For a customer who lost the phone and all recovery codes. The operator checks who is asking."""
        return admin_change(target, body, request, customer, background)

    @api.post("/admin/customers/{target}/status")
    def change_status(target: str, body: ChangeStatus, request: Request, background: BackgroundTasks,
                      customer=current):
        return admin_change(target, body, request, customer, background)

    @api.post("/admin/customers/{target}/delete")
    def delete_customer(target: str, body: DeleteAccount, request: Request, background: BackgroundTasks,
                        customer=current):
        """For a customer who cannot sign in any more, and after an older backup was restored."""
        require_admin(customer, platform=True)
        db = database()
        reauthenticate(db, customer, request, body.current_password)

        def authorize(conn, account):
            require_admin(recheck(conn, customer), platform=True)
            if account["is_active"]:
                raise HTTPException(409, "Deactivate the account first")
            audit(conn, customer["id"], "admin.deleted", target)

        return erase(db, target, body, background, authorize)

    return api
