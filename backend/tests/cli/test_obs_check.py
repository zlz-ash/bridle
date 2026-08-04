"""Fail-closed contracts for ``bridle obs check``."""
from __future__ import annotations

import os
from unittest.mock import MagicMock, call, patch

from typer.testing import CliRunner

from bridle.cli import app

runner = CliRunner()


def _local_env() -> dict[str, str]:
    return {
        "BRIDLE_OBSERVABILITY_MODE": "local_langfuse",
        "LANGFUSE_PUBLIC_KEY": "pk-local",
        "LANGFUSE_SECRET_KEY": "sk-local",
        "LANGFUSE_HOST": "http://127.0.0.1:3000",
    }


def _ready_status(*, pending_count: int = 0) -> dict[str, object]:
    return {
        "mode": "local_langfuse",
        "status": "ready",
        "pending_count": pending_count,
        "last_error_code": None,
    }


def _invoke_with_facade(facade: MagicMock):
    with (
        patch.dict(os.environ, _local_env(), clear=True),
        patch("bridle.cli.load_dotenv"),
        patch(
            "bridle.observability.facade.ObservabilityFacade",
            return_value=facade,
        ),
    ):
        return runner.invoke(app, ["obs", "check"])


def test_success_writes_flushes_queries_and_compares_complete_tree() -> None:
    trace = MagicMock(trace_id="trace-local-123")
    facade = MagicMock()
    facade.status.side_effect = [_ready_status(), _ready_status()]
    facade.start_trace.return_value = trace
    facade.local_observation_count.return_value = 2
    facade.verify_trace.return_value = True

    with patch(
        "bridle.logging.facade.get_logging_facade",
        side_effect=AssertionError("success diagnostics must not append to outbox"),
    ):
        result = _invoke_with_facade(facade)

    assert result.exit_code == 0, result.output
    assert "mode=local_langfuse" in result.output
    assert "trace_id=trace-local-123" in result.output
    assert "observations=2" in result.output
    assert "status=ready" in result.output
    facade.start_trace.assert_called_once_with("cli.check", phase="obs_check")
    facade.record_generation.assert_called_once_with(
        model="cli-check",
        input_summary={"source": "bridle obs check"},
        output_summary={"status": "ok"},
    )
    trace.end.assert_called_once_with(status="completed")
    assert facade.flush.call_args_list == [
        call(fail_closed=True),
        call(fail_closed=True),
    ]
    assert facade.method_calls[:2] == [
        call.flush(fail_closed=True),
        call.status(),
    ]
    facade.verify_trace.assert_called_once_with(
        "trace-local-123",
        expected_observations=2,
        timeout_seconds=10.0,
    )


def test_off_mode_fails_before_facade_or_network_construction() -> None:
    with (
        patch.dict(
            os.environ,
            {
                "LANGFUSE_PUBLIC_KEY": "pk-present",
                "LANGFUSE_SECRET_KEY": "sk-present",
                "LANGFUSE_HOST": "http://127.0.0.1:3000",
            },
            clear=True,
        ),
        patch("bridle.cli.load_dotenv"),
        patch("bridle.observability.facade.ObservabilityFacade") as facade_cls,
    ):
        result = runner.invoke(app, ["obs", "check"])

    assert result.exit_code == 2
    assert "error_code=observability_mode_not_local" in result.output
    facade_cls.assert_not_called()


def test_remote_host_is_rejected_before_facade_or_client_construction() -> None:
    env = _local_env()
    env["LANGFUSE_HOST"] = "https://cloud.langfuse.com"
    with (
        patch.dict(os.environ, env, clear=True),
        patch("bridle.cli.load_dotenv"),
        patch("bridle.observability.facade.ObservabilityFacade") as facade_cls,
        patch(
            "bridle.logging.facade.get_logging_facade",
            side_effect=AssertionError("invalid config must not resolve LoggingFacade"),
        ),
    ):
        result = runner.invoke(app, ["obs", "check"])

    assert result.exit_code == 2
    assert "error_code=observability_host_not_local" in result.output
    facade_cls.assert_not_called()


