"""Health check API."""
from __future__ import annotations

import time
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from bridle.api.deps import get_db, get_event_bus, get_workspace_config
from bridle.config import WorkspaceConfig
from bridle.events.bus import EventBus
from bridle.features.system.health_service import HealthService

router = APIRouter(tags=["health"])


@router.get("/health")
async def health_check(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    workspace_config: Annotated[WorkspaceConfig, Depends(get_workspace_config)],
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
) -> dict:
    started_at = getattr(request.app.state, "started_at", time.time())
    result = await HealthService.check(
        db,
        started_at=started_at,
        workspace_config=workspace_config,
        event_bus=event_bus,
        observability_status=request.app.state.observability.status(),
    )
    return result.model_dump()

