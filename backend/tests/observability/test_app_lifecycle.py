from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import bridle.app as app_module
import bridle.observability.langfuse_adapter as langfuse_adapter_module
from bridle.agent.runtime.project_registry import ProjectRuntimeStopAllResult
from tests.helpers.app_factory import create_test_app
from tests.observability.fake_langfuse import FakeLangfuse


@dataclass(frozen=True)
class _Delivery:
    status: str
    pending_count: int
    exported_count: int
    last_error_code: str | None = None


class _ObservabilityLifecycleSpy:
    def __init__(
        self,
        events: list[str],
        *,
        degraded: bool = False,
        mode: str = "local_langfuse",
    ) -> None:
        self._events = events
        self._degraded = degraded
        self._mode = mode

    def status(self) -> SimpleNamespace:
        return SimpleNamespace(mode=self._mode)

    def replay_pending(self, *, fail_closed: bool = False) -> _Delivery:
        assert fail_closed is False
        self._events.append("observability.replay")
        return _Delivery(
            status="degraded" if self._degraded else "ready",
            pending_count=2 if self._degraded else 0,
            exported_count=0 if self._degraded else 2,
            last_error_code="observability_local_unavailable" if self._degraded else None,
        )

    def flush(self, *, fail_closed: bool = False) -> _Delivery:
        assert fail_closed is False
        self._events.append("observability.flush")
        return _Delivery(
            status="degraded" if self._degraded else "ready",
            pending_count=2 if self._degraded else 0,
            exported_count=0,
            last_error_code="observability_local_unavailable" if self._degraded else None,
        )

    def record_log_event(self, _event: object) -> None:
        return


class _FailingObservabilityLifecycleSpy(_ObservabilityLifecycleSpy):
    def replay_pending(self, *, fail_closed: bool = False) -> _Delivery:
        assert fail_closed is False
        self._events.append("observability.replay")
        raise RuntimeError("observability_replay_failure_sentinel")

    def flush(self, *, fail_closed: bool = False) -> _Delivery:
        assert fail_closed is False
        self._events.append("observability.flush")
        raise RuntimeError("observability_flush_failure_sentinel")


class _OrderedGateway:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def recover_turns(self, _sessions: Any) -> int:
        return 0

    async def shutdown(self) -> ProjectRuntimeStopAllResult:
        self._events.append("gateway.shutdown")
        return ProjectRuntimeStopAllResult()


class _OrderedHttpClient:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def aclose(self) -> None:
        self._events.append("http_client.aclose")


class _OrderedEngine:
    def __init__(self, engine: Any, events: list[str]) -> None:
        self._engine = engine
        self._events = events

    def begin(self):
        return self._engine.begin()

    async def dispose(self) -> None:
        self._events.append("db.dispose")
        await self._engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("degraded", [False, True])
async def test_lifespan_replays_before_requests_and_flushes_before_database_dispose(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    degraded: bool,
) -> None:
    events: list[str] = []
    observability = _ObservabilityLifecycleSpy(events, degraded=degraded)
    app = await create_test_app(
        monkeypatch,
        tmp_path / ("observability-degraded" if degraded else "observability-ready"),
        initialize_database=True,
    )
    app.state.observability = observability
    original_engine = app.state.db_engine
    app.state.agent_gateway = _OrderedGateway(events)
    app.state.provider_http_client = _OrderedHttpClient(events)
    app.state.db_engine = _OrderedEngine(original_engine, events)

    async with app.router.lifespan_context(app):
        assert events == ["observability.replay"]

    assert events == [
        "observability.replay",
        "gateway.shutdown",
        "http_client.aclose",
        "observability.flush",
        "db.dispose",
    ]


@pytest.mark.asyncio
async def test_lifespan_isolates_unexpected_observability_delivery_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    events: list[str] = []
    observability = _FailingObservabilityLifecycleSpy(events)
    app = await create_test_app(
        monkeypatch,
        tmp_path / "observability-failure-isolated",
        initialize_database=True,
    )
    app.state.observability = observability
    original_engine = app.state.db_engine
    app.state.agent_gateway = _OrderedGateway(events)
    app.state.provider_http_client = _OrderedHttpClient(events)
    app.state.db_engine = _OrderedEngine(original_engine, events)

    async with app.router.lifespan_context(app):
        assert events == ["observability.replay"]

    assert events == [
        "observability.replay",
        "gateway.shutdown",
        "http_client.aclose",
        "observability.flush",
        "db.dispose",
    ]


