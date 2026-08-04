"""Langfuse SDK v4 ingestion and durable replay contracts."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from bridle.observability.langfuse_adapter import (
    _MAX_INGESTION_BATCH_BYTES,
    LangfuseObservabilityAdapter,
    _partition_events,
    _serialized_batch_size,
)
from bridle.observability.outbox import OutboxEvent
from bridle.observability.schema import GenerationRecord, ToolCallRecord

from .fake_langfuse import FakeLangfuse


def _config(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        mode="local_langfuse",
        enabled=True,
        provider="langfuse",
        langfuse_public_key="pk-local",
        langfuse_secret_key="sk-local",
        langfuse_host="http://127.0.0.1:3000",
        outbox_path=(
            tmp_path
            / ".ai-dev-runtime"
            / "observability"
            / "trace-outbox.sqlite3"
        ),
    )


def _adapter(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    client: FakeLangfuse | None = None,
) -> tuple[LangfuseObservabilityAdapter, FakeLangfuse]:
    fake = client or FakeLangfuse()
    monkeypatch.setattr(
        "bridle.observability.langfuse_adapter.Langfuse",
        lambda **_kwargs: fake,
    )
    return LangfuseObservabilityAdapter(_config(tmp_path)), fake


def test_batch_then_flush_marks_events_exported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, client = _adapter(monkeypatch, tmp_path)
    trace = adapter.start_trace("turn.run", trace_id="trace-a", project_id="p1")
    adapter.record_event("runtime.child.completed", metadata={"attempt": 1})
    trace.end(status="completed")

    result = adapter.flush()

    assert result.status == "ready"
    assert result.pending_count == 0
    assert result.exported_count == 5
    assert client.batch_calls == 1
    assert client.flush_calls == 1
    assert len(client.remote_events) == 5


def test_flush_failure_replays_same_ids_and_remote_deduplicates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = FakeLangfuse(fail_flush=True)
    adapter, client = _adapter(monkeypatch, tmp_path, client=client)
    adapter.start_trace("turn.run", trace_id="trace-b")
    original_ids = [event.event_id for event in adapter.outbox.pending_events()]

    first = adapter.replay_pending()

    assert first.status == "degraded"
    assert first.pending_count == len(original_ids)
    assert [event.event_id for event in adapter.outbox.pending_events()] == original_ids
    assert {event.attempt_count for event in adapter.outbox.pending_events()} == {1}
    remote_after_first = len(client.remote_events)

    client.fail_flush = False
    second = adapter.replay_pending()

    assert second.status == "ready"
    assert second.pending_count == 0
    assert client.batch_event_ids[0] == client.batch_event_ids[1]
    assert len(client.remote_events) == remote_after_first


def test_batch_failure_keeps_pending_and_sets_stable_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, _client = _adapter(
        monkeypatch,
        tmp_path,
        client=FakeLangfuse(fail_batch=True),
    )
    adapter.start_trace("turn.run", trace_id="trace-c")

    result = adapter.replay_pending()

    assert result.status == "degraded"
    assert result.last_error_code == "observability_ingestion_batch_failed"
    assert result.pending_count == 2
    assert {event.attempt_count for event in adapter.outbox.pending_events()} == {1}


def test_sdk_shape_failure_keeps_outbox_adapter_degraded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, _client = _adapter(
        monkeypatch,
        tmp_path,
        client=FakeLangfuse(omit_api=frozenset({"ingestion.batch"})),
    )

    trace = adapter.start_trace("turn.run", trace_id="trace-d")
    trace.end(status="failed", error_code="turn_failed")

    status = adapter.status()
    assert status.status == "degraded"
    assert status.pending_count == 3
    assert status.last_error_code == "observability_sdk_incompatible"


def test_verify_trace_uses_health_trace_and_observations_public_apis(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, client = _adapter(monkeypatch, tmp_path)
    trace = adapter.start_trace("turn.run", trace_id="trace-e")
    adapter.record_event("runtime.child.completed")
    trace.end(status="completed")
    adapter.flush(fail_closed=True)

    result = adapter.verify_trace(
        trace.trace_id,
        expected_observations=2,
        timeout_seconds=0.01,
    )

    assert result.trace_id == trace.trace_id
    assert result.local_observation_count == 2
    assert result.remote_observation_count == 2
    assert client.health_calls == 2
    assert client.trace_get_calls == [trace.trace_id]
    assert client.observation_get_calls == [trace.trace_id]


def test_verify_trace_mismatch_raises_stable_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from bridle.observability.schema import ObservabilityDeliveryError

    adapter, _client = _adapter(monkeypatch, tmp_path)
    trace = adapter.start_trace("turn.run", trace_id="trace-f")
    adapter.flush(fail_closed=True)

    with pytest.raises(ObservabilityDeliveryError) as caught:
        adapter.verify_trace(
            trace.trace_id,
            expected_observations=99,
            timeout_seconds=0.01,
        )
    assert caught.value.code == "observability_trace_count_mismatch"


def test_verify_trace_rejects_remote_parent_tree_mismatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from bridle.observability.schema import ObservabilityDeliveryError

    adapter, _client = _adapter(
        monkeypatch,
        tmp_path,
        client=FakeLangfuse(corrupt_parent=True),
    )
    trace = adapter.start_trace("turn.run", trace_id="trace-parent")
    adapter.record_event("runtime.child.completed")
    trace.end(status="completed")
    adapter.flush(fail_closed=True)

    with pytest.raises(ObservabilityDeliveryError) as caught:
        adapter.verify_trace(
            trace.trace_id,
            expected_observations=2,
            timeout_seconds=0.01,
        )
    assert caught.value.code == "observability_trace_tree_mismatch"


def test_generation_and_tool_payloads_are_sanitized_before_outbox(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, _client = _adapter(monkeypatch, tmp_path)
    adapter.start_trace("turn.run", trace_id="trace-g")
    adapter.record_generation(
        GenerationRecord(
            name="model.generation",
            model="local-scripted",
            input_summary={"messages_count": 2, "prompt": "raw-secret-prompt"},
            output_summary={"finish_reason": "stop", "response": "raw-secret-response"},
            metadata={"authorization": "Bearer secret"},
        )
    )
    adapter.record_tool_call(
        ToolCallRecord(
            tool_name="read",
            input_summary={"path": "a.py", "code": "secret-code"},
            output_summary={"status": "completed", "command_output": "secret-output"},
        )
    )

    encoded = "\n".join(event.payload_json for event in adapter.outbox.pending_events())
    for forbidden in (
        "raw-secret-prompt",
        "raw-secret-response",
        "Bearer secret",
        "secret-code",
        "secret-output",
    ):
        assert forbidden not in encoded
    assert adapter.local_observation_count("trace-g") == 3


def test_generation_promotes_openai_model_and_usage_to_standard_sdk_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, client = _adapter(monkeypatch, tmp_path)
    adapter.start_trace("turn.run", trace_id="trace-generation-fields")
    observation_id = adapter.record_generation(
        GenerationRecord(
            name="model.generation",
            model="openai-compatible-model",
            input_summary={"messages_count": 2},
            output_summary={"finish_reason": "stop"},
            metadata={"provider": "openai_compatible"},
            usage={
                "prompt_tokens": 7,
                "completion_tokens": 3,
                "total_tokens": 10,
            },
        )
    )
    assert observation_id is not None

    generation_events = [
        event
        for event in adapter.outbox.pending_events()
        if event.observation_id == observation_id
    ]
    assert len(generation_events) == 2
    for event in generation_events:
        body = event.payload["body"]
        assert body["model"] == "openai-compatible-model"
        assert body["usage"] == {"input": 7, "output": 3, "total": 10}
        assert body["metadata"]["model"] == "openai-compatible-model"
        assert body["metadata"]["usage"]["prompt_tokens"] == 7

    adapter.replay_pending(fail_closed=True)
    remote = next(
        event
        for event in client.remote_events.values()
        if str(getattr(event.body, "id", "")) == observation_id
    )
    assert remote.body.model == "openai-compatible-model"
    assert remote.body.usage.input == 7
    assert remote.body.usage.output == 3
    assert remote.body.usage.total == 10


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({"prompt_tokens": 4, "completion_tokens": 6}, {"input": 4, "output": 6, "total": 10}),
        ({"total_tokens": 9}, {"input": 0, "output": 0, "total": 9}),
        ({"unrecognized": 12}, None),
    ],
)
def test_generation_usage_missing_field_rules(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    usage: dict[str, int],
    expected: dict[str, int] | None,
) -> None:
    adapter, _client = _adapter(monkeypatch, tmp_path)
    adapter.start_trace("turn.run", trace_id="trace-generation-missing")
    observation_id = adapter.record_generation(
        GenerationRecord(
            name="model.generation",
            model="model-a",
            input_summary={"messages_count": 1},
            output_summary={"finish_reason": "stop"},
            usage=usage,
        )
    )
    event = next(
        event
        for event in adapter.outbox.pending_events()
        if event.observation_id == observation_id
        and event.event_type == "observation-create"
    )

    assert event.payload["body"].get("usage") == expected


def test_replay_reports_total_exported_across_multiple_batches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, client = _adapter(monkeypatch, tmp_path)
    adapter.start_trace("turn.run", trace_id="trace-many")
    batch_metadata = {f"field_{index:02d}": "x" * 256 for index in range(32)}
    for index in range(260):
        adapter.record_event(
            f"runtime.event.{index}",
            metadata=batch_metadata,
        )

    result = adapter.replay_pending(fail_closed=True)

    assert result.pending_count == 0
    assert result.exported_count == 522
    assert client.batch_calls > 1
    assert len(client.remote_events) == 522


def _synthetic_event(sequence: int, payload_bytes: int) -> OutboxEvent:
    payload = json.dumps(
        {"body": {"safe": "x" * payload_bytes}},
        separators=(",", ":"),
    )
    return OutboxEvent(
        sequence=sequence,
        event_id=f"event-{sequence}",
        body_id=f"body-{sequence}",
        event_type="observation-create",
        trace_id="trace-boundary",
        observation_id=f"body-{sequence}",
        payload_json=payload,
        state="pending",
        attempt_count=0,
        last_error_code=None,
        created_at="2026-08-01T00:00:00+00:00",
        exported_at=None,
    )


def test_byte_partition_preserves_sequence_and_stays_below_safe_limit() -> None:
    events = [
        _synthetic_event(1, _MAX_INGESTION_BATCH_BYTES - 2_000),
        _synthetic_event(2, 2_000),
        _synthetic_event(3, 1_000),
    ]

    groups = list(_partition_events(events))
    sendable = [group for group in groups if not group.oversized]

    assert [[event.sequence for event in group.events] for group in sendable] == [
        [1],
        [2, 3],
    ]
    assert all(
        _serialized_batch_size(group.events) <= _MAX_INGESTION_BATCH_BYTES
        for group in sendable
    )
    assert all(
        _serialized_batch_size(group.events) < 3_500_000 for group in sendable
    )


def test_500_large_events_are_split_by_utf8_bytes_with_stable_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, client = _adapter(monkeypatch, tmp_path)
    large_metadata = {f"field_{index:02d}": "界" * 512 for index in range(32)}
    adapter.start_trace("turn.run", trace_id="trace-large-batch")
    for index in range(249):
        adapter.record_event(
            f"runtime.large.{index}",
            metadata=large_metadata,
        )
    original = adapter.outbox.pending_events(limit=1_000)
    assert len(original) == 500
    original_ids = [event.event_id for event in original]
    by_id = {event.event_id: event for event in original}

    result = adapter.replay_pending(fail_closed=True)

    assert result.exported_count == 500
    assert result.pending_count == 0
    assert client.batch_calls > 1
    exported_batches = [
        [by_id[event_id] for event_id in event_ids]
        for event_ids in client.batch_event_ids
    ]
    assert [
        event.event_id for batch in exported_batches for event in batch
    ] == original_ids
    assert all(
        _serialized_batch_size(batch) <= _MAX_INGESTION_BATCH_BYTES
        for batch in exported_batches
    )
    assert all(_serialized_batch_size(batch) < 3_500_000 for batch in exported_batches)


def test_oversized_event_stays_pending_without_blocking_later_events(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter, client = _adapter(monkeypatch, tmp_path)
    adapter.start_trace("turn.run", trace_id="trace-oversized")
    adapter.record_event("runtime.after.oversized")
    pending = adapter.outbox.pending_events()
    oversized = pending[0]
    oversized_payload = json.dumps(
        {
            "id": oversized.event_id,
            "timestamp": oversized.created_at,
            "type": oversized.event_type,
            "body": {
                "id": oversized.body_id,
                "name": "oversized",
                "metadata": {"safe": "x" * (_MAX_INGESTION_BATCH_BYTES + 1_000)},
            },
        },
        separators=(",", ":"),
    )
    with closing(sqlite3.connect(adapter.outbox.path)) as connection:
        connection.execute(
            "UPDATE trace_outbox_events SET payload_json = ? WHERE event_id = ?",
            (oversized_payload, oversized.event_id),
        )
        connection.commit()

    first = adapter.replay_pending()

    assert first.status == "degraded"
    assert first.last_error_code == "observability_ingestion_event_too_large"
    assert first.exported_count == len(pending) - 1
    remaining = adapter.outbox.pending_events()
    assert [event.event_id for event in remaining] == [oversized.event_id]
    assert remaining[0].attempt_count == 1
    assert remaining[0].last_error_code == "observability_ingestion_event_too_large"
    sent_ids = [event_id for batch in client.batch_event_ids for event_id in batch]
    assert oversized.event_id not in sent_ids

    second = adapter.replay_pending()

    assert second.status == "degraded"
    replayed = adapter.outbox.pending_events()
    assert [event.event_id for event in replayed] == [oversized.event_id]
    assert replayed[0].attempt_count == 2
    assert len(client.remote_events) == len(pending) - 1
