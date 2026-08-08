"""Unified project session request/response schemas."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

SessionRole = Literal["planning", "executing", "mapping", "sidecar"]
MessageRole = Literal["system", "user", "assistant", "tool"]
TurnStatus = Literal[
    "queued",
    "running",
    "retrying",
    "waiting_child",
    "completed",
    "blocked",
    "failed",
    "interrupted",
    "cancelled",
]


class ProjectSessionCreateSchema(BaseModel):
    """Validate session creation; project/title input exits as a planning conversation request."""

    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1)
    title: str = Field(default="New conversation", min_length=1, max_length=500)


class ProjectSessionReadSchema(BaseModel):
    """Serialize shared runtime state; ORM input exits with project availability and role."""

    id: str
    project_id: str
    project_path: str
    title: str
    role: SessionRole
    status: str
    available: bool
    readonly_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class SessionRoleChangeSchema(BaseModel):
    """Validate a role transition; role/actor/confirmation input gates user-owned switching."""

    model_config = ConfigDict(extra="forbid")
    role: SessionRole
    actor: Literal["user", "agent"]
    confirmed: bool = False


class ProjectMessageCreateSchema(BaseModel):
    """Validate one message write; role/content/tool input exits as persistence-ready data."""

    model_config = ConfigDict(extra="forbid")
    role: MessageRole
    content: str
    tool_calls: list[dict[str, Any]] | None = None
    tool_result: dict[str, Any] | None = None


class ProjectTurnCreateSchema(BaseModel):
    """Validate asynchronous Turn submission without exposing its execution snapshot."""

    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1, max_length=100_000)
    node_id: str | None = Field(default=None, min_length=1)
    idempotency_key: str = Field(min_length=1, max_length=500)


class ProjectTurnReadSchema(BaseModel):
    """Serialize durable Turn state while keeping immutable execution input private."""

    turn_id: str
    session_id: str
    project_id: str
    user_message_id: str
    status: TurnStatus
    attempt: int
    version: int
    snapshot_hash: str
    context_version: int
    context_message_id: str
    context_created_at: datetime
    role: SessionRole
    node_id: str | None = None
    candidate_id: str | None = None
    map_revision: str | None = None
    provider_request_state: str
    result_message_id: str | None = None
    error_code: str | None = None
    error_summary: str | None = None
    retryable: bool
    cancel_requested_at: datetime | None = None
    queued_at: datetime
    started_at: datetime | None = None
    provider_started_at: datetime | None = None
    waiting_child_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ProjectMessageReadSchema(BaseModel):
    """Serialize one persisted message; ORM input exits as ordered conversation data."""

    id: str
    session_id: str
    role: MessageRole
    content: str
    tool_calls: list[dict[str, Any]] | None = None
    tool_result: dict[str, Any] | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
