"""Test-only composition helpers for application-local dependencies."""
from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from bridle.agent.container.backend import AgentContainerBackend
from bridle.agent.container.container_service import ContainerBackendRegistry
from bridle.agent.providers.agent_provider import AgentProviderBuilder
from bridle.agent.runtime.gateway import AgentGateway
from bridle.agent.runtime.host import AgentRuntimeHost
from bridle.agent.runtime.project_registry import ProjectRuntimeRegistry
from bridle.agent.runtime.session_runtime_lifecycle import RuntimeSessionLifecycle
from bridle.database import DatabaseResources
from bridle.events.bus import EventBus
from bridle.models.schema import ensure_application_schema
from tests.helpers.container_runner import FakeContainerRunner
from tests.helpers.providers import TestAgentProviderFactory

TEST_AGENT_IMAGE_DIGEST = f"sha256:{'a' * 64}"


def create_test_container_backend_registry(
    *,
    owner_namespace: str | None = None,
) -> ContainerBackendRegistry:
    """Build one test-owned backend registry with no production runtime access."""
    owner = owner_namespace or f"test-app-{uuid4().hex}"
    return ContainerBackendRegistry(
        owner_namespace=owner,
        backend_factory=lambda project_root, backend_owner: AgentContainerBackend(
            project_root,
            owner_namespace=backend_owner,
            runner=FakeContainerRunner(workspace_root=project_root),
        )
    )


def configure_test_app_environment(
    monkeypatch: pytest.MonkeyPatch,
    workspace: str | Path,
) -> None:
    """Configure explicit, non-requesting application inputs for one test."""
    monkeypatch.setenv("BRIDLE_WORKSPACE", str(Path(workspace).resolve()))
    monkeypatch.setenv("BRIDLE_AGENT_PROVIDER", "deepseek")
    monkeypatch.setenv("BRIDLE_AGENT_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("BRIDLE_AGENT_API_KEY", "unit-test-key")
    monkeypatch.setenv("BRIDLE_AGENT_BASE_URL", "https://unit.invalid/v1")
    monkeypatch.setenv("BRIDLE_AGENT_IMAGE_DIGEST", TEST_AGENT_IMAGE_DIGEST)
    monkeypatch.setenv("BRIDLE_DEEPSEEK_STRICT_TOOLS", "0")


async def create_test_app(
    monkeypatch: pytest.MonkeyPatch,
    workspace: str | Path,
    *,
    db: AsyncSession | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    project_runtime_registry: ProjectRuntimeRegistry | None = None,
    container_backend_registry: ContainerBackendRegistry | None = None,
    provider_factory: AgentProviderBuilder | None = None,
    agent_gateway: AgentGateway | None = None,
    runtime_lifecycle: RuntimeSessionLifecycle | None = None,
    runtime_shutdown_timeout: float | None = None,
    event_bus: EventBus | None = None,
    initialize_database: bool = False,
) -> FastAPI:
    """Create a zero-argument app, then replace only app-local test dependencies."""
    root = Path(workspace).resolve()
    root.mkdir(parents=True, exist_ok=True)
    configure_test_app_environment(monkeypatch, root)

    if db is not None and session_factory is not None:
        raise ValueError("db_and_session_factory_are_mutually_exclusive")
    if db is not None:
        if db.bind is None:
            raise ValueError("test_database_bind_required")
        session_factory = async_sessionmaker(
            db.bind,
            class_=AsyncSession,
            expire_on_commit=False,
        )
    if session_factory is not None:
        bind = session_factory.kw.get("bind")
        if not isinstance(bind, AsyncEngine):
            raise ValueError("test_async_engine_required")
    if (
        agent_gateway is not None
        and container_backend_registry is not None
        and agent_gateway._container_backend_registry is not container_backend_registry
    ):
        raise ValueError("agent_gateway_container_registry_mismatch")
    if (
        agent_gateway is not None
        and provider_factory is not None
        and agent_gateway._provider_factory is not provider_factory
    ):
        raise ValueError("agent_gateway_provider_factory_mismatch")

    from bridle.app import create_app

    app = create_app()
    if event_bus is not None:
        app.state.event_bus = event_bus
    app.state.agent_provider_factory = (
        provider_factory
        or (
            agent_gateway._provider_factory
            if agent_gateway is not None
            else TestAgentProviderFactory()
        )
    )
    app.state.container_backend_registry = (
        container_backend_registry
        or (
            agent_gateway._container_backend_registry
            if agent_gateway is not None
            else create_test_container_backend_registry(
                owner_namespace=app.state.app_instance_id,
            )
        )
    )

    if session_factory is not None:
        bind = session_factory.kw.get("bind")
        assert isinstance(bind, AsyncEngine)
        original_engine = app.state.db_engine
        app.state.database_resources = DatabaseResources(
            engine=bind,
            session_factory=session_factory,
        )
        app.state.db_engine = bind
        app.state.session_factory = session_factory
        app.state.owns_db_engine = False
        if original_engine is not bind:
            await original_engine.dispose()

        if agent_gateway is not None and project_runtime_registry is None:
            project_runtime_registry = agent_gateway._project_runtime_registry
        runtime_host = (
            project_runtime_registry._runtime_host
            if project_runtime_registry is not None
            else AgentRuntimeHost(session_factory)
        )
        app.state.runtime_host = runtime_host
        project_runtime_registry = (
            project_runtime_registry
            or ProjectRuntimeRegistry(runtime_host=runtime_host)
        )
        app.state.project_runtime_registry = project_runtime_registry
        app.state.agent_gateway = (
            agent_gateway
            or AgentGateway(
                project_runtime_registry,
                container_backend_registry=app.state.container_backend_registry,
                provider_factory=app.state.agent_provider_factory,
                event_bus=app.state.event_bus,
                observability=app.state.observability,
            )
        )
        app.state.runtime_lifecycle = (
            runtime_lifecycle
            or RuntimeSessionLifecycle(session_factory)
        )
    else:
        if agent_gateway is not None and project_runtime_registry is None:
            project_runtime_registry = agent_gateway._project_runtime_registry
        if project_runtime_registry is not None:
            app.state.runtime_host = project_runtime_registry._runtime_host
            app.state.project_runtime_registry = project_runtime_registry
        if agent_gateway is not None:
            app.state.agent_gateway = agent_gateway
        elif project_runtime_registry is not None:
            app.state.agent_gateway = AgentGateway(
                project_runtime_registry,
                container_backend_registry=app.state.container_backend_registry,
                provider_factory=app.state.agent_provider_factory,
                event_bus=app.state.event_bus,
                observability=app.state.observability,
            )
        if runtime_lifecycle is not None:
            app.state.runtime_lifecycle = runtime_lifecycle

    if agent_gateway is None and (
        app.state.agent_gateway._container_backend_registry
        is not app.state.container_backend_registry
        or app.state.agent_gateway._provider_factory
        is not app.state.agent_provider_factory
    ):
        app.state.agent_gateway = AgentGateway(
            app.state.project_runtime_registry,
            container_backend_registry=app.state.container_backend_registry,
            provider_factory=app.state.agent_provider_factory,
            event_bus=app.state.event_bus,
            observability=app.state.observability,
        )

    if runtime_shutdown_timeout is not None:
        app.state.runtime_shutdown_timeout = runtime_shutdown_timeout
    if initialize_database:
        await ensure_application_schema(app.state.db_engine)

    return app