@pytest.mark.asyncio
async def test_lifespan_offloads_replay_and_flush_from_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    events: list[str] = []
    observability = _ObservabilityLifecycleSpy(events)
    app = await create_test_app(
        monkeypatch,
        tmp_path / "observability-thread-offload",
        initialize_database=True,
    )
    app.state.observability = observability
    app.state.agent_gateway = _OrderedGateway(events)
    app.state.provider_http_client = _OrderedHttpClient(events)
    original_engine = app.state.db_engine
    app.state.db_engine = _OrderedEngine(original_engine, events)

    calls: list[str] = []
    real_to_thread = app_module.asyncio.to_thread

    async def recording_to_thread(function, /, *args, **kwargs):
        calls.append(function.__name__)
        return await real_to_thread(function, *args, **kwargs)

    monkeypatch.setattr(app_module.asyncio, "to_thread", recording_to_thread)

    async with app.router.lifespan_context(app):
        assert calls == ["replay_pending"]

    assert calls == ["replay_pending", "flush"]


@pytest.mark.asyncio
async def test_create_app_owns_an_independent_observability_facade(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first = await create_test_app(
        monkeypatch,
        tmp_path / "observability-app-one",
        initialize_database=True,
    )
    first_observability = first.state.observability
    second = await create_test_app(
        monkeypatch,
        tmp_path / "observability-app-two",
        initialize_database=True,
    )
    second_observability = second.state.observability

    assert first_observability is not second_observability
    assert first.state.agent_gateway._observability is first_observability
    assert second.state.agent_gateway._observability is second_observability

    first_events: list[str] = []
    second_events: list[str] = []
    first.state.observability = _ObservabilityLifecycleSpy(first_events)
    second.state.observability = _ObservabilityLifecycleSpy(second_events)
    for app, events in ((first, first_events), (second, second_events)):
        app.state.agent_gateway = _OrderedGateway(events)
        app.state.provider_http_client = _OrderedHttpClient(events)
        app.state.db_engine = _OrderedEngine(app.state.db_engine, events)

    async with first.router.lifespan_context(first):
        assert first_events == ["observability.replay"]
        assert second_events == []
    async with second.router.lifespan_context(second):
        assert second_events == ["observability.replay"]

    assert first_events.count("observability.flush") == 1
    assert second_events.count("observability.flush") == 1


@pytest.mark.asyncio
async def test_lifespan_exports_pending_observations_while_the_app_is_running(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    events: list[str] = []
    app = await create_test_app(
        monkeypatch,
        tmp_path / "observability-background-export",
        initialize_database=True,
    )
    app.state.observability = _ObservabilityLifecycleSpy(events)
    app.state.observability_export_interval = 0.01

    async with app.router.lifespan_context(app):
        for _ in range(100):
            if events.count("observability.replay") >= 2:
                break
            await asyncio.sleep(0.005)
        assert events.count("observability.replay") >= 2

    replay_count_after_shutdown = events.count("observability.replay")
    await asyncio.sleep(0.03)
    assert events.count("observability.replay") == replay_count_after_shutdown


@pytest.mark.asyncio
async def test_local_observability_outbox_is_isolated_per_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("BRIDLE_OBSERVABILITY_MODE", "local_langfuse")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "local-public")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "local-secret")
    monkeypatch.setenv("LANGFUSE_HOST", "http://127.0.0.1:3000")
    monkeypatch.delenv("BRIDLE_OBSERVABILITY_OUTBOX_PATH", raising=False)
    monkeypatch.setattr(langfuse_adapter_module, "Langfuse", FakeLangfuse)

    first_workspace = tmp_path / "local-observability-one"
    second_workspace = tmp_path / "local-observability-two"
    apps = []
    try:
        first = await create_test_app(monkeypatch, first_workspace)
        apps.append(first)
        second = await create_test_app(monkeypatch, second_workspace)
        apps.append(second)

        first_outbox = first.state.observability.adapter.outbox.path
        second_outbox = second.state.observability.adapter.outbox.path
        assert first_outbox == (
            first_workspace
            / ".ai-dev-runtime"
            / "observability"
            / "trace-outbox.sqlite3"
        ).resolve()
        assert second_outbox == (
            second_workspace
            / ".ai-dev-runtime"
            / "observability"
            / "trace-outbox.sqlite3"
        ).resolve()
        assert first_outbox != second_outbox

        trace = first.state.observability.start_trace(
            "workspace.one",
            trace_id="workspace-one-trace",
        )
        trace.end(status="completed")
        assert first.state.observability.status().pending_count > 0
        assert second.state.observability.status().pending_count == 0
    finally:
        for app in apps:
            await app.state.provider_http_client.aclose()
            await app.state.db_engine.dispose()
