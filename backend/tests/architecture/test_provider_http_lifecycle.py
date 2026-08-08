"""Red contracts for the application-owned provider HTTP client."""
from __future__ import annotations

from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

import bridle.app as app_module
from bridle.agent.runtime.project_map_agent import ProjectRuntimeShutdownError
from bridle.agent.runtime.project_registry import ProjectRuntimeStopAllResult
from bridle.agent.runtime.schemas import AgentContext
from tests.helpers.app_factory import configure_test_app_environment, create_test_app


class _HttpClientSpy:
    def __init__(self, events: list[str], **configuration: Any) -> None:
        self.events = events
        self.configuration = configuration
        self.aclose_count = 0
        self.is_closed = False
        self.close_error: Exception | None = None

    async def aclose(self) -> None:
        self.events.append("http_client.aclose")
        self.aclose_count += 1
        self.is_closed = True
        if self.close_error is not None:
            raise self.close_error


class _HttpClientFactory:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.instances: list[_HttpClientSpy] = []

    def __call__(self, **configuration: Any) -> _HttpClientSpy:
        client = _HttpClientSpy(self.events, **configuration)
        self.instances.append(client)
        return client


class _OrderedGateway:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.shutdown_count = 0

    async def recover_turns(self, _sessions: Any) -> int:
        return 0

    async def shutdown(self) -> ProjectRuntimeStopAllResult:
        self.events.append("gateway.shutdown")
        self.shutdown_count += 1
        return ProjectRuntimeStopAllResult()


class _OrderedEngine:
    def __init__(self, engine: Any, events: list[str]) -> None:
        self._engine = engine
        self.events = events
        self.disposed = False

    def begin(self):
        return self._engine.begin()

    async def dispose(self) -> None:
        self.events.append("db.dispose")
        self.disposed = True
        await self._engine.dispose()


class _FailingStartupLifecycle:
    async def recover_before_requests(self) -> None:
        raise RuntimeError("startup_failure_sentinel")


def _install_http_client_factory(
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
) -> _HttpClientFactory:
    factory = _HttpClientFactory(events)
    monkeypatch.setattr(httpx, "AsyncClient", factory)
    if hasattr(app_module, "AsyncClient"):
        monkeypatch.setattr(app_module, "AsyncClient", factory)
    return factory


def _borrowed_http_client(provider: Any) -> Any:
    return provider._client._http_client


@pytest.mark.asyncio
async def test_one_app_reuses_one_http_client_for_proposal_and_memory_optimizer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    events: list[str] = []
    client_factory = _install_http_client_factory(monkeypatch, events)
    workspace = tmp_path / "one-app"
    workspace.mkdir()
    configure_test_app_environment(monkeypatch, workspace)
    app = app_module.create_app()

    try:
        assert len(client_factory.instances) == 1
        shared_client = client_factory.instances[0]
        assert app.state.provider_http_client is shared_client

        context = AgentContext(
            role="planning",
            instruction="prove shared ownership",
            node={},
        )
        proposal_provider = app.state.agent_provider_factory.create(
            context,
            tool_registry=object(),
        )
        memory_optimizer = app.state.agent_provider_factory.create_memory_optimizer()

        assert _borrowed_http_client(proposal_provider) is shared_client
        assert _borrowed_http_client(memory_optimizer.__self__) is shared_client
    finally:
        client = getattr(app.state, "provider_http_client", None)
        if client is not None and not client.is_closed:
            await client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_normal_shutdown_closes_http_client_once_between_gateway_and_database(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    events: list[str] = []
    client_factory = _install_http_client_factory(monkeypatch, events)
    app = await create_test_app(
        monkeypatch,
        tmp_path / "normal-shutdown",
        initialize_database=True,
    )
    gateway = _OrderedGateway(events)
    engine = _OrderedEngine(app.state.db_engine, events)
    app.state.agent_gateway = gateway
    app.state.db_engine = engine

    async with app.router.lifespan_context(app):
        pass

    assert len(client_factory.instances) == 1
    provider_http_client = client_factory.instances[0]
    assert events == ["gateway.shutdown", "http_client.aclose", "db.dispose"]
    assert gateway.shutdown_count == 1
    assert provider_http_client.aclose_count == 1
    assert engine.disposed is True


@pytest.mark.asyncio
async def test_startup_failure_still_closes_http_client_once_and_preserves_primary_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    events: list[str] = []
    client_factory = _install_http_client_factory(monkeypatch, events)
    app = await create_test_app(
        monkeypatch,
        tmp_path / "startup-failure",
        runtime_lifecycle=cast(Any, _FailingStartupLifecycle()),
        initialize_database=True,
    )
    gateway = _OrderedGateway(events)
    engine = _OrderedEngine(app.state.db_engine, events)
    app.state.agent_gateway = gateway
    app.state.db_engine = engine

    with pytest.raises(RuntimeError, match="startup_failure_sentinel"):
        async with app.router.lifespan_context(app):
            pass

    assert len(client_factory.instances) == 1
    provider_http_client = client_factory.instances[0]
    assert events == ["gateway.shutdown", "http_client.aclose", "db.dispose"]
    assert gateway.shutdown_count == 1
    assert provider_http_client.aclose_count == 1
    assert engine.disposed is True


@pytest.mark.asyncio
async def test_http_client_close_failure_is_structured_and_database_cleanup_continues(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    events: list[str] = []
    client_factory = _install_http_client_factory(monkeypatch, events)
    app = await create_test_app(
        monkeypatch,
        tmp_path / "client-close-failure",
        initialize_database=True,
    )
    provider_http_client = client_factory.instances[0]
    provider_http_client.close_error = RuntimeError("client_close_failure_sentinel")
    gateway = _OrderedGateway(events)
    engine = _OrderedEngine(app.state.db_engine, events)
    app.state.agent_gateway = gateway
    app.state.db_engine = engine

    with pytest.raises(ProjectRuntimeShutdownError) as captured:
        async with app.router.lifespan_context(app):
            pass

    assert events == ["gateway.shutdown", "http_client.aclose", "db.dispose"]
    assert provider_http_client.aclose_count == 1
    assert engine.disposed is True
    assert any(
        failure.error_code == "provider_http_client_close_failed"
        and failure.error_type == "RuntimeError"
        for failure in captured.value.failures
    )


@pytest.mark.asyncio
async def test_two_apps_own_distinct_http_clients_and_close_independently(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    events: list[str] = []
    client_factory = _install_http_client_factory(monkeypatch, events)
    first = await create_test_app(
        monkeypatch,
        tmp_path / "first-app",
        initialize_database=True,
    )
    second = await create_test_app(
        monkeypatch,
        tmp_path / "second-app",
        initialize_database=True,
    )
    assert len(client_factory.instances) == 2
    first_client, second_client = client_factory.instances
    assert first.state.provider_http_client is first_client
    assert second.state.provider_http_client is second_client
    assert first_client is not second_client

    first_stack = AsyncExitStack()
    second_stack = AsyncExitStack()
    try:
        await first_stack.enter_async_context(first.router.lifespan_context(first))
        await second_stack.enter_async_context(second.router.lifespan_context(second))

        await first_stack.aclose()

        assert first_client.aclose_count == 1
        assert first_client.is_closed is True
        assert second_client.aclose_count == 0
        assert second_client.is_closed is False
    finally:
        await first_stack.aclose()
        await second_stack.aclose()

    assert second_client.aclose_count == 1
    assert second_client.is_closed is True
