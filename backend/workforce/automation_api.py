"""Customer routes for automations, and the address that other systems call."""

import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field, model_validator

from accounts import Input
from security import limit_auth
from . import automations
from .automations import Automations


HOOKS = "/hooks/"


class Schedule(Input):
    every: Literal["hour", "day", "weekday", "week", "month"]
    time: str = Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    weekday: int | None = Field(default=None, ge=0, le=6)  # Monday is 0.
    day: int | None = Field(default=None, ge=1, le=31)  # The last day in shorter months.
    timezone: str = Field(max_length=100)

    @model_validator(mode="after")
    def complete(self):
        if ((self.every == "week") != (self.weekday is not None) or (self.every == "month") != (self.day is not None)
                or automations.zone(self.timezone) is None):
            raise ValueError("Incomplete schedule")
        return self


class NewAutomation(Input):
    workflow_id: str = Field(pattern=r"^WF-[a-f0-9]{32}$")
    name: str = Field(min_length=1, max_length=100)
    mode: Literal["ask", "run"]
    schedule: Schedule | None = None

    @model_validator(mode="after")
    def nonblank(self):
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("Name must not be blank")
        return self


async def _body(request: Request):
    return await request.body()


def router(database, current_customer, repository):
    api = APIRouter()
    current = Depends(current_customer)

    def change(customer, automation_id, event, action):
        with repository(Automations, customer, write=True) as store:
            result = action(store)
            store.record("automation." + event, automation_id)
            return {"automation": store.view(automation_id), **(result or {})}

    @api.get("/automations")
    def overview(customer=current):
        with repository(Automations, customer) as store:
            return {"automations": store.list()}

    @api.post("/automations", status_code=201)
    def create(body: NewAutomation, customer=current):
        with repository(Automations, customer, write=True) as store:
            schedule = body.schedule.model_dump(exclude_none=True) if body.schedule else None
            automation_id, key = store.create(body.workflow_id, body.name, body.mode, schedule)
            store.record("automation.created", automation_id)
            return {"automation": store.view(automation_id), "key": key}  # The key is shown only now.

    @api.post("/automations/{automation_id}/pause")
    def pause(automation_id: str, customer=current):
        return change(customer, automation_id, "paused", lambda store: store.pause(automation_id))

    @api.post("/automations/{automation_id}/resume")
    def resume(automation_id: str, customer=current):
        return change(customer, automation_id, "resumed", lambda store: store.resume(automation_id))

    @api.post("/automations/{automation_id}/key")
    def new_key(automation_id: str, customer=current):
        return change(customer, automation_id, "key_replaced", lambda store: {"key": store.new_key(automation_id)})

    @api.post("/automations/{automation_id}/run")
    def run_now(automation_id: str, customer=current):
        with repository(Automations, customer, write=True) as store:
            run_id = store.request(automation_id, by_hand=True)
        automations.launch(database(), customer["id"], run_id)
        with repository(Automations, customer) as store:
            return {"automation": store.view(automation_id)}

    @api.delete("/automations/{automation_id}")
    def remove(automation_id: str, customer=current):
        with repository(Automations, customer, write=True) as store:
            store.remove(automation_id)
            store.record("automation.deleted", automation_id)
        return {"removed": automation_id}

    @api.post(HOOKS + "{automation_id}", status_code=202)
    def hook(automation_id: str, request: Request, body: bytes = Depends(_body)):
        """Starts a run with a key of its own, never with a customer session."""
        limit_auth(database(), request, "hook", automation_id, per_identity=60, per_ip=300, window=60)
        keys, event_keys = (request.headers.getlist(name) for name in ("x-nex-hook-key", "idempotency-key"))
        if len(keys) != 1 or len(keys[0]) > 200:
            raise HTTPException(401, "Unknown address or key")
        event_key = event_keys[0] if event_keys else None
        if len(event_keys) > 1 or event_key is not None and not (
                1 <= len(event_key) <= 200 and event_key.isascii() and event_key.isprintable()):
            raise HTTPException(422, "Invalid Idempotency-Key")
        if len(body) > automations.MAX_EVENT_BYTES:
            raise HTTPException(413, "An event may hold at most 64 KB")
        event = None
        if body:
            try:
                event = json.dumps(json.loads(body), ensure_ascii=False, allow_nan=False).encode()
            except (ValueError, RecursionError):
                raise HTTPException(422, "The body must be JSON") from None
        return automations.receive(database(), automation_id, keys[0], event, event_key)

    return api
