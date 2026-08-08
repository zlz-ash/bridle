"""Project registry request/response schemas."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ProjectOpenSchema(BaseModel):
    """Validate project selection; path input exits as a normalized open request."""

    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=2000)


class ProjectDirectoryPickSchema(BaseModel):
    """Serialize a native directory preview without registering a project."""

    status: Literal["picked", "cancelled"]
    name: str | None = None
    path: str | None = None


class ProjectReadSchema(BaseModel):
    """Serialize one registered project; ORM/store input exits as frontend-safe state."""

    id: str
    path: str
    name: str
    available: bool
    scan_status: str
    can_chat: bool = False
    can_edit_plan: bool = False
    readiness_reason: str | None = None
    last_opened_at: datetime


class ProjectListSchema(BaseModel):
    """Serialize project history; project list input exits under a stable envelope."""

    projects: list[ProjectReadSchema]


class MapScanJobSchema(BaseModel):
    """Expose one durable project-map scan job without internal ownership data."""

    job_id: str
    project_id: str
    status: Literal[
        "queued",
        "running",
        "cancelling",
        "completed",
        "failed",
        "cancelled",
        "interrupted",
    ]
    phase: str
    attempt: int = Field(ge=1)
    retry_of_job_id: str | None = None
    cancel_requested_at: datetime | None = None
    progress: dict[str, Any]
    scan_status: str
    entity_count: int = Field(ge=0)
    error_code: str | None = None
    recovery_reason: str | None = None
    retryable: bool
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime
