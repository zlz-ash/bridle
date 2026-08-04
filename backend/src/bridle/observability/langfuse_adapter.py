"""Durable local Langfuse Server v3 adapter using public Python SDK v4 APIs."""
from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from langfuse import Langfuse
from langfuse.api.commons.types import Usage
from langfuse.api.ingestion.types import (
    CreateObservationEvent,
    ObservationBody,
    ObservationType,
    TraceBody,
    TraceEvent,
    UpdateObservationEvent,
)

from bridle.observability.config import ObservabilityConfig
from bridle.observability.context import (
    current_active_langfuse_trace,
    current_obs_context,
    set_active_langfuse_trace,
)
from bridle.observability.outbox import OutboxEvent, TraceOutboxStore
from bridle.observability.schema import (
    DeliveryResult,
    GenerationRecord,
    ObservabilityDeliveryError,
    ObservabilityStatus,
    ToolCallRecord,
    TraceVerificationResult,
)

logger = logging.getLogger("bridle.observability")

_NETWORK_TIMEOUT_SECONDS = 5
_REQUEST_OPTIONS = {"timeout_in_seconds": _NETWORK_TIMEOUT_SECONDS}
_SDK_INCOMPATIBLE = "observability_sdk_incompatible"
_SDK_INIT_FAILED = "observability_sdk_init_failed"
_NOT_VERIFIED = "observability_not_verified"
_HEALTH_FAILED = "observability_health_failed"
_BATCH_FAILED = "observability_ingestion_batch_failed"
_FLUSH_FAILED = "observability_sdk_flush_failed"
_QUERY_FAILED = "observability_trace_query_failed"
_COUNT_MISMATCH = "observability_trace_count_mismatch"
_TREE_MISMATCH = "observability_trace_tree_mismatch"
_OUTBOX_WRITE_FAILED = "observability_outbox_write_failed"
_EVENT_TOO_LARGE = "observability_ingestion_event_too_large"

# Langfuse SDK v4 documents a 3.5 MB ingestion request limit. The stored compact
# JSON array is capped at 3.2 MB, leaving at least 300 KB for the request wrapper
# and any serializer expansion performed by the generated SDK client.
_MAX_INGESTION_BATCH_BYTES = 3_200_000


@dataclass(frozen=True)
class _DeliveryGroup:
    events: tuple[OutboxEvent, ...]
    oversized: bool = False


def _serialized_batch_size(events: Sequence[OutboxEvent]) -> int:
    """Exact UTF-8 bytes of the compact JSON array stored in the outbox."""
    if not events:
        return 2
    return 2 + sum(
        len(event.payload_json.encode("utf-8")) + (1 if index else 0)
        for index, event in enumerate(events)
    )


def _partition_events(events: Iterable[OutboxEvent]) -> Iterator[_DeliveryGroup]:
    """Yield stable sequence-ordered byte-bounded groups.

    A permanently oversized event is emitted as an isolated non-sendable group.
    This deliberately relaxes strict delivery ordering only for that event so a
    corrupt or pre-upgrade row cannot permanently block every later trace fact.
    """
    current: list[OutboxEvent] = []
    current_size = 2
    for event in events:
        event_size = len(event.payload_json.encode("utf-8"))
        single_size = 2 + event_size
        if single_size > _MAX_INGESTION_BATCH_BYTES:
            if current:
                yield _DeliveryGroup(events=tuple(current))
                current = []
                current_size = 2
            yield _DeliveryGroup(events=(event,), oversized=True)
            continue
        added_size = event_size + (1 if current else 0)
        if current and current_size + added_size > _MAX_INGESTION_BATCH_BYTES:
            yield _DeliveryGroup(events=tuple(current))
            current = []
            current_size = 2
            added_size = event_size
        current.append(event)
        current_size += added_size
    if current:
        yield _DeliveryGroup(events=tuple(current))


def _iter_pending_events(outbox: TraceOutboxStore) -> Iterator[OutboxEvent]:
    after_sequence = 0
    while True:
        page = outbox.pending_events(
            limit=500,
            after_sequence=after_sequence,
        )
        if not page:
            return
        yield from page
        after_sequence = page[-1].sequence


