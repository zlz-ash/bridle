"""No-op observability adapter."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from bridle.observability.schema import (
    DeliveryResult,
    GenerationRecord,
    ObservabilityDeliveryError,
    ObservabilityStatus,
    ToolCallRecord,
)


@dataclass
class NoopTraceHandle:
    trace_id: str = "noop"
    name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def start_span(self, name: str, **metadata: Any) -> NoopSpanHandle:
        return NoopSpanHandle(name=name, metadata=metadata)

    def end(self, *, status: str = "completed", error_code: str | None = None) -> None:
        _ = status
        _ = error_code


@dataclass
class NoopSpanHandle:
    span_id: str = "noop"
    name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def end(self, *, status: str = "completed", error_code: str | None = None) -> None:
        _ = status
        _ = error_code


class NoopObservabilityAdapter:
    def start_trace(self, name: str, **metadata: Any) -> NoopTraceHandle:
        return NoopTraceHandle(name=name, metadata=dict(metadata))

    def start_span(self, name: str, **metadata: Any) -> NoopSpanHandle:
        return NoopSpanHandle(name=name, metadata=dict(metadata))

    def record_generation(self, record: GenerationRecord) -> None:
        _ = record

    def record_tool_call(self, record: ToolCallRecord) -> None:
        _ = record

    def record_event(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def status(self) -> ObservabilityStatus:
        return ObservabilityStatus(mode="off", status="off", pending_count=0)

    def replay_pending(self, *, fail_closed: bool = False) -> DeliveryResult:
        _ = fail_closed
        return DeliveryResult(status="off", pending_count=0)

    def flush(self, *, fail_closed: bool = False) -> DeliveryResult:
        _ = fail_closed
        return DeliveryResult(status="off", pending_count=0)

    def local_observation_count(self, trace_id: str) -> int:
        _ = trace_id
        return 0

    def verify_trace(self, *_args: Any, **_kwargs: Any) -> None:
        raise ObservabilityDeliveryError("observability_mode_off")
