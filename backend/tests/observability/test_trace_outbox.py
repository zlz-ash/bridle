"""Durability, atomicity, idempotency, and sanitization contracts."""
from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from bridle.observability.outbox import TraceOutboxStore
from bridle.observability.sanitizer import sanitize_payload


def _path(tmp_path: Path) -> Path:
    return tmp_path / ".ai-dev-runtime" / "observability" / "trace-outbox.sqlite3"


def test_trace_and_root_events_commit_atomically_and_survive_restart(tmp_path: Path) -> None:
    path = _path(tmp_path)
    store = TraceOutboxStore(path)

    trace = store.start_trace(
        "turn.run",
        trace_id="trace-a",
        metadata={"project_id": "project-a"},
    )

    assert trace.trace_id == "trace-a"
    assert trace.root_observation_id
    first = store.pending_events()
    assert [event.event_type for event in first] == [
        "trace-create",
        "observation-create",
    ]
    assert [event.body_id for event in first] == ["trace-a", trace.root_observation_id]
    assert store.observation_count("trace-a") == 1

    reopened = TraceOutboxStore(path)
    second = reopened.pending_events()
    assert [event.event_id for event in second] == [event.event_id for event in first]
    assert [event.body_id for event in second] == [event.body_id for event in first]

    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM traces").fetchone() == (1,)
        assert connection.execute("SELECT COUNT(*) FROM observations").fetchone() == (1,)
        assert connection.execute(
            "SELECT COUNT(*) FROM trace_outbox_events WHERE state = 'pending'"
        ).fetchone() == (2,)


def test_observation_create_update_and_trace_finish_preserve_sequence(tmp_path: Path) -> None:
    store = TraceOutboxStore(_path(tmp_path))
    trace = store.start_trace("turn.run", trace_id="trace-b")
    observation_id = store.start_observation(
        trace_id=trace.trace_id,
        parent_observation_id=trace.root_observation_id,
        observation_type="span",
        name="runtime.child",
        metadata={"attempt": 1},
    )
    store.finish_observation(observation_id, status="completed")
    store.finish_trace(trace.trace_id, status="completed")

    events = store.pending_events()
    assert [event.event_type for event in events] == [
        "trace-create",
        "observation-create",
        "observation-create",
        "observation-update",
        "observation-update",
    ]
    assert store.observation_count(trace.trace_id) == 2
    root = store.get_observation(trace.root_observation_id)
    child = store.get_observation(observation_id)
    assert root.status == "completed"
    assert child.parent_observation_id == trace.root_observation_id
    assert child.status == "completed"


def test_failure_attempts_keep_event_and_body_ids_stable(tmp_path: Path) -> None:
    path = _path(tmp_path)
    store = TraceOutboxStore(path)
    store.start_trace("turn.run", trace_id="trace-c")
    original = store.pending_events()

    store.record_export_failure(
        [event.event_id for event in original],
        error_code="observability_export_failed",
    )

    reopened = TraceOutboxStore(path)
    retried = reopened.pending_events()
    assert [event.event_id for event in retried] == [event.event_id for event in original]
    assert [event.body_id for event in retried] == [event.body_id for event in original]
    assert {event.attempt_count for event in retried} == {1}
    assert {event.last_error_code for event in retried} == {
        "observability_export_failed"
    }


def test_mark_exported_is_idempotent_and_never_deletes_rows(tmp_path: Path) -> None:
    path = _path(tmp_path)
    store = TraceOutboxStore(path)
    store.start_trace("turn.run", trace_id="trace-d")
    ids = [event.event_id for event in store.pending_events()]

    store.mark_exported(ids)
    store.mark_exported(ids)

    assert store.pending_count() == 0
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM trace_outbox_events").fetchone() == (
            len(ids),
        )
        assert connection.execute(
            "SELECT COUNT(*) FROM trace_outbox_events WHERE state = 'exported'"
        ).fetchone() == (len(ids),)


def test_concurrent_completed_observations_are_all_durable(tmp_path: Path) -> None:
    path = _path(tmp_path)
    store = TraceOutboxStore(path)
    trace = store.start_trace("turn.run", trace_id="trace-e")

    def _record(index: int) -> str:
        local = TraceOutboxStore(path)
        return local.record_completed_observation(
            trace_id=trace.trace_id,
            parent_observation_id=trace.root_observation_id,
            observation_type="event",
            name=f"runtime.event.{index}",
            metadata={"index": index},
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        observation_ids = list(executor.map(_record, range(32)))

    reopened = TraceOutboxStore(path)
    assert len(set(observation_ids)) == 32
    assert reopened.observation_count(trace.trace_id) == 33
    assert reopened.pending_count() == 2 + (32 * 2)


def test_sanitizer_drops_secrets_raw_content_and_truncates_deterministically() -> None:
    payload = {
        "authorization": "Bearer should-never-appear",
        "api_key": "sk-secret",
        "cookie": "session=secret",
        "env": {"SECRET": "hidden"},
        "prompt": "raw prompt",
        "response": "raw response",
        "code": "print('secret')",
        "command_output": "raw terminal output",
        "prompt_name": "planner",
        "prompt_version": "7",
        "nested": {"safe": "x" * 900},
        "items": list(range(100)),
    }

    sanitized = sanitize_payload(payload)
    encoded = json.dumps(sanitized, sort_keys=True)

    for forbidden in (
        "Bearer",
        "sk-secret",
        "session=secret",
        "raw prompt",
        "raw response",
        "print('secret')",
        "raw terminal output",
    ):
        assert forbidden not in encoded
    assert sanitized["prompt_name"] == "planner"
    assert sanitized["prompt_version"] == "7"
    assert str(sanitized["nested"]["safe"]).endswith("...[truncated]")
    assert len(sanitized["items"]) < 100
    assert sanitize_payload(payload) == sanitized
