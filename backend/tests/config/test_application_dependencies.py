"""Contracts for application-local FastAPI dependencies."""
from __future__ import annotations

import pytest
from fastapi import FastAPI, Request
from sqlalchemy.ext.asyncio import AsyncSession

from bridle.agent.runtime.gateway import AgentGateway
from bridle.agent.runtime.host import AgentRuntimeHost
from bridle.agent.runtime.project_registry import ProjectRuntimeRegistry
from bridle.api.deps import (
    get_agent_gateway,
    get_db,
    get_event_bus,
    get_workspace_config,
)
from bridle.config import WorkspaceConfig
from bridle.database import create_database_resources
from bridle.events.bus import EventBus
from tests.helpers.app_factory import create_test_container_backend_registry
from tests.helpers.providers import TestAgentProviderFactory


def _request_for(app: FastAPI) -> Request:
    return Request(
        {
            "type": "http",
            "app": app,
            "method": "GET",
            "path": "/",
            "headers": [],
        }
    )


@pytest.mark.asyncio
async def test_dependencies_resolve_from_the_current_application_state(
    tmp_path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = WorkspaceConfig(workspace)
    resources = create_database_resources(config)
    event_bus = EventBus()
    gateway = AgentGateway(
        ProjectRuntimeRegistry(
            runtime_host=AgentRuntimeHost(resources.session_factory),
        ),
        container_backend_registry=create_test_container_backend_registry(),
        provider_factory=TestAgentProviderFactory(),
    )
    app = FastAPI()
    app.state.workspace_config = config
    app.state.session_factory = resources.session_factory
    app.state.event_bus = event_bus
    app.state.agent_gateway = gateway
    request = _request_for(app)

    try:
        assert get_workspace_config(request) is config
        assert get_event_bus(request) is event_bus
        assert get_agent_gateway(request) is gateway

        dependency = get_db(request)
        session = await anext(dependency)
        assert isinstance(session, AsyncSession)
        assert session.bind is resources.engine
        await dependency.aclose()
    finally:
        await resources.engine.dispose()


@pytest.mark.asyncio
async def test_dependencies_do_not_read_another_application_state(tmp_path) -> None:
    first_workspace = tmp_path / "first"
    second_workspace = tmp_path / "second"
    first_workspace.mkdir()
    second_workspace.mkdir()
    first_app = FastAPI()
    second_app = FastAPI()
    first_config = WorkspaceConfig(first_workspace)
    second_config = WorkspaceConfig(second_workspace)
    first_resources = create_database_resources(first_config)
    second_resources = create_database_resources(second_config)
    first_gateway = AgentGateway(
        ProjectRuntimeRegistry(
            runtime_host=AgentRuntimeHost(first_resources.session_factory),
        ),
        container_backend_registry=create_test_container_backend_registry(),
        provider_factory=TestAgentProviderFactory(),
    )
    second_gateway = AgentGateway(
        ProjectRuntimeRegistry(
            runtime_host=AgentRuntimeHost(second_resources.session_factory),
        ),
        container_backend_registry=create_test_container_backend_registry(),
        provider_factory=TestAgentProviderFactory(),
    )
    first_app.state.workspace_config = first_config
    second_app.state.workspace_config = second_config
    first_app.state.event_bus = EventBus()
    second_app.state.event_bus = EventBus()
    first_app.state.agent_gateway = first_gateway
    second_app.state.agent_gateway = second_gateway

    try:
        first_request = _request_for(first_app)
        second_request = _request_for(second_app)

        assert get_workspace_config(first_request).workspace == first_workspace.resolve()
        assert get_workspace_config(second_request).workspace == second_workspace.resolve()
        assert get_event_bus(first_request) is first_app.state.event_bus
        assert get_event_bus(second_request) is second_app.state.event_bus
        assert get_agent_gateway(first_request) is first_gateway
        assert get_agent_gateway(second_request) is second_gateway
        assert first_gateway is not second_gateway
    finally:
        await first_resources.engine.dispose()
        await second_resources.engine.dispose()
