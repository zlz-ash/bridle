"""Public Langfuse SDK v4 API fake used by observability tests."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any


def _event_value(event: Any, name: str) -> Any:
    if isinstance(event, dict):
        return event.get(name)
    return getattr(event, name, None)


def _body_value(body: Any, name: str) -> Any:
    if isinstance(body, dict):
        return body.get(name)
    return getattr(body, name, None)


class FakeIngestionApi:
    def __init__(self, owner: FakeLangfuse) -> None:
        self.owner = owner

    def batch(self, *, batch: Iterable[Any], **_kwargs: Any) -> SimpleNamespace:
        self.owner.batch_calls += 1
        events = list(batch)
        self.owner.batch_event_ids.append([str(_event_value(event, "id")) for event in events])
        if self.owner.fail_batch:
            raise RuntimeError("fake ingestion unavailable")
        for event in events:
            event_id = str(_event_value(event, "id"))
            self.owner.remote_events.setdefault(event_id, event)
        return SimpleNamespace(successes=[], errors=[])


class FakeHealthApi:
    def __init__(self, owner: FakeLangfuse) -> None:
        self.owner = owner

    def health(self, **_kwargs: Any) -> SimpleNamespace:
        self.owner.health_calls += 1
        if self.owner.fail_health:
            raise RuntimeError("fake health unavailable")
        return SimpleNamespace(status="OK", version="3-test")


class FakeTraceApi:
    def __init__(self, owner: FakeLangfuse) -> None:
        self.owner = owner

    def get(self, trace_id: str, **_kwargs: Any) -> SimpleNamespace:
        self.owner.trace_get_calls.append(trace_id)
        if self.owner.fail_query:
            raise RuntimeError("fake trace query unavailable")
        trace_events = [
            event
            for event in self.owner.remote_events.values()
            if _body_value(_event_value(event, "body"), "id") == trace_id
        ]
        if not trace_events:
            raise RuntimeError("trace not found")
        return SimpleNamespace(id=trace_id)


class FakeObservationsApi:
    def __init__(self, owner: FakeLangfuse) -> None:
        self.owner = owner

    def get_many(self, *, trace_id: str, **_kwargs: Any) -> SimpleNamespace:
        self.owner.observation_get_calls.append(trace_id)
        if self.owner.fail_query:
            raise RuntimeError("fake observation query unavailable")
        by_body_id: dict[str, Any] = {}
        for event in self.owner.remote_events.values():
            body = _event_value(event, "body")
            if str(_body_value(body, "trace_id") or "") != trace_id:
                continue
            body_id = str(_body_value(body, "id") or "")
            if body_id:
                by_body_id[body_id] = event
        data: list[SimpleNamespace] = []
        for body_id, event in by_body_id.items():
            body = _event_value(event, "body")
            parent_id = _body_value(body, "parent_observation_id")
            if self.owner.corrupt_parent and parent_id is not None:
                parent_id = "wrong-parent"
            data.append(
                SimpleNamespace(
                    id=body_id,
                    trace_id=trace_id,
                    parent_observation_id=parent_id,
                )
            )
        return SimpleNamespace(data=data, meta=SimpleNamespace(cursor=None))


@dataclass
class FakeApi:
    owner: FakeLangfuse
    ingestion: FakeIngestionApi = field(init=False)
    health: FakeHealthApi = field(init=False)
    trace: FakeTraceApi = field(init=False)
    observations: FakeObservationsApi = field(init=False)

    def __post_init__(self) -> None:
        self.ingestion = FakeIngestionApi(self.owner)
        self.health = FakeHealthApi(self.owner)
        self.trace = FakeTraceApi(self.owner)
        self.observations = FakeObservationsApi(self.owner)


class FakeLangfuse:
    """Records only public API traffic and deduplicates ingestion event IDs."""

    __version__ = "4.7.1-test"

    def __init__(
        self,
        *,
        public_key: str = "",
        secret_key: str = "",
        host: str = "",
        fail_batch: bool = False,
        fail_flush: bool = False,
        fail_health: bool = False,
        fail_query: bool = False,
        corrupt_parent: bool = False,
        omit_api: frozenset[str] | None = None,
        **_ignored: object,
    ) -> None:
        self.public_key = public_key
        self.secret_key = secret_key
        self.host = host
        self.fail_batch = fail_batch
        self.fail_flush = fail_flush
        self.fail_health = fail_health
        self.fail_query = fail_query
        self.corrupt_parent = corrupt_parent
        self.batch_calls = 0
        self.flush_calls = 0
        self.health_calls = 0
        self.trace_get_calls: list[str] = []
        self.observation_get_calls: list[str] = []
        self.batch_event_ids: list[list[str]] = []
        self.remote_events: dict[str, Any] = {}
        self.api = FakeApi(self)
        for name in omit_api or frozenset():
            target_name, method_name = name.split(".", 1)
            target = getattr(self.api, target_name)
            setattr(target, method_name, None)

    def flush(self) -> None:
        self.flush_calls += 1
        if self.fail_flush:
            raise RuntimeError("fake flush unavailable")