def _datetime(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _token_count(usage: Mapping[str, Any], *keys: str) -> int | None:
    for key in keys:
        if key not in usage:
            continue
        try:
            value = int(usage[key])
        except (TypeError, ValueError):
            return None
        return value if value >= 0 else None
    return None


def _normalize_generation_usage(usage: Mapping[str, Any]) -> dict[str, int] | None:
    recognized = {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "input",
        "output",
        "total",
    }
    if not recognized.intersection(usage):
        return None
    input_tokens = _token_count(usage, "prompt_tokens", "input_tokens", "input") or 0
    output_tokens = (
        _token_count(usage, "completion_tokens", "output_tokens", "output") or 0
    )
    total_tokens = _token_count(usage, "total_tokens", "total")
    if total_tokens is None:
        total_tokens = input_tokens + output_tokens
    return {
        "input": input_tokens,
        "output": output_tokens,
        "total": total_tokens,
    }


def _outbox_path(config: ObservabilityConfig | Any) -> Path:
    configured = getattr(config, "outbox_path", None)
    if configured:
        return Path(configured)
    return Path.cwd() / ".ai-dev-runtime" / "observability" / "trace-outbox.sqlite3"


def _call_with_request_options(method: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return method(*args, request_options=_REQUEST_OPTIONS, **kwargs)
    except TypeError as exc:
        if "request_options" not in str(exc):
            raise
        return method(*args, **kwargs)


def _required_method(root: Any, *parts: str) -> Any:
    current = root
    for part in parts:
        current = getattr(current, part, None)
    return current if callable(current) else None


def _ingestion_event(event: OutboxEvent) -> Any:
    payload = event.payload
    body = dict(payload["body"])
    if event.event_type == "trace-create":
        trace_body = TraceBody(
            id=body.get("id"),
            timestamp=_datetime(body.get("timestamp")),
            name=body.get("name"),
            user_id=body.get("user_id"),
            session_id=body.get("session_id"),
            metadata=body.get("metadata"),
        )
        return TraceEvent(
            id=event.event_id,
            timestamp=str(payload["timestamp"]),
            body=trace_body,
        )
    if event.event_type in {"observation-create", "observation-update"}:
        usage_payload = body.get("usage")
        sdk_usage = None
        if isinstance(usage_payload, Mapping):
            sdk_usage = Usage(
                input=int(usage_payload.get("input", 0)),
                output=int(usage_payload.get("output", 0)),
                total=int(usage_payload.get("total", 0)),
            )
        observation_body = ObservationBody(
            id=body.get("id"),
            trace_id=body.get("trace_id"),
            type=ObservationType(str(body.get("type", "SPAN"))),
            name=body.get("name"),
            start_time=_datetime(body.get("start_time")),
            end_time=_datetime(body.get("end_time")),
            model=body.get("model"),
            usage=sdk_usage,
            input=body.get("input"),
            output=body.get("output"),
            metadata=body.get("metadata"),
            parent_observation_id=body.get("parent_observation_id"),
        )
        event_class = (
            CreateObservationEvent
            if event.event_type == "observation-create"
            else UpdateObservationEvent
        )
        return event_class(
            id=event.event_id,
            timestamp=str(payload["timestamp"]),
            body=observation_body,
        )
    raise ObservabilityDeliveryError(
        _SDK_INCOMPATIBLE,
        f"unsupported outbox event type: {event.event_type}",
    )


@dataclass
class LangfuseTraceHandle:
    _adapter: LangfuseObservabilityAdapter
    trace_id: str
    root_observation_id: str
    name: str
    metadata: dict[str, Any] = field(default_factory=dict)
    _previous_active: Any | None = None

    def start_span(self, name: str, **metadata: Any) -> LangfuseSpanHandle:
        return self._adapter._start_span(
            name,
            parent_observation_id=self.root_observation_id,
            metadata={**self.metadata, **metadata},
        )

    def end(self, *, status: str = "completed", error_code: str | None = None) -> None:
        try:
            try:
                self._adapter.outbox.finish_trace(
                    self.trace_id,
                    status=status,
                    error_code=error_code,
                )
                self._adapter._log_queued("trace", self.trace_id)
            except Exception as exc:
                self._adapter._handle_outbox_write_failure(exc)
        finally:
            if current_active_langfuse_trace() is self:
                set_active_langfuse_trace(self._previous_active)


@dataclass
class LangfuseSpanHandle:
    _adapter: LangfuseObservabilityAdapter
    span_id: str
    trace_id: str
    name: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def end(self, *, status: str = "completed", error_code: str | None = None) -> None:
        try:
            self._adapter.outbox.finish_observation(
                self.span_id,
                status=status,
                error_code=error_code,
            )
            self._adapter._log_queued("observation", self.span_id)
        except Exception as exc:
            self._adapter._handle_outbox_write_failure(exc)


@dataclass
class UnavailableSpanHandle:
    span_id: str
    name: str

    def end(self, *, status: str = "completed", error_code: str | None = None) -> None:
        _ = status
        _ = error_code


@dataclass
class UnavailableTraceHandle:
    trace_id: str
    name: str
    _previous_active: Any | None = None

    def start_span(self, name: str, **metadata: Any) -> UnavailableSpanHandle:
        _ = metadata
        return UnavailableSpanHandle(span_id=f"unavailable-{uuid.uuid4()}", name=name)

    def end(self, *, status: str = "completed", error_code: str | None = None) -> None:
        _ = status
        _ = error_code
        if current_active_langfuse_trace() is self:
            set_active_langfuse_trace(self._previous_active)


class LangfuseObservabilityAdapter:
    """Always keeps local facts, even when the local Langfuse server is down."""

    def __init__(self, config: ObservabilityConfig | Any) -> None:
        self._config = config
        self.outbox = TraceOutboxStore(_outbox_path(config))
        self._client: Any | None = None
        self._status = "degraded"
        self._last_error_code: str | None = _NOT_VERIFIED
        try:
            client = Langfuse(
                public_key=config.langfuse_public_key,
                secret_key=config.langfuse_secret_key,
                host=config.langfuse_host,
                timeout=_NETWORK_TIMEOUT_SECONDS,
            )
        except Exception:
            self._set_degraded(_SDK_INIT_FAILED)
            logger.warning(
                "observability.config_rejected",
                extra={"detail": {"error_code": _SDK_INIT_FAILED}},
                exc_info=False,
            )
            return
        if not self._has_public_sdk_shape(client):
            self._set_degraded(_SDK_INCOMPATIBLE)
            logger.warning(
                "observability.config_rejected",
                extra={"detail": {"error_code": _SDK_INCOMPATIBLE}},
                exc_info=False,
            )
            return
        self._client = client

    @staticmethod
    def _has_public_sdk_shape(client: Any) -> bool:
        api = getattr(client, "api", None)
        health_api = getattr(api, "health", None)
        health = getattr(health_api, "health", None) or getattr(
            health_api, "get", None
        )
        return all(
            callable(method)
            for method in (
                _required_method(api, "ingestion", "batch"),
                health,
                _required_method(api, "trace", "get"),
                _required_method(api, "observations", "get_many"),
                getattr(client, "flush", None),
            )
        )

    @property
    def client(self) -> Any | None:
        return self._client

    def _set_degraded(self, error_code: str) -> None:
        self._status = "degraded"
        self._last_error_code = error_code

    def _set_ready(self) -> None:
        self._status = "ready"
        self._last_error_code = None

    def status(self) -> ObservabilityStatus:
        try:
            pending_count = self.outbox.pending_count()
        except Exception:
            pending_count = 0
            self._set_degraded(_OUTBOX_WRITE_FAILED)
        return ObservabilityStatus(
            mode="local_langfuse",
            status=self._status,
            pending_count=pending_count,
            last_error_code=self._last_error_code,
        )

    @staticmethod
    def _log_queued(kind: str, identity: str) -> None:
        logger.info(
            "observability.outbox_queued",
            extra={"detail": {"kind": kind, "identity": identity}},
        )

    @staticmethod
    def _fail_closed(explicit: bool) -> bool:
        return explicit or current_obs_context().run_mode == "live_test"

    def _handle_outbox_write_failure(self, exc: Exception) -> None:
        self._set_degraded(_OUTBOX_WRITE_FAILED)
        logger.error(
            "observability.export_failed",
            extra={"detail": {"error_code": _OUTBOX_WRITE_FAILED}},
            exc_info=False,
        )
        if self._fail_closed(False):
            raise ObservabilityDeliveryError(_OUTBOX_WRITE_FAILED) from exc

    def _result_or_raise(
        self,
        *,
        error_code: str,
        event_ids: Sequence[str],
        fail_closed: bool,
        exported_count: int = 0,
    ) -> DeliveryResult:
        if event_ids:
            self.outbox.record_export_failure(event_ids, error_code=error_code)
        self._set_degraded(error_code)
        result = DeliveryResult(
            status="degraded",
            pending_count=self.outbox.pending_count(),
            exported_count=exported_count,
            last_error_code=error_code,
        )
        logger.warning(
            "observability.export_failed",
            extra={
                "detail": {
                    "error_code": error_code,
                    "pending_count": result.pending_count,
                }
            },
            exc_info=False,
        )
        if self._fail_closed(fail_closed):
            raise ObservabilityDeliveryError(error_code)
        return result

    def _check_health(self) -> None:
        if self._client is None:
            raise ObservabilityDeliveryError(
                self._last_error_code or _SDK_INIT_FAILED
            )
        health_api = self._client.api.health
        method = getattr(health_api, "health", None) or getattr(
            health_api, "get", None
        )
        response = _call_with_request_options(method)
        status = str(getattr(response, "status", "ok")).lower()
        if status not in {"ok", "healthy", "ready"}:
            raise ObservabilityDeliveryError(_HEALTH_FAILED)

    def start_trace(
        self, name: str, **metadata: Any
    ) -> LangfuseTraceHandle | UnavailableTraceHandle:
        meta = dict(metadata)
        trace_id = str(meta.pop("trace_id", "") or "") or None
        previous = current_active_langfuse_trace()
        try:
            stored = self.outbox.start_trace(
                name,
                trace_id=trace_id,
                metadata=meta,
            )
        except Exception as exc:
            self._handle_outbox_write_failure(exc)
            unavailable = UnavailableTraceHandle(
                trace_id=trace_id or f"unavailable-{uuid.uuid4()}",
                name=name,
                _previous_active=previous,
            )
            set_active_langfuse_trace(unavailable)
            return unavailable
        handle = LangfuseTraceHandle(
            _adapter=self,
            trace_id=stored.trace_id,
            root_observation_id=stored.root_observation_id,
            name=stored.name,
            metadata=stored.metadata,
            _previous_active=previous,
        )
        set_active_langfuse_trace(handle)
        self._log_queued("trace", stored.trace_id)
        return handle

    def _active_trace(self) -> LangfuseTraceHandle | None:
        active = current_active_langfuse_trace()
        return active if isinstance(active, LangfuseTraceHandle) else None

    def _start_span(
        self,
        name: str,
        *,
        parent_observation_id: str,
        metadata: dict[str, Any],
    ) -> LangfuseSpanHandle | UnavailableSpanHandle:
        active = self._active_trace()
        if active is None:
            raise ObservabilityDeliveryError("observability_active_trace_required")
        try:
            span_id = self.outbox.start_observation(
                trace_id=active.trace_id,
                parent_observation_id=parent_observation_id,
                observation_type="span",
                name=name,
                metadata=metadata,
            )
        except Exception as exc:
            self._handle_outbox_write_failure(exc)
            return UnavailableSpanHandle(
                span_id=f"unavailable-{uuid.uuid4()}",
                name=name,
            )
        self._log_queued("observation", span_id)
        return LangfuseSpanHandle(
            _adapter=self,
            span_id=span_id,
            trace_id=active.trace_id,
            name=name,
            metadata=metadata,
        )

    def start_span(
        self, name: str, **metadata: Any
    ) -> LangfuseSpanHandle | UnavailableSpanHandle:
        active = self._active_trace()
        if active is None:
            raise ObservabilityDeliveryError("observability_active_trace_required")
        return self._start_span(
            name,
            parent_observation_id=active.root_observation_id,
            metadata={**active.metadata, **metadata},
        )

    def record_generation(self, record: GenerationRecord) -> str | None:
        active = self._active_trace()
        if active is None:
            return None
        metadata = {
            **record.metadata,
            "usage": record.usage,
            "duration_ms": record.duration_ms,
        }
        if record.prompt_lineage is not None:
            metadata.update(record.prompt_lineage.to_metadata())
        normalized_usage = _normalize_generation_usage(record.usage)
        try:
            observation_id = self.outbox.record_completed_observation(
                trace_id=active.trace_id,
                parent_observation_id=active.root_observation_id,
                observation_type="generation",
                name=record.name,
                metadata={**metadata, "model": record.model},
                input_summary=record.input_summary,
                output_summary=record.output_summary,
                status=record.status,
                error_code=record.error_code,
                model=record.model,
                usage=normalized_usage,
            )
        except Exception as exc:
            self._handle_outbox_write_failure(exc)
            return None
        self._log_queued("observation", observation_id)
        return observation_id

    def record_tool_call(self, record: ToolCallRecord) -> str | None:
        active = self._active_trace()
        if active is None:
            return None
        try:
            observation_id = self.outbox.record_completed_observation(
                trace_id=active.trace_id,
                parent_observation_id=active.root_observation_id,
                observation_type="tool",
                name=f"tool.{record.tool_name}",
                metadata={**record.metadata, "duration_ms": record.duration_ms},
                input_summary=record.input_summary,
                output_summary=record.output_summary,
                status=record.status,
                error_code=record.error_code,
            )
        except Exception as exc:
            self._handle_outbox_write_failure(exc)
            return None
        self._log_queued("observation", observation_id)
        return observation_id

    def record_event(
        self,
        name: str,
        *,
        metadata: dict[str, Any] | None = None,
        status: str = "completed",
        error_code: str | None = None,
    ) -> str | None:
        active = self._active_trace()
        if active is None:
            return None
        try:
            observation_id = self.outbox.record_completed_observation(
                trace_id=active.trace_id,
                parent_observation_id=active.root_observation_id,
                observation_type="event",
                name=name,
                metadata=metadata,
                status=status,
                error_code=error_code,
            )
        except Exception as exc:
            self._handle_outbox_write_failure(exc)
            return None
        self._log_queued("observation", observation_id)
        return observation_id

    def local_observation_count(self, trace_id: str) -> int:
        return self.outbox.observation_count(trace_id)

    def replay_pending(self, *, fail_closed: bool = False) -> DeliveryResult:
        pending = self.outbox.pending_events()
        event_ids = [event.event_id for event in pending]
        if self._client is None:
            return self._result_or_raise(
                error_code=self._last_error_code or _SDK_INIT_FAILED,
                event_ids=event_ids,
                fail_closed=fail_closed,
            )
        try:
            self._check_health()
        except Exception:
            return self._result_or_raise(
                error_code=_HEALTH_FAILED,
                event_ids=event_ids,
                fail_closed=fail_closed,
            )
        if not pending:
            try:
                self._client.flush()
            except Exception:
                return self._result_or_raise(
                    error_code=_FLUSH_FAILED,
                    event_ids=(),
                    fail_closed=fail_closed,
                )
            self._set_ready()
            return DeliveryResult(status="ready", pending_count=0)
        exported_count = 0
        oversized_ids: list[str] = []
        groups = _partition_events(_iter_pending_events(self.outbox))
        for group in groups:
            event_ids = [event.event_id for event in group.events]
            if group.oversized:
                self.outbox.record_export_failure(
                    event_ids,
                    error_code=_EVENT_TOO_LARGE,
                )
                oversized_ids.extend(event_ids)
                logger.warning(
                    "observability.export_failed",
                    extra={
                        "detail": {
                            "error_code": _EVENT_TOO_LARGE,
                            "event_id": event_ids[0],
                        }
                    },
                    exc_info=False,
                )
                continue
            try:
                response = _call_with_request_options(
                    self._client.api.ingestion.batch,
                    batch=[_ingestion_event(event) for event in group.events],
                )
                if getattr(response, "errors", None):
                    raise ObservabilityDeliveryError(_BATCH_FAILED)
            except Exception:
                return self._result_or_raise(
                    error_code=_BATCH_FAILED,
                    event_ids=event_ids,
                    fail_closed=fail_closed,
                    exported_count=exported_count,
                )
            try:
                self._client.flush()
            except Exception:
                return self._result_or_raise(
                    error_code=_FLUSH_FAILED,
                    event_ids=event_ids,
                    fail_closed=fail_closed,
                    exported_count=exported_count,
                )
            self.outbox.mark_exported(event_ids)
            exported_count += len(event_ids)
        remaining = self.outbox.pending_count()
        if oversized_ids:
            self._set_degraded(_EVENT_TOO_LARGE)
            result = DeliveryResult(
                status="degraded",
                pending_count=remaining,
                exported_count=exported_count,
                last_error_code=_EVENT_TOO_LARGE,
            )
            if self._fail_closed(fail_closed):
                raise ObservabilityDeliveryError(_EVENT_TOO_LARGE)
            return result
        self._set_ready()
        result = DeliveryResult(
            status="ready",
            pending_count=remaining,
            exported_count=exported_count,
        )
        logger.info(
            "observability.replay",
            extra={"detail": {"status": "ready", "exported_count": exported_count}},
        )
        return result

    def flush(self, *, fail_closed: bool = False) -> DeliveryResult:
        result = self.replay_pending(fail_closed=fail_closed)
        logger.info(
            "observability.flush",
            extra={
                "detail": {
                    "status": result.status,
                    "pending_count": result.pending_count,
                    "last_error_code": result.last_error_code,
                }
            },
        )
        return result

    def verify_trace(
        self,
        trace_id: str,
        *,
        expected_observations: int,
        timeout_seconds: float,
    ) -> TraceVerificationResult:
        if self._client is None:
            raise ObservabilityDeliveryError(
                self._last_error_code or _SDK_INIT_FAILED
            )
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        local_observations = self.outbox.list_observations(trace_id)
        local_count = len(local_observations)
        local_tree = {
            observation.observation_id: observation.parent_observation_id
            for observation in local_observations
        }
        last_code = _QUERY_FAILED
        while True:
            try:
                self._check_health()
                _call_with_request_options(self._client.api.trace.get, trace_id)
                remote_observations: list[Any] = []
                cursor: str | None = None
                while True:
                    response = _call_with_request_options(
                        self._client.api.observations.get_many,
                        trace_id=trace_id,
                        limit=100,
                        cursor=cursor,
                    )
                    page = list(getattr(response, "data", response))
                    remote_observations.extend(page)
                    meta = getattr(response, "meta", None)
                    next_cursor = getattr(meta, "cursor", None)
                    if not next_cursor or next_cursor == cursor:
                        break
                    cursor = str(next_cursor)
                remote_count = len(remote_observations)
                remote_tree = {
                    str(observation.id): getattr(
                        observation,
                        "parent_observation_id",
                        None,
                    )
                    for observation in remote_observations
                }
                counts_match = (
                    local_count == expected_observations
                    and remote_count == local_count
                )
                if counts_match and remote_tree == local_tree:
                    self._set_ready()
                    result = TraceVerificationResult(
                        trace_id=trace_id,
                        local_observation_count=local_count,
                        remote_observation_count=remote_count,
                    )
                    logger.info(
                        "observability.trace_verified",
                        extra={
                            "detail": {
                                "trace_id": trace_id,
                                "observation_count": remote_count,
                            }
                        },
                    )
                    return result
                last_code = _TREE_MISMATCH if counts_match else _COUNT_MISMATCH
            except ObservabilityDeliveryError as exc:
                last_code = exc.code
            except Exception:
                last_code = _QUERY_FAILED
            if time.monotonic() >= deadline:
                self._set_degraded(last_code)
                raise ObservabilityDeliveryError(last_code)
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
