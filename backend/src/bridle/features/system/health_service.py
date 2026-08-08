"""Health check service."""
from __future__ import annotations

import time

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

import bridle
from bridle.config import WorkspaceConfig
from bridle.events.bus import EventBus
from bridle.features.system.health_schemas import (
    HealthResponseSchema,
    ObservabilityHealthSchema,
)


class HealthService:
    @staticmethod
    async def check(
        db: AsyncSession,
        *,
        started_at: float,
        workspace_config: WorkspaceConfig,
        event_bus: EventBus,
        observability_status: object,
    ) -> HealthResponseSchema:
        db_status = "ok"
        overall = "ok"
        try:
            await db.execute(text("SELECT 1"))
        except Exception as exc:
            db_status = f"error: {type(exc).__name__}"
            overall = "degraded"

        observability = ObservabilityHealthSchema.model_validate(
            observability_status,
            from_attributes=True,
        )
        if (
            observability.mode == "local_langfuse"
            and observability.status == "degraded"
        ):
            overall = "degraded"

        uptime = max(0, int(time.time() - started_at))
        return HealthResponseSchema(
            status=overall,
            version=bridle.__version__,
            workspace=str(workspace_config.workspace.resolve()),
            db=db_status,
            uptime_seconds=uptime,
            events_subscribers=event_bus.subscriber_count(),
            observability=observability,
        )

