"""Production degradation and fail-closed facade contracts."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from bridle.observability.config import ObservabilityConfig
from bridle.observability.facade import (
    ObservabilityFacade,
    _build_adapter,
    reset_observability,
)
from bridle.observability.langfuse_adapter import LangfuseObservabilityAdapter
from bridle.observability.noop_adapter import NoopObservabilityAdapter
from bridle.observability.schema import ObservabilityContext, ObservabilityDeliveryError

from .fake_langfuse import FakeLangfuse


@pytest.fixture(autouse=True)
def _reset_obs() -> None:
    reset_observability()
    yield
    reset_observability()


def _config(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        mode="local_langfuse",
        enabled=True,
        provider="langfuse",
        langfuse_public_key="pk-local",
        langfuse_secret_key="sk-local",
        langfuse_host="http://localhost:3000",
        outbox_path=(
            tmp_path
            / ".ai-dev-runtime"
            / "observability"
            / "trace-outbox.sqlite3"
        ),
    )


def test_off_mode_is_noop_and_reports_off(tmp_path: Path) -> None:
    facade = ObservabilityFacade(ObservabilityConfig.disabled())

    trace = facade.start_trace("turn.run")
    facade.record_event("runtime.event")
    result = facade.flush()

    assert isinstance(facade.adapter, NoopObservabilityAdapter)
    assert trace.trace_id == "noop"
    assert facade.status().mode == "off"
    assert facade.status().status == "off"
    assert facade.status().pending_count == 0
    assert result.status == "off"
    assert not (tmp_path / ".ai-dev-runtime" / "observability").exists()


def test_enabled_init_failure_never_falls_back_to_noop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _broken(**_kwargs: object) -> FakeLangfuse:
        raise RuntimeError("SDK init failed")

    monkeypatch.setattr("bridle.observability.langfuse_adapter.Langfuse", _broken)

    adapter = _build_adapter(_config(tmp_path))

    assert isinstance(adapter, LangfuseObservabilityAdapter)
    assert adapter.status().status == "degraded"
    assert adapter.status().last_error_code == "observability_sdk_init_failed"
    trace = adapter.start_trace("turn.run", trace_id="trace-a")
    trace.end(status="failed", error_code="turn_failed")
    assert adapter.status().pending_count == 3


def test_production_export_failure_degrades_but_business_calls_return(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = FakeLangfuse(fail_batch=True)
    monkeypatch.setattr(
        "bridle.observability.langfuse_adapter.Langfuse",
        lambda **_kwargs: client,
    )
    facade = ObservabilityFacade(_config(tmp_path))
    with facade.bind_context(
        ObservabilityContext(trace_id="trace-b", run_mode="production")
    ):
        trace = facade.start_trace("turn.run")
        facade.record_event("runtime.child.completed", metadata={"attempt": 1})
        trace.end(status="completed")
        result = facade.flush()

    assert result.status == "degraded"
    assert result.pending_count == 5
    assert facade.status().last_error_code == "observability_ingestion_batch_failed"


def test_live_test_export_failure_raises_stable_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        "bridle.observability.langfuse_adapter.Langfuse",
        lambda **_kwargs: FakeLangfuse(fail_batch=True),
    )
    facade = ObservabilityFacade(_config(tmp_path))
    with facade.bind_context(ObservabilityContext(run_mode="live_test")):
        facade.start_trace("turn.run", trace_id="trace-c")
        with pytest.raises(ObservabilityDeliveryError) as caught:
            facade.replay_pending()
    assert caught.value.code == "observability_ingestion_batch_failed"


def test_record_event_persists_completed_child_under_active_trace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("bridle.observability.langfuse_adapter.Langfuse", FakeLangfuse)
    facade = ObservabilityFacade(_config(tmp_path))
    trace = facade.start_trace("turn.run", trace_id="trace-d")

    observation_id = facade.record_event(
        "runtime.mail.acknowledged",
        metadata={"message_id": "m1"},
        status="completed",
    )

    assert observation_id not in (None, "noop")
    assert facade.local_observation_count(trace.trace_id) == 2


def test_record_log_event_without_trace_does_not_create_orphan_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("bridle.observability.langfuse_adapter.Langfuse", FakeLangfuse)
    facade = ObservabilityFacade(_config(tmp_path))

    observation_id = facade.record_log_event(
        "runtime.detached",
        trace_id=None,
        metadata={"project_id": "p1"},
    )

    assert observation_id is None
    assert facade.status().pending_count == 0


def test_record_log_event_with_different_active_trace_does_not_cross_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("bridle.observability.langfuse_adapter.Langfuse", FakeLangfuse)
    facade = ObservabilityFacade(_config(tmp_path))
    active = facade.start_trace("http.request", trace_id="trace-http")

    observation_id = facade.record_log_event(
        "turn.submitted",
        trace_id="trace-turn",
        metadata={"project_id": "p1"},
    )

    assert observation_id is None
    assert facade.local_observation_count(active.trace_id) == 1
