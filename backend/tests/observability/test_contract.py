"""Contract tests for unified observability/log field naming."""
from __future__ import annotations

from bridle.observability.schema import (
    CORE_EVENT_PREFIXES,
    STANDARD_IDENTITY_FIELDS,
    STANDARD_RESULT_FIELDS,
    ObservabilityContext,
)


class TestObservabilityContract:
    def test_standard_identity_fields(self) -> None:
        expected = {
            "app_instance_id",
            "session_id",
            "run_id",
            "node_id",
            "plan_id",
            "proposal_id",
        }
        assert expected.issubset(STANDARD_IDENTITY_FIELDS)

    def test_observability_context_emits_app_instance_id_as_top_level_metadata(self) -> None:
        metadata = ObservabilityContext(
            app_instance_id="app-instance-1",
            trace_id="trace-1",
        ).to_metadata()

        assert metadata["app_instance_id"] == "app-instance-1"
        assert metadata["trace_id"] == "trace-1"

    def test_standard_result_fields(self) -> None:
        expected = {"error_code", "duration_ms", "exit_code", "timed_out"}
        assert expected.issubset(STANDARD_RESULT_FIELDS)

    def test_core_event_prefixes(self) -> None:
        expected = {
            "project_session.",
            "agent.",
            "model.",
            "tool.",
            "workspace.",
        }
        assert expected == set(CORE_EVENT_PREFIXES)
