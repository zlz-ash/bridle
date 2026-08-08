"""Business-path isolation, lock bounds, and multi-app facade routing."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from bridle.observability.context import current_active_observability_facade
from bridle.observability.facade import ObservabilityFacade, get_observability
from bridle.observability.outbox import SQLITE_BUSY_TIMEOUT_MS

from .fake_langfuse import FakeLangfuse


def _config(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        mode="local_langfuse",
        enabled=True,
        provider="langfuse",
        langfuse_public_key="pk",
        langfuse_secret_key="sk",
        langfuse_host="http://127.0.0.1:3000",
        outbox_path=(
            tmp_path
            / ".ai-dev-runtime"
            / "observability"
            / "trace-outbox.sqlite3"
        ),
    )


def test_business_recording_never_calls_remote_api(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = FakeLangfuse()
    monkeypatch.setattr(
        "bridle.observability.langfuse_adapter.Langfuse",
        lambda **_kwargs: client,
    )
    facade = ObservabilityFacade(_config(tmp_path))

    trace = facade.start_trace("turn.run", trace_id="trace-business")
    span = facade.start_span("provider.attempt")
    facade.record_generation(
        model="scripted-local",
        input_summary={"messages_count": 1},
        output_summary={"finish_reason": "stop"},
    )
    facade.record_tool_call(
        tool_name="read",
        input_summary={"path": "a.py"},
        output_summary={"status": "completed"},
    )
    facade.record_log_event(
        "runtime.child.completed",
        trace_id=trace.trace_id,
    )
    span.end(status="completed")
    trace.end(status="completed")

    assert client.batch_calls == 0
    assert client.flush_calls == 0
    assert client.health_calls == 0
    assert facade.status().pending_count > 0


def test_locked_outbox_returns_quickly_and_degrades_production(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert SQLITE_BUSY_TIMEOUT_MS <= 50
    monkeypatch.setattr("bridle.observability.langfuse_adapter.Langfuse", FakeLangfuse)
    facade = ObservabilityFacade(_config(tmp_path))
    trace = facade.start_trace("turn.run", trace_id="trace-locked")
    path = facade.adapter.outbox.path  # type: ignore[union-attr]

    with closing(sqlite3.connect(path, timeout=0.0)) as blocker:
        blocker.execute("PRAGMA busy_timeout = 0")
        blocker.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        observation_id = facade.record_log_event(
            "runtime.locked",
            trace_id=trace.trace_id,
        )
        elapsed = time.monotonic() - started
        blocker.rollback()

    assert observation_id is None
    assert elapsed < 0.25
    assert facade.status().status == "degraded"
    assert facade.status().last_error_code == "observability_outbox_write_failed"


def test_context_bound_facade_routes_multi_app_logging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("bridle.observability.langfuse_adapter.Langfuse", FakeLangfuse)
    first = ObservabilityFacade(_config(tmp_path / "first"))
    second = ObservabilityFacade(_config(tmp_path / "second"))

    assert current_active_observability_facade() is None
    with first.bind_context(first.current_context()):
        assert current_active_observability_facade() is first
        assert get_observability() is first
        with second.bind_context(second.current_context()):
            assert current_active_observability_facade() is second
            assert get_observability() is second
        assert get_observability() is first
    assert current_active_observability_facade() is None


def test_langfuse_client_timeout_is_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, object] = {}

    def _factory(**kwargs: object) -> FakeLangfuse:
        captured.update(kwargs)
        return FakeLangfuse()

    monkeypatch.setattr("bridle.observability.langfuse_adapter.Langfuse", _factory)
    ObservabilityFacade(_config(tmp_path))

    assert 0 < int(captured["timeout"]) <= 5
