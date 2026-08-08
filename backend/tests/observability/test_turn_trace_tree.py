from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bridle.agent.runtime.gateway as gateway_module
import bridle.observability.facade as observability_facade_module
from bridle.agent.runtime.gateway import AgentGateway
from bridle.logging.facade import LoggingFacade
from bridle.logging.schema import LogEvent


class _EventSink:
    def __init__(self) -> None:
        self.events: list[LogEvent] = []

    def emit(self, event: LogEvent) -> None:
        self.events.append(event)


class _ObservationSink:
    def __init__(self, *, fail: bool = False) -> None:
        self.events: list[LogEvent] = []
        self.fail = fail

    def record_log_event(self, event: LogEvent) -> None:
        if self.fail:
            raise RuntimeError("observation_sink_failure_sentinel")
        self.events.append(event)


class _SessionContext:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, *_args: object) -> None:
        return None


def _sessions() -> _SessionContext:
    return _SessionContext()


class _TraceSpy:
    def __init__(self, *, fail_end: bool = False) -> None:
        self.fail_end = fail_end
        self.ends: list[dict[str, object]] = []

    def end(self, **metadata: object) -> None:
        self.ends.append(metadata)
        if self.fail_end:
            raise RuntimeError("trace_end_failure_sentinel")


class _TurnObservabilitySpy:
    def __init__(
        self,
        trace: _TraceSpy,
        *,
        fail_start: bool = False,
    ) -> None:
        self.trace = trace
        self.fail_start = fail_start
        self.contexts: list[object] = []

    @contextmanager
    def bind_context(self, context: object):
        self.contexts.append(context)
        yield

    def start_trace(self, _name: str, **_metadata: object) -> _TraceSpy:
        if self.fail_start:
            raise RuntimeError("trace_start_failure_sentinel")
        return self.trace


def _delivery() -> SimpleNamespace:
    return SimpleNamespace(
        turn_status="queued",
        trace_id="turn-trace-3",
        attempt=0,
        project_id="project-1",
        target_agent_id="session-agent-1",
        target_generation=1,
        session_id="session-1",
        node_id="node-1",
        execution_snapshot_json={"role": "executing"},
    )


class _BusinessFailure(RuntimeError):
    pass


class _ObservedGatewayStub:
    def __init__(self, observability: _TurnObservabilitySpy, error: BaseException | None) -> None:
        self._observability = observability
        self._error = error

    async def _run_turn(self, _sessions: object, _turn_id: str) -> None:
        if self._error is not None:
            raise self._error


def test_logging_facade_mirrors_only_trace_bound_runtime_events(monkeypatch) -> None:
    log_sink = _EventSink()
    observation_sink = _ObservationSink()
    monkeypatch.setattr(
        observability_facade_module,
        "_global_facade",
        observation_sink,
    )
    facade = LoggingFacade(sinks=[log_sink])

    facade.info_event(
        "runtime_child.provider_generation",
        "completed",
        trace_id="turn-trace-1",
        message_id="turn-1",
        project_id="project-1",
        agent_id="child-1",
        generation=2,
        detail={"attempt_id": "attempt-1"},
    )
    facade.info_event("app.runtime_startup", "completed")

    assert [event.action for event in log_sink.events] == [
        "runtime_child.provider_generation",
        "app.runtime_startup",
    ]
    assert [event.action for event in observation_sink.events] == [
        "runtime_child.provider_generation",
    ]
    mirrored = observation_sink.events[0]
    assert mirrored.trace_id == "turn-trace-1"
    assert mirrored.message_id == "turn-1"
    assert mirrored.agent_id == "child-1"
    assert mirrored.generation == 2


def test_observation_mirror_failure_does_not_block_structured_log_sink(
    monkeypatch,
) -> None:
    log_sink = _EventSink()
    observation_sink = _ObservationSink(fail=True)
    monkeypatch.setattr(
        observability_facade_module,
        "_global_facade",
        observation_sink,
    )
    facade = LoggingFacade(sinks=[log_sink])

    facade.error_event(
        "runtime_child.result_delivered",
        "failed",
        trace_id="turn-trace-2",
        error_code="child_failed",
    )

    assert len(log_sink.events) == 1
    assert log_sink.events[0].action == "runtime_child.result_delivered"
    assert log_sink.events[0].error_code == "child_failed"


@pytest.mark.asyncio
async def test_turn_trace_end_failure_does_not_replace_business_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace = _TraceSpy(fail_end=True)
    gateway = _ObservedGatewayStub(
        _TurnObservabilitySpy(trace),
        _BusinessFailure("business_failure_sentinel"),
    )
    monkeypatch.setattr(
        gateway_module.ProjectTurnService,
        "get_record",
        AsyncMock(return_value=_delivery()),
    )

    with pytest.raises(_BusinessFailure, match="business_failure_sentinel"):
        await AgentGateway._run_turn_observed(gateway, _sessions, "turn-1")

    assert trace.ends == [
        {"status": "failed", "error_code": "_BusinessFailure"},
    ]


@pytest.mark.asyncio
async def test_turn_trace_end_failure_does_not_replace_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace = _TraceSpy(fail_end=True)
    gateway = _ObservedGatewayStub(
        _TurnObservabilitySpy(trace),
        asyncio.CancelledError(),
    )
    monkeypatch.setattr(
        gateway_module.ProjectTurnService,
        "get_record",
        AsyncMock(return_value=_delivery()),
    )

    with pytest.raises(asyncio.CancelledError):
        await AgentGateway._run_turn_observed(gateway, _sessions, "turn-1")

    assert trace.ends == [
        {"status": "cancelled", "error_code": "turn_cancelled"},
    ]


@pytest.mark.asyncio
async def test_terminal_read_failure_still_ends_turn_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace = _TraceSpy()
    gateway = _ObservedGatewayStub(_TurnObservabilitySpy(trace), None)
    monkeypatch.setattr(
        gateway_module.ProjectTurnService,
        "get_record",
        AsyncMock(
            side_effect=[
                _delivery(),
                LookupError("terminal_read_failure_sentinel"),
            ]
        ),
    )

    with pytest.raises(LookupError, match="terminal_read_failure_sentinel"):
        await AgentGateway._run_turn_observed(gateway, _sessions, "turn-1")

    assert trace.ends == [
        {"status": "failed", "error_code": "LookupError"},
    ]


@pytest.mark.asyncio
async def test_turn_execution_survives_trace_start_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trace = _TraceSpy()
    gateway = _ObservedGatewayStub(
        _TurnObservabilitySpy(trace, fail_start=True),
        _BusinessFailure("business_after_trace_start_failure"),
    )
    monkeypatch.setattr(
        gateway_module.ProjectTurnService,
        "get_record",
        AsyncMock(return_value=_delivery()),
    )

    with pytest.raises(_BusinessFailure, match="business_after_trace_start_failure"):
        await AgentGateway._run_turn_observed(gateway, _sessions, "turn-1")

    assert trace.ends == []
