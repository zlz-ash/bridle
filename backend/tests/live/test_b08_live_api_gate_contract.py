"""Fail-closed local contracts for the paid B08 live API gate."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from bridle.logging.facade import LoggingFacade
from tests.live import test_controlled_real_api_chain as live_chain

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "run_b08_live_api_gate.py"
PROXY = "http://127.0.0.1:7890"
SOURCE_DIGEST = f"sha256:{'a' * 64}"
IMAGE_DIGEST = f"sha256:{'b' * 64}"
GITHUB_SHA = "c" * 40


def _load_gate():
    spec = importlib.util.spec_from_file_location("bridle_b08_live_gate", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = _load_gate()


class _LedgerHttpClient:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self.responses = responses
        self.bodies: list[dict[str, Any]] = []

    async def post(self, _url: str, *, content: bytes, **_kwargs: Any) -> httpx.Response:
        self.bodies.append(json.loads(content.decode("utf-8")))
        return self.responses.pop(0)


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def emit(self, event: Any) -> None:
        self.events.append(event)


def _env(repo_root: Path) -> dict[str, str]:
    receipt_dir = repo_root / ".ai-dev-runtime" / "b07-linux-docker-gate" / "verified"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    (receipt_dir / "session-summary.json").write_text(
        json.dumps(
            {
                "schema": "bridle.docker_evidence_summary/v1",
                "complete": True,
                "status": "passed",
                "session_id": "b07-verified",
                "platform": "linux",
                "source_digest": SOURCE_DIGEST,
                "github_sha": GITHUB_SHA,
                "pytest_exitstatus": 0,
            }
        ),
        encoding="utf-8",
    )
    return {
        "BRIDLE_RUN_LIVE_API_TESTS": "1",
        "BRIDLE_AGENT_PROVIDER": "deepseek",
        "BRIDLE_AGENT_MODEL": "deepseek-v4-flash",
        "BRIDLE_AGENT_API_KEY": "sk-live-contract-secret-123456",
        "BRIDLE_AGENT_BASE_URL": "https://api.deepseek.com/v1",
        "BRIDLE_AGENT_PROXY": PROXY,
        "HTTPS_PROXY": PROXY,
        "HTTP_PROXY": PROXY,
        "BRIDLE_OBSERVABILITY_MODE": "local_langfuse",
        "LANGFUSE_PUBLIC_KEY": "pk-live-local",
        "LANGFUSE_SECRET_KEY": "sk-live-local-secret",
        "LANGFUSE_HOST": "http://127.0.0.1:3000",
        "BRIDLE_LIVE_API_MAX_PROVIDER_CALLS": "6",
        "BRIDLE_LIVE_API_MAX_OUTPUT_TOKENS": "256",
        "BRIDLE_LIVE_API_MAX_TOTAL_TOKENS": "4096",
        "BRIDLE_LIVE_API_MAX_COST_USD": "0.02",
        "BRIDLE_LIVE_API_MAX_WALL_SECONDS": "180",
        "BRIDLE_B07_DOCKER_EVIDENCE_DIR": str(receipt_dir),
        "BRIDLE_REVIEW_SOURCE_DIGEST": SOURCE_DIGEST,
        "BRIDLE_REVIEW_IMAGE_DIGEST": IMAGE_DIGEST,
        "GITHUB_SHA": GITHUB_SHA,
    }


def _live_evidence(environ: dict[str, str]) -> dict[str, Any]:
    return {
        "schema": "bridle.live_api_evidence/v1",
        "complete": True,
        "status": "passed",
        "provider": environ["BRIDLE_AGENT_PROVIDER"],
        "model": environ["BRIDLE_AGENT_MODEL"],
        "budget": {
            "max_provider_calls": 6,
            "max_output_tokens": 256,
            "max_total_tokens": 4096,
            "max_cost_usd": 0.02,
            "max_wall_seconds": 180,
            "actual_provider_calls": 4,
            "actual_total_tokens": 732,
            "estimated_cost_usd": 0.004,
            "actual_wall_seconds": 12.5,
        },
        "categories": {
            "transport": {
                "status": "passed",
                "request_id": "req-contract",
                "usage": {
                    "prompt_tokens": 600,
                    "completion_tokens": 132,
                    "total_tokens": 732,
                },
            },
            "provider": {
                "status": "passed",
                "provider": "deepseek",
                "model": "deepseek-v4-flash",
                "ordinary_reply_verified": True,
            },
            "tool": {
                "status": "passed",
                "tool_name": "read_project_map",
                "call_count": 1,
            },
            "runtime": {
                "status": "passed",
                "parent_turn_id": "turn-contract",
                "child_attempt_id": "attempt-contract",
                "result_message_id": "child-result-attempt-contract",
                "mail_status": "delivered",
                "provider_request_state": "finished",
                "node_resolution": "applied",
                "child_provider": "deepseek",
                "trace_id": "trace-contract",
                "terminal_status": "completed",
                "duplicate_result_blocked": True,
                "duplicate_error_code": "runtime_child_attempt_receipt_conflict",
            },
            "observability": {
                "status": "passed",
                "trace_id": "trace-contract",
                "observation_count": 8,
            },
            "container": {
                "status": "passed",
                "docker_session_id": "b07-verified",
                "platform": "linux",
                "source_digest": SOURCE_DIGEST,
                "image_digest": IMAGE_DIGEST,
                "github_sha": GITHUB_SHA,
            },
        },
    }


class FakeRun:
    def __init__(
        self,
        *,
        docker_exit: int = 0,
        pytest_exit: int = 0,
        all_skipped: bool = False,
        wrong_testcase_identity: bool = False,
        write_evidence: bool = True,
        evidence_mutator=None,
        failure_layer: str | None = None,
        failure_error_code: str = "provider_contract_failure",
        pytest_exception: BaseException | None = None,
    ) -> None:
        self.docker_exit = docker_exit
        self.pytest_exit = pytest_exit
        self.all_skipped = all_skipped
        self.wrong_testcase_identity = wrong_testcase_identity
        self.write_evidence = write_evidence
        self.evidence_mutator = evidence_mutator
        self.failure_layer = failure_layer
        self.failure_error_code = failure_error_code
        self.pytest_exception = pytest_exception
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv, **kwargs):
        command = [str(value) for value in argv]
        self.calls.append((command, dict(kwargs)))
        if any(value.endswith("run_docker_gate.py") for value in command):
            return subprocess.CompletedProcess(command, self.docker_exit, stdout="", stderr="")
        if "-m" in command and "pytest" in command:
            if self.pytest_exception is not None:
                raise self.pytest_exception
            junit_arg = next(value for value in command if value.startswith("--junitxml="))
            junit_path = Path(junit_arg.split("=", 1)[1])
            skipped = 2 if self.all_skipped else 0
            testcases = (
                '<testcase classname="tests.live.test_controlled_real_api_chain" '
                'name="test_controlled_real_deepseek_ordinary_reply" />'
                '<testcase classname="tests.live.test_controlled_real_api_chain" '
                'name="test_controlled_real_deepseek_parent_child_chain" />'
            )
            if self.wrong_testcase_identity:
                testcases = (
                    '<testcase classname="backend.tests.live.test_other" name="test_other_a" />'
                    '<testcase classname="backend.tests.live.test_other" name="test_other_b" />'
                )
            junit_path.write_text(
                (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    f'<testsuites tests="2" failures="0" errors="0" skipped="{skipped}">'
                    f'<testsuite tests="2" failures="0" errors="0" skipped="{skipped}">'
                    f"{testcases}</testsuite>"
                    "</testsuites>"
                ),
                encoding="utf-8",
            )
            child_env = kwargs["env"]
            if self.write_evidence:
                evidence = (
                    {
                        "schema": "bridle.live_api_evidence/v1",
                        "complete": False,
                        "status": "failed",
                        "provider": child_env["BRIDLE_AGENT_PROVIDER"],
                        "model": child_env["BRIDLE_AGENT_MODEL"],
                        "failure": {
                            "layer": self.failure_layer,
                            "error_code": self.failure_error_code,
                        },
                    }
                    if self.failure_layer is not None
                    else _live_evidence(child_env)
                )
                if self.evidence_mutator is not None:
                    self.evidence_mutator(evidence)
                Path(child_env["BRIDLE_LIVE_API_EVIDENCE_FILE"]).write_text(
                    json.dumps(evidence),
                    encoding="utf-8",
                )
            return subprocess.CompletedProcess(command, self.pytest_exit, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {command}")


def _execute(
    tmp_path: Path,
    *,
    environ: dict[str, str] | None = None,
    run: FakeRun | None = None,
    evidence_root: Path | None = None,
):
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True)
    source_env = environ or _env(repo_root)
    sink = _RecordingSink()
    fake_run = run or FakeRun()
    result = gate.execute_gate(
        repo_root,
        evidence_root or repo_root / ".ai-dev-runtime" / "b08-live-api-gate",
        environ=source_env,
        run=fake_run,
        python_executable="python",
        session_id="contract-run",
        facade=LoggingFacade(sinks=[sink]),
    )
    return result, fake_run, sink


def _execute_failure(
    tmp_path: Path,
    *,
    run: FakeRun,
) -> tuple[gate.B08LiveGateError, dict[str, Any], _RecordingSink, dict[str, str]]:
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True)
    environ = _env(repo_root)
    evidence_root = repo_root / ".ai-dev-runtime" / "b08-live-api-gate"
    sink = _RecordingSink()
    with pytest.raises(gate.B08LiveGateError) as captured:
        gate.execute_gate(
            repo_root,
            evidence_root,
            environ=environ,
            run=run,
            python_executable="python",
            session_id="contract-run",
            facade=LoggingFacade(sinks=[sink]),
        )
    summary = json.loads(
        (evidence_root / "contract-run" / "summary.json").read_text(encoding="utf-8")
    )
    return captured.value, summary, sink, environ


@pytest.mark.parametrize(
    "env_name",
    [
        "BRIDLE_RUN_LIVE_API_TESTS",
        "BRIDLE_AGENT_PROVIDER",
        "BRIDLE_AGENT_MODEL",
        "BRIDLE_AGENT_API_KEY",
        "BRIDLE_AGENT_BASE_URL",
        "BRIDLE_AGENT_PROXY",
        "BRIDLE_OBSERVABILITY_MODE",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_HOST",
        "BRIDLE_LIVE_API_MAX_PROVIDER_CALLS",
        "BRIDLE_LIVE_API_MAX_OUTPUT_TOKENS",
        "BRIDLE_LIVE_API_MAX_TOTAL_TOKENS",
        "BRIDLE_LIVE_API_MAX_COST_USD",
        "BRIDLE_LIVE_API_MAX_WALL_SECONDS",
        "BRIDLE_B07_DOCKER_EVIDENCE_DIR",
        "BRIDLE_REVIEW_SOURCE_DIGEST",
        "BRIDLE_REVIEW_IMAGE_DIGEST",
        "GITHUB_SHA",
    ],
)
def test_gate_requires_every_explicit_precondition(tmp_path: Path, env_name: str) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    environ = _env(repo_root)
    del environ[env_name]

    with pytest.raises(gate.B08LiveGateError):
        gate.execute_gate(
            repo_root,
            repo_root / ".ai-dev-runtime" / "b08-live-api-gate",
            environ=environ,
            run=FakeRun(),
            python_executable="python",
            session_id="contract-run",
        )


@pytest.mark.parametrize(
    ("env_name", "value", "error_code"),
    [
        ("BRIDLE_RUN_LIVE_API_TESTS", "true", "b08_live_opt_in_required"),
        ("BRIDLE_AGENT_PROVIDER", "fake", "b08_real_provider_required"),
        ("BRIDLE_AGENT_MODEL", "deepseek-chat", "b08_real_model_required"),
        ("BRIDLE_AGENT_API_KEY", "sk-test-key", "b08_real_api_key_required"),
        ("BRIDLE_AGENT_BASE_URL", "http://127.0.0.1:11434/v1", "b08_remote_base_url_required"),
        ("BRIDLE_AGENT_BASE_URL", "https://gateway.example.com/v1", "b08_remote_base_url_required"),
        ("BRIDLE_AGENT_PROXY", "http://127.0.0.1:9999", "b08_proxy_required"),
        ("LANGFUSE_HOST", "https://cloud.langfuse.com", "b08_local_langfuse_required"),
        ("BRIDLE_LIVE_API_MAX_PROVIDER_CALLS", "0", "b08_budget_invalid"),
        ("BRIDLE_LIVE_API_MAX_OUTPUT_TOKENS", "2048", "b08_budget_invalid"),
        ("BRIDLE_LIVE_API_MAX_TOTAL_TOKENS", "100000", "b08_budget_invalid"),
        ("BRIDLE_LIVE_API_MAX_COST_USD", "1", "b08_budget_invalid"),
        ("BRIDLE_LIVE_API_MAX_WALL_SECONDS", "9999", "b08_budget_invalid"),
    ],
)
def test_gate_rejects_unsafe_or_unbounded_configuration(
    tmp_path: Path,
    env_name: str,
    value: str,
    error_code: str,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    environ = _env(repo_root)
    environ[env_name] = value
    with pytest.raises(gate.B08LiveGateError, match=error_code):
        gate.execute_gate(
            repo_root,
            repo_root / ".ai-dev-runtime" / "b08-live-api-gate",
            environ=environ,
            run=FakeRun(),
            python_executable="python",
            session_id="contract-run",
        )


def test_gate_rejects_evidence_outside_workspace_runtime(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    environ = _env(repo_root)
    with pytest.raises(gate.B08LiveGateError, match="b08_evidence_path_outside_runtime"):
        gate.execute_gate(
            repo_root,
            tmp_path / "outside",
            environ=environ,
            run=FakeRun(),
            python_executable="python",
            session_id="contract-run",
        )


def test_gate_revalidates_b07_linux_receipt_before_live_tests(tmp_path: Path) -> None:
    fake_run = FakeRun(docker_exit=1)
    with pytest.raises(gate.B08LiveGateError, match="b08_container_receipt_invalid"):
        _execute(tmp_path, run=fake_run)
    assert len(fake_run.calls) == 1
    assert any(value.endswith("run_docker_gate.py") for value in fake_run.calls[0][0])


@pytest.mark.parametrize("platform", [None, "win32"])
def test_gate_requires_explicit_linux_b07_receipt(
    tmp_path: Path,
    platform: str | None,
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    environ = _env(repo_root)
    summary_path = Path(environ["BRIDLE_B07_DOCKER_EVIDENCE_DIR"]) / "session-summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if platform is None:
        summary.pop("platform")
    else:
        summary["platform"] = platform
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    fake_run = FakeRun()

    with pytest.raises(gate.B08LiveGateError, match="b08_container_receipt_invalid"):
        gate.execute_gate(
            repo_root,
            repo_root / ".ai-dev-runtime" / "b08-live-api-gate",
            environ=environ,
            run=fake_run,
            python_executable="python",
            session_id="contract-run",
        )
    assert fake_run.calls == []


def test_gate_fails_on_nonzero_tests_all_skip_and_missing_evidence(tmp_path: Path) -> None:
    with pytest.raises(gate.B08LiveGateError, match="b08_live_tests_failed"):
        _execute(tmp_path / "nonzero", run=FakeRun(pytest_exit=1))
    with pytest.raises(gate.B08LiveGateError, match="b08_live_tests_all_skipped"):
        _execute(tmp_path / "skipped", run=FakeRun(all_skipped=True))
    with pytest.raises(gate.B08LiveGateError, match="b08_live_evidence_missing"):
        _execute(tmp_path / "missing", run=FakeRun(write_evidence=False))


@pytest.mark.parametrize(
    "layer",
    ["transport", "provider", "tool", "runtime", "observability", "container"],
)
def test_failed_live_run_writes_redacted_layer_summary(
    tmp_path: Path,
    layer: str,
) -> None:
    error, summary, sink, environ = _execute_failure(
        tmp_path,
        run=FakeRun(pytest_exit=1, failure_layer=layer),
    )

    assert error.error_code == "b08_live_tests_failed"
    assert f"layer={layer}" in error.detail
    assert summary["status"] == "failed"
    assert summary["failure"] == {
        "layer": layer,
        "error_code": "provider_contract_failure",
    }
    serialized = json.dumps(summary, sort_keys=True)
    assert environ["BRIDLE_AGENT_API_KEY"] not in serialized
    assert environ["LANGFUSE_SECRET_KEY"] not in serialized
    evidence_events = [
        event
        for event in sink.events
        if event.action == "b08_live_api_evidence" and event.status == "failed"
    ]
    assert len(evidence_events) == 1
    assert evidence_events[0].phase == layer


@pytest.mark.parametrize(
    ("run", "expected_error_code"),
    [
        (FakeRun(pytest_exit=1, write_evidence=False), "live_failure_evidence_missing"),
        (FakeRun(pytest_exit=1), "live_failure_evidence_invalid"),
        (
            FakeRun(pytest_exit=1, failure_layer="evidence"),
            "live_failure_evidence_invalid",
        ),
        (
            FakeRun(
                pytest_exit=1,
                failure_layer="provider",
                evidence_mutator=lambda payload: payload["failure"].update(
                    {"messages": ["secret conversation"]}
                ),
            ),
            "live_failure_evidence_invalid",
        ),
    ],
)
def test_failed_live_run_falls_back_to_safe_runtime_summary(
    tmp_path: Path,
    run: FakeRun,
    expected_error_code: str,
) -> None:
    error, summary, _sink, _environ = _execute_failure(tmp_path, run=run)

    assert error.error_code == "b08_live_tests_failed"
    assert summary["failure"] == {
        "layer": "runtime",
        "error_code": expected_error_code,
    }
    assert "secret conversation" not in json.dumps(summary, sort_keys=True)


def test_live_subprocess_timeout_writes_runtime_failure_summary(tmp_path: Path) -> None:
    timeout = subprocess.TimeoutExpired(cmd=["python", "-m", "pytest"], timeout=180)
    error, summary, _sink, _environ = _execute_failure(
        tmp_path,
        run=FakeRun(pytest_exception=timeout),
    )

    assert error.error_code == "b08_live_tests_failed"
    assert summary["failure"] == {
        "layer": "runtime",
        "error_code": "live_test_timeout",
    }


def test_live_subprocess_launch_failure_writes_runtime_summary(tmp_path: Path) -> None:
    error, summary, _sink, _environ = _execute_failure(
        tmp_path,
        run=FakeRun(pytest_exception=OSError("cannot launch test process")),
    )

    assert error.error_code == "b08_live_tests_failed"
    assert summary["failure"] == {
        "layer": "runtime",
        "error_code": "live_test_launch_failed",
    }


def test_first_valid_live_failure_evidence_is_not_overwritten(tmp_path: Path) -> None:
    evidence_path = tmp_path / "live-evidence.json"
    live_chain._write_failure_evidence(
        evidence_path,
        provider="deepseek",
        model="deepseek-v4-flash",
        layer="transport",
        exc=RuntimeError("provider_connection_error"),
    )
    live_chain._write_failure_evidence(
        evidence_path,
        provider="deepseek",
        model="deepseek-v4-flash",
        layer="runtime",
        exc=AssertionError("dependent ordinary reply did not complete"),
    )

    payload = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert payload["failure"] == {
        "layer": "transport",
        "error_code": "provider_connection_error",
    }


def test_gate_requires_exact_live_testcase_identities(tmp_path: Path) -> None:
    with pytest.raises(gate.B08LiveGateError, match="b08_live_tests_missing"):
        _execute(tmp_path, run=FakeRun(wrong_testcase_identity=True))


def test_gate_targets_only_two_explicit_live_cases() -> None:
    assert gate._LIVE_TESTS == (
        "backend/tests/live/test_controlled_real_api_chain.py::"
        "test_controlled_real_deepseek_ordinary_reply",
        "backend/tests/live/test_controlled_real_api_chain.py::"
        "test_controlled_real_deepseek_parent_child_chain",
    )


@pytest.mark.asyncio
async def test_live_http_clients_share_one_hard_budget_ledger() -> None:
    ledger = live_chain._LiveRunLedger(
        max_provider_calls=2,
        max_output_tokens=32,
        max_total_tokens=20,
    )
    first_transport = _LedgerHttpClient(
        [
            httpx.Response(
                200,
                headers={"x-request-id": "ordinary-request"},
                json={
                    "usage": {
                        "prompt_tokens": 4,
                        "completion_tokens": 2,
                        "total_tokens": 6,
                    }
                },
            )
        ]
    )
    second_transport = _LedgerHttpClient(
        [
            httpx.Response(
                200,
                headers={"x-request-id": "child-request"},
                json={
                    "usage": {
                        "prompt_tokens": 5,
                        "completion_tokens": 3,
                        "total_tokens": 8,
                    }
                },
            )
        ]
    )
    first = live_chain._BudgetedHttpClient(first_transport, ledger=ledger)
    second = live_chain._BudgetedHttpClient(second_transport, ledger=ledger)
    request = {
        "url": "https://api.deepseek.com/chat/completions",
        "content": b'{"model":"deepseek-v4-flash"}',
        "headers": {},
        "timeout": httpx.Timeout(1.0),
    }

    await first.post(**request)
    await second.post(**request)

    assert ledger.provider_calls == 2
    assert ledger.prompt_tokens == 9
    assert ledger.completion_tokens == 5
    assert ledger.total_tokens == 14
    assert ledger.request_ids == ["ordinary-request", "child-request"]
    assert first_transport.bodies[0]["max_tokens"] == 20
    assert second_transport.bodies[0]["max_tokens"] == 14
    with pytest.raises(RuntimeError, match="b08_live_provider_call_budget_exhausted"):
        await first.post(**request)


@pytest.mark.parametrize("category", ["transport", "provider", "tool", "runtime", "observability", "container"])
def test_gate_requires_each_completed_evidence_category(tmp_path: Path, category: str) -> None:
    def mutate(payload: dict[str, Any]) -> None:
        payload["categories"].pop(category)

    with pytest.raises(gate.B08LiveGateError, match="b08_live_evidence_invalid"):
        _execute(tmp_path, run=FakeRun(evidence_mutator=mutate))


def test_gate_rejects_budget_overrun_and_sensitive_evidence(tmp_path: Path) -> None:
    def overrun(payload: dict[str, Any]) -> None:
        payload["budget"]["actual_total_tokens"] = 4097

    with pytest.raises(gate.B08LiveGateError, match="b08_live_budget_exceeded"):
        _execute(tmp_path / "budget", run=FakeRun(evidence_mutator=overrun))

    secret = "conversation must never be persisted"

    def leak(payload: dict[str, Any]) -> None:
        payload["categories"]["provider"]["messages"] = [secret]

    with pytest.raises(gate.B08LiveGateError, match="b08_live_evidence_sensitive"):
        _execute(tmp_path / "secret", run=FakeRun(evidence_mutator=leak))


@pytest.mark.parametrize(
    ("field", "value", "error_code"),
    [
        ("completion_tokens", 257, "b08_live_budget_exceeded"),
        ("total_tokens", 731, "b08_live_evidence_invalid"),
        ("actual_wall_seconds", 181, "b08_live_budget_exceeded"),
    ],
)
def test_gate_rejects_output_usage_or_wall_budget_drift(
    tmp_path: Path,
    field: str,
    value: int,
    error_code: str,
) -> None:
    def mutate(payload: dict[str, Any]) -> None:
        if field == "actual_wall_seconds":
            payload["budget"][field] = value
        elif field == "completion_tokens":
            payload["categories"]["transport"]["usage"][field] = value
            total = payload["categories"]["transport"]["usage"]["prompt_tokens"] + value
            payload["categories"]["transport"]["usage"]["total_tokens"] = total
            payload["budget"]["actual_total_tokens"] = total
        else:
            payload["categories"]["transport"]["usage"][field] = value

    with pytest.raises(gate.B08LiveGateError, match=error_code):
        _execute(tmp_path, run=FakeRun(evidence_mutator=mutate))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("duplicate_result_blocked", None),
        ("duplicate_result_blocked", False),
        ("duplicate_error_code", None),
        ("duplicate_error_code", "conflict"),
    ],
)
def test_gate_rejects_missing_or_false_duplicate_result_evidence(
    tmp_path: Path,
    field: str,
    value: object,
) -> None:
    def mutate(payload: dict[str, Any]) -> None:
        runtime = payload["categories"]["runtime"]
        if value is None:
            runtime.pop(field)
        else:
            runtime[field] = value

    with pytest.raises(gate.B08LiveGateError, match="b08_live_evidence_invalid"):
        _execute(tmp_path, run=FakeRun(evidence_mutator=mutate))


@pytest.mark.parametrize("value", [None, False])
def test_gate_requires_verified_ordinary_reply(tmp_path: Path, value: object) -> None:
    def mutate(payload: dict[str, Any]) -> None:
        provider = payload["categories"]["provider"]
        if value is None:
            provider.pop("ordinary_reply_verified")
        else:
            provider["ordinary_reply_verified"] = value

    with pytest.raises(gate.B08LiveGateError, match="b08_live_evidence_invalid"):
        _execute(tmp_path, run=FakeRun(evidence_mutator=mutate))


def test_live_case_uses_one_parent_runtime_child_mail_provider_chain() -> None:
    source = (
        REPO_ROOT / "backend" / "tests" / "live" / "test_controlled_real_api_chain.py"
    ).read_text(encoding="utf-8")

    assert "submit_turn_and_wait" in source
    assert '"dispatch_child_agent"' in source
    assert '"await_child_result"' in source
    assert "DeepSeekAgentProvider(" in source
    assert "get_child_attempt_result" in source
    assert "runtime_coordinator.deliver_child_result(" in source
    assert "with pytest.raises(ConflictError) as duplicate_conflict" in source
    assert "duplicate_conflict.value.api_error.code" in source
    assert "runtime_child_attempt_receipt_conflict" in source
    assert "provider_calls_before_duplicate" in source
    assert "durable_result_before_duplicate" in source
    assert "mail_rows_before_duplicate" in source
    assert "provider.generate(context)" not in source


def test_gate_writes_only_redacted_summary_and_complete_lifecycle_logs(tmp_path: Path) -> None:
    result, fake_run, sink = _execute(tmp_path)
    summary = json.loads(result.summary_path.read_text(encoding="utf-8"))
    serialized = json.dumps(summary, sort_keys=True)
    source_env = _env(tmp_path / "unused")

    assert summary["status"] == "passed"
    assert set(summary["categories"]) == {
        "transport",
        "provider",
        "tool",
        "runtime",
        "observability",
        "container",
    }
    assert summary["categories"]["transport"]["request_id"] == "req-contract"
    assert summary["categories"]["transport"]["usage"]["total_tokens"] == 732
    assert summary["categories"]["observability"]["trace_id"] == "trace-contract"
    for secret in (
        source_env["BRIDLE_AGENT_API_KEY"],
        source_env["LANGFUSE_PUBLIC_KEY"],
        source_env["LANGFUSE_SECRET_KEY"],
        "conversation must never be persisted",
    ):
        assert secret not in serialized

    pytest_call = next(call for call in fake_run.calls if "pytest" in call[0])
    pytest_argv, pytest_kwargs = pytest_call
    assert (
        "backend/tests/live/test_controlled_real_api_chain.py::"
        "test_controlled_real_deepseek_parent_child_chain"
    ) in pytest_argv
    assert (
        "backend/tests/live/test_controlled_real_api_chain.py::"
        "test_controlled_real_deepseek_ordinary_reply"
    ) in pytest_argv
    assert not any("test_real_child_provider" in value for value in pytest_argv)
    assert pytest_kwargs["env"]["BRIDLE_RUN_LIVE_API_TESTS"] == "1"
    assert pytest_kwargs["env"]["BRIDLE_AGENT_PROXY"] == PROXY

    lifecycle = [(event.action, event.status) for event in sink.events]
    serialized_events = json.dumps(
        [event.to_dict() for event in sink.events],
        sort_keys=True,
    )
    for secret in (
        source_env["BRIDLE_AGENT_API_KEY"],
        source_env["LANGFUSE_PUBLIC_KEY"],
        source_env["LANGFUSE_SECRET_KEY"],
    ):
        assert secret not in serialized_events
    assert lifecycle[0] == ("b08_live_api_gate", "started")
    assert ("b08_live_api_preflight", "completed") in lifecycle
    assert ("b08_live_api_container_receipt", "completed") in lifecycle
    assert ("b08_live_api_tests", "completed") in lifecycle
    assert ("b08_live_api_evidence", "completed") in lifecycle
    assert lifecycle[-1] == ("b08_live_api_gate", "completed")


def test_gate_failure_lifecycle_is_value_redacted(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    environ = _env(repo_root)
    api_key = environ["BRIDLE_AGENT_API_KEY"]
    langfuse_secret = environ["LANGFUSE_SECRET_KEY"]
    environ["BRIDLE_AGENT_PROXY"] = f"http://user:{api_key}@127.0.0.1:7890"
    sink = _RecordingSink()

    with pytest.raises(gate.B08LiveGateError, match="b08_proxy_required"):
        gate.execute_gate(
            repo_root,
            repo_root / ".ai-dev-runtime" / "b08-live-api-gate",
            environ=environ,
            run=FakeRun(),
            python_executable="python",
            session_id="contract-run",
            facade=LoggingFacade(sinks=[sink]),
        )

    assert [(event.action, event.status) for event in sink.events] == [
        ("b08_live_api_gate", "started"),
        ("b08_live_api_gate", "failed"),
    ]
    serialized = json.dumps([event.to_dict() for event in sink.events], sort_keys=True)
    assert api_key not in serialized
    assert langfuse_secret not in serialized
