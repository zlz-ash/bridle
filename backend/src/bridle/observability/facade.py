"""Business-facing durable observability facade."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from bridle.observability.config import ObservabilityConfig
from bridle.observability.context import (
    active_observability_facade_scope,
    current_active_langfuse_trace,
    current_active_observability_facade,
    current_obs_context,
    obs_context_scope,
    set_active_langfuse_trace,
)
from bridle.observability.langfuse_adapter import LangfuseObservabilityAdapter
from bridle.observability.noop_adapter import (
    NoopObservabilityAdapter,
    NoopSpanHandle,
    NoopTraceHandle,
)
from bridle.observability.schema import (
    DeliveryResult,
    GenerationRecord,
    ObservabilityContext,
    ObservabilityStatus,
    ToolCallRecord,
    TraceVerificationResult,
)

_global_facade: ObservabilityFacade | None = None


def _build_adapter(
    config: ObservabilityConfig | Any,
) -> NoopObservabilityAdapter | LangfuseObservabilityAdapter:
    mode = str(getattr(config, "mode", "off"))
    if mode == "off":
        return NoopObservabilityAdapter()
    if mode == "local_langfuse":
        return LangfuseObservabilityAdapter(config)
    raise ValueError(f"unsupported observability mode: {mode}")


class ObservabilityFacade:
    def __init__(
        self,
        config: ObservabilityConfig | Any,
        *,
        adapter: NoopObservabilityAdapter | LangfuseObservabilityAdapter | None = None,
    ) -> None:
        self._config = config
        self._adapter = adapter if adapter is not None else _build_adapter(config)

    @property
    def adapter(self) -> NoopObservabilityAdapter | LangfuseObservabilityAdapter:
        return self._adapter

    def current_context(self) -> ObservabilityContext:
        return current_obs_context()

    @contextmanager
    def bind_context(self, ctx: ObservabilityContext) -> Iterator[None]:
        with obs_context_scope(ctx), active_observability_facade_scope(self):
            yield

    def status(self) -> ObservabilityStatus:
        return self._adapter.status()

    def start_trace(self, name: str, **metadata: Any) -> NoopTraceHandle | Any:
        merged = {**self.current_context().to_metadata(), **metadata}
        return self._adapter.start_trace(name, **merged)

    def start_span(self, name: str, **metadata: Any) -> NoopSpanHandle | Any:
        merged = {**self.current_context().to_metadata(), **metadata}
        return self._adapter.start_span(name, **merged)

    def record_generation(
        self,
        *,
        name: str = "model.generation",
        model: str,
        input_summary: dict[str, Any],
        output_summary: dict[str, Any],
        metadata: dict[str, Any] | None = None,
        usage: dict[str, Any] | None = None,
        duration_ms: int | None = None,
        status: str = "completed",
        error_code: str | None = None,
        prompt_lineage: Any | None = None,
    ) -> str | None:
        record = GenerationRecord(
            name=name,
            model=model,
            input_summary=input_summary,
            output_summary=output_summary,
            metadata={**self.current_context().to_metadata(), **(metadata or {})},
            usage=usage or {},
            duration_ms=duration_ms,
            status=status,
            error_code=error_code,
            prompt_lineage=prompt_lineage,
        )
        return self._adapter.record_generation(record)

    def record_tool_call(
        self,
        *,
        tool_name: str,
        input_summary: dict[str, Any],
        output_summary: dict[str, Any],
        duration_ms: int | None = None,
        status: str = "completed",
        error_code: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str | None:
        record = ToolCallRecord(
            tool_name=tool_name,
            input_summary=input_summary,
            output_summary=output_summary,
            duration_ms=duration_ms,
            status=status,
            error_code=error_code,
            metadata={**self.current_context().to_metadata(), **(metadata or {})},
        )
        return self._adapter.record_tool_call(record)

    def record_event(
        self,
        name: str,
        *,
        metadata: dict[str, Any] | None = None,
        status: str = "completed",
        error_code: str | None = None,
    ) -> str | None:
        merged = {**self.current_context().to_metadata(), **(metadata or {})}
        return self._adapter.record_event(
            name,
            metadata=merged,
            status=status,
            error_code=error_code,
        )

    def record_log_event(
        self,
        event: Any,
        *,
        trace_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        status: str = "completed",
        error_code: str | None = None,
    ) -> str | None:
        if isinstance(event, str):
            name = event
            event_trace_id = trace_id
            event_metadata = dict(metadata or {})
            event_status = status
            event_error = error_code
        else:
            name = str(getattr(event, "action", "") or "")
            event_trace_id = getattr(event, "trace_id", None)
            to_dict = getattr(event, "to_dict", None)
            event_metadata = dict(to_dict() if callable(to_dict) else {})
            event_status = str(getattr(event, "status", status))
            event_error = getattr(event, "error_code", error_code)
        active = current_active_langfuse_trace()
        active_trace_id = getattr(active, "trace_id", None)
        if not name or event_trace_id is None or event_trace_id != active_trace_id:
            return None
        return self._adapter.record_event(
            name,
            metadata=event_metadata,
            status=event_status,
            error_code=event_error,
        )

    def local_observation_count(self, trace_id: str) -> int:
        return self._adapter.local_observation_count(trace_id)

    def replay_pending(self, *, fail_closed: bool = False) -> DeliveryResult:
        return self._adapter.replay_pending(fail_closed=fail_closed)

    def flush(self, *, fail_closed: bool = False) -> DeliveryResult:
        return self._adapter.flush(fail_closed=fail_closed)

    def verify_trace(
        self,
        trace_id: str,
        *,
        expected_observations: int,
        timeout_seconds: float,
    ) -> TraceVerificationResult:
        return self._adapter.verify_trace(
            trace_id,
            expected_observations=expected_observations,
            timeout_seconds=timeout_seconds,
        )


def get_observability() -> ObservabilityFacade:
    global _global_facade
    active = current_active_observability_facade()
    if isinstance(active, ObservabilityFacade):
        return active
    if _global_facade is None:
        _global_facade = ObservabilityFacade(ObservabilityConfig.from_env())
    return _global_facade


def reset_observability() -> None:
    global _global_facade
    _global_facade = None
    set_active_langfuse_trace(None)
