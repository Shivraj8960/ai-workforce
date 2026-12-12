"""Task payload shared by the planner, persistence layer and HTTP API."""

from pydantic import BaseModel, Field


class Task(BaseModel):
    id: str
    title: str
    description: str = ""
    assigned_to: str | None = None
    status: str = "pending"
    priority: str = "medium"
    dependencies: list[str] = Field(default_factory=list)
    result: str | None = None
    approval_status: str = "not_required"
    provider: str | None = None
    project_id: str | None = None
    owner_id: str | None = None
    control: str = "active"
    review: bool = False
    tool: str | None = None
    state: str | None = None
