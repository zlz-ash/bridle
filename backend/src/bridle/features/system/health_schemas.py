"""Health check response schema."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class ObservabilityHealthSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    mode: str
    status: str
    pending_count: int
    last_error_code: str | None


class HealthResponseSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    version: str
    workspace: str
    db: str
    uptime_seconds: int
    events_subscribers: int
    observability: ObservabilityHealthSchema
