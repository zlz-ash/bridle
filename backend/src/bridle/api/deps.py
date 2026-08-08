"""API dependency injection."""
from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from bridle.config import WorkspaceConfig

if TYPE_CHECKING:
    from bridle.agent.runtime.gateway import AgentGateway
    from bridle.events.bus import EventBus
    from bridle.features.projects.scan_jobs import MapScanJobCoordinator


async def get_db(request: Request) -> AsyncGenerator[AsyncSession, None]:
    """Yield a session from the current application's session factory."""
    async with request.app.state.session_factory() as session:
        yield session


def get_workspace_config(request: Request) -> WorkspaceConfig:
    """Return the workspace configuration owned by the current application."""
    return request.app.state.workspace_config


def get_event_bus(request: Request) -> EventBus:
    """Return the event bus owned by the current application."""
    return request.app.state.event_bus


def get_agent_gateway(request: Request) -> AgentGateway:
    """Return the agent gateway implementation owned by the current application."""
    return request.app.state.agent_gateway


def get_map_scan_job_coordinator(request: Request) -> MapScanJobCoordinator:
    """Return the map-scan coordinator owned by the current application."""
    return request.app.state.map_scan_job_coordinator
