"""Authenticated routes for connected apps and the changes employees ask for."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field, StringConstraints

from accounts import Input
from ai_credentials import CredentialStorageError
from database.repositories import NotFound
from . import app_sign_in, connections, known_apps
from .mcp_client import AppError
from .store import Workforce
from .workflows import Workflows


Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Token = Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{8,8000}$")]


class NewConnection(Input):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,29}$")
    url: str = Field(min_length=10, max_length=2000, repr=False)
    token: Token | None = Field(default=None, repr=False)


class NewToken(Input):
    token: Token = Field(repr=False)


class Permission(Input):
    name: str = Field(min_length=1, max_length=128)
    digest: Digest
    mode: Literal["off", "read", "approve"]


class Permissions(Input):
    tools: list[Permission] = Field(min_length=1, max_length=200)


class SignIn(Input):
    state: str = Field(min_length=20, max_length=200)
    code: str = Field(min_length=1, max_length=4000, repr=False)
    iss: str | None = Field(default=None, max_length=2000)


class Decision(Input):
    digest: Digest


def router(database, current_customer, repository):
    api = APIRouter(prefix="/connections")
    current = Depends(current_customer)

    def available():
        if not connections.enabled():
            raise HTTPException(409, "Connected apps are switched off on this server")

    def contact(function, *args, **options):
        """Errors of an app or its sign-in server are fixed texts or short, cleaned answers."""
        try:
            return function(*args, **options)
        except AppError as exc:
            raise HTTPException(422, str(exc)) from None
        except NotFound as exc:
            raise HTTPException(404, exc.args[0]) from None
        except CredentialStorageError:
            raise HTTPException(503, "Encrypted storage is not set up on this server") from None

    def view(customer, connection_id, sign_in=None):
        with repository(connections.Connections, customer) as store:
            return {"connection": store.view(connection_id), "sign_in": sign_in}

    @api.get("/client.json")
    def client():
        available()
        return app_sign_in.client_document()

    @api.get("")
    def overview(customer=current):
        with repository(connections.Actions, customer, write=True) as actions:
            actions.tidy()
            return {"enabled": connections.enabled(), "apps": known_apps.offered(), "actions": actions.list(),
                    "connections": connections.Connections(actions.conn, customer["id"]).list()}

    @api.post("", status_code=201)
    def connect(body: NewConnection, customer=current):
        available()
        url = connections.address(body.url)
        if not url:
            raise HTTPException(422, "Use the public https address of the app")
        with repository(Workforce, customer, write=True) as workforce:
            connection_id = contact(
                connections.Connections(workforce.conn, customer["id"]).add, body.name, url, body.token)
            workforce.record("app.connected", connection_id)
        try:
            sign_in = contact(connections.refresh, database(), customer["id"], connection_id)
        except HTTPException:
            # Nothing useful was stored yet, so a typing mistake leaves no dead entry behind.
            with repository(connections.Connections, customer, write=True) as store:
                store.remove(connection_id)
            raise
        return view(customer, connection_id, sign_in)

    @api.post("/sign-in")
    def finish_sign_in(body: SignIn, customer=current):
        available()
        with repository(connections.Connections, customer, write=True) as store:
            connection_id, grant = contact(store.take_sign_in, body.state)
        sign_in = contact(connections.finish_sign_in, database(), customer["id"], connection_id, grant,
                          body.code, body.iss)
        return view(customer, connection_id, sign_in)

    @api.post("/{connection_id}/refresh")
    def refresh(connection_id: str, customer=current):
        available()
        return view(customer, connection_id, contact(connections.refresh, database(), customer["id"], connection_id))

    @api.put("/{connection_id}/token")
    def replace_token(connection_id: str, body: NewToken, customer=current):
        available()
        with repository(connections.Connections, customer, write=True) as store:
            _row, secret = contact(store.secret, connection_id)
            contact(store.store, connection_id, {"url": secret["url"], "token": body.token}, "token")
        return view(customer, connection_id, contact(
            connections.refresh, database(), customer["id"], connection_id, signed_in=True))

    @api.put("/{connection_id}/tools")
    def permit(connection_id: str, body: Permissions, customer=current):
        available()
        with repository(Workforce, customer, write=True) as workforce:
            store = connections.Connections(workforce.conn, customer["id"])
            store.permit(connection_id, [item.model_dump() for item in body.tools])
            workforce.record("app.permissions", connection_id)
            return {"connection": store.view(connection_id)}

    @api.delete("/{connection_id}")
    def disconnect(connection_id: str, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            connections.Connections(workforce.conn, customer["id"]).remove(connection_id)
            workforce.record("app.disconnected", connection_id)
        return {"removed": connection_id}

    @api.post("/actions/{action_id}/approve")
    def approve(action_id: str, body: Decision, customer=current):
        available()
        with repository(Workforce, customer, write=True) as workforce:
            row, tool = connections.Actions(workforce.conn, customer["id"]).start(action_id, body.digest)
            workforce.record("app_action.approved", action_id)
        status, text = connections.perform(database(), customer["id"], row, tool)
        with repository(Workforce, customer, write=True) as workforce:
            workforce.record("app_action." + status, action_id)
            Workflows(workforce.conn, customer["id"]).event(row["workflow_id"], "action." + status, {
                "id": action_id, "app": row["app"], "tool": row["tool"]}, row["task_id"])
        return {"id": action_id, "status": status, "result": text[:6000]}

    @api.post("/actions/{action_id}/reject")
    def reject(action_id: str, body: Decision, customer=current):
        with repository(Workforce, customer, write=True) as workforce:
            connections.Actions(workforce.conn, customer["id"]).reject(action_id, body.digest)
            workforce.record("app_action.rejected", action_id)
        return {"id": action_id, "status": "rejected"}

    return api