def test_unreachable_server_status_fails_before_test_trace() -> None:
    facade = MagicMock()
    facade.status.return_value = {
        "mode": "local_langfuse",
        "status": "degraded",
        "pending_count": 3,
        "last_error_code": "observability_server_unreachable",
    }

    result = _invoke_with_facade(facade)

    assert result.exit_code == 3
    assert "error_code=observability_server_unreachable" in result.output
    facade.start_trace.assert_not_called()


def test_readiness_flush_failure_fails_before_status_or_test_trace() -> None:
    class ReadinessError(RuntimeError):
        code = "observability_server_unreachable"

    facade = MagicMock()
    facade.flush.side_effect = ReadinessError("offline")

    result = _invoke_with_facade(facade)

    assert result.exit_code == 3
    assert "error_code=observability_server_unreachable" in result.output
    facade.status.assert_not_called()
    facade.start_trace.assert_not_called()


def test_trace_write_failure_has_stable_error_and_skips_delivery_flush() -> None:
    facade = MagicMock()
    facade.status.return_value = _ready_status()
    facade.start_trace.side_effect = RuntimeError("write failed")

    result = _invoke_with_facade(facade)

    assert result.exit_code == 4
    assert "error_code=observability_trace_write_failed" in result.output
    facade.record_generation.assert_not_called()
    facade.verify_trace.assert_not_called()
    facade.flush.assert_called_once_with(fail_closed=True)


def test_flush_failure_fails_closed_and_does_not_claim_verified() -> None:
    trace = MagicMock(trace_id="trace-flush-failed")
    facade = MagicMock()
    facade.status.return_value = _ready_status()
    facade.start_trace.return_value = trace
    facade.flush.side_effect = [None, RuntimeError("server unavailable")]

    with patch(
        "bridle.logging.facade.get_logging_facade",
        side_effect=AssertionError("flush diagnostics must not use the outbox"),
    ):
        result = _invoke_with_facade(facade)

    assert result.exit_code == 4
    assert "error_code=observability_flush_failed" in result.output
    assert "verified" not in result.output
    facade.verify_trace.assert_not_called()


def test_remote_tree_mismatch_is_nonzero() -> None:
    trace = MagicMock(trace_id="trace-tree-mismatch")
    facade = MagicMock()
    facade.status.return_value = _ready_status()
    facade.start_trace.return_value = trace
    facade.local_observation_count.return_value = 2
    facade.verify_trace.return_value = False

    result = _invoke_with_facade(facade)

    assert result.exit_code == 5
    assert "error_code=observability_trace_verification_failed" in result.output


def test_missing_trace_verification_result_is_nonzero() -> None:
    trace = MagicMock(trace_id="trace-verification-missing")
    facade = MagicMock()
    facade.status.return_value = _ready_status()
    facade.start_trace.return_value = trace
    facade.local_observation_count.return_value = 2
    facade.verify_trace.return_value = None

    result = _invoke_with_facade(facade)

    assert result.exit_code == 5
    assert "error_code=observability_trace_verification_failed" in result.output


def test_zero_local_observations_is_nonzero() -> None:
    trace = MagicMock(trace_id="trace-without-tree")
    facade = MagicMock()
    facade.status.return_value = _ready_status()
    facade.start_trace.return_value = trace
    facade.local_observation_count.return_value = 0

    result = _invoke_with_facade(facade)

    assert result.exit_code == 5
    assert "error_code=observability_local_tree_empty" in result.output
    facade.verify_trace.assert_not_called()


def test_pending_rows_after_verification_are_nonzero() -> None:
    trace = MagicMock(trace_id="trace-still-pending")
    facade = MagicMock()
    facade.status.side_effect = [_ready_status(), _ready_status(pending_count=1)]
    facade.start_trace.return_value = trace
    facade.local_observation_count.return_value = 2
    facade.verify_trace.return_value = True

    result = _invoke_with_facade(facade)

    assert result.exit_code == 6
    assert "error_code=observability_pending_after_flush" in result.output


def test_final_status_failure_has_stable_nonzero_exit() -> None:
    trace = MagicMock(trace_id="trace-status-failed")
    facade = MagicMock()
    facade.status.side_effect = [
        _ready_status(),
        RuntimeError("status unavailable"),
    ]
    facade.start_trace.return_value = trace
    facade.local_observation_count.return_value = 2
    facade.verify_trace.return_value = True

    result = _invoke_with_facade(facade)

    assert result.exit_code == 6
    assert "error_code=observability_status_unavailable" in result.output
