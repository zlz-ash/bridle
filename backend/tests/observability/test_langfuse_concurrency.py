"""Concurrent trace parent chains remain isolated in the durable database."""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from bridle.observability.facade import ObservabilityFacade
from bridle.observability.schema import ObservabilityContext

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


def test_concurrent_threads_keep_events_on_their_trace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("bridle.observability.langfuse_adapter.Langfuse", FakeLangfuse)
    facade = ObservabilityFacade(_config(tmp_path))
    results: dict[str, tuple[str, str]] = {}
    lock = threading.Lock()

    def _worker(run_id: str) -> None:
        with facade.bind_context(ObservabilityContext(run_id=run_id)):
            trace = facade.start_trace("turn.run")
            observation_id = facade.record_event("runtime.child", metadata={"run_id": run_id})
            trace.end(status="completed")
            with lock:
                results[run_id] = (trace.trace_id, str(observation_id))

    threads = [threading.Thread(target=_worker, args=(run_id,)) for run_id in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    for run_id, (trace_id, observation_id) in results.items():
        observation = facade.adapter.outbox.get_observation(observation_id)  # type: ignore[union-attr]
        assert observation.trace_id == trace_id
        assert observation.metadata["run_id"] == run_id
    assert results["a"][0] != results["b"][0]


@pytest.mark.asyncio
async def test_concurrent_async_tasks_keep_events_on_their_trace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("bridle.observability.langfuse_adapter.Langfuse", FakeLangfuse)
    facade = ObservabilityFacade(_config(tmp_path))
    results: dict[str, tuple[str, str]] = {}

    async def _worker(run_id: str) -> None:
        with facade.bind_context(ObservabilityContext(run_id=run_id)):
            trace = facade.start_trace("turn.run")
            await asyncio.sleep(0)
            observation_id = facade.record_event("runtime.child", metadata={"run_id": run_id})
            trace.end(status="completed")
            results[run_id] = (trace.trace_id, str(observation_id))

    await asyncio.gather(_worker("a"), _worker("b"))

    for run_id, (trace_id, observation_id) in results.items():
        observation = facade.adapter.outbox.get_observation(observation_id)  # type: ignore[union-attr]
        assert observation.trace_id == trace_id
        assert observation.metadata["run_id"] == run_id
    assert results["a"][0] != results["b"][0]
