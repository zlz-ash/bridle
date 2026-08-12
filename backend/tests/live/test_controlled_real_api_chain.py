"""Opt-in paid DeepSeek ordinary-response and Parent/Child probes.

The dedicated B08 wrapper is the only supported entry point. Collection is safe
by default: without its exact opt-in flag this module contains two skipped tests.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from bridle.agent.providers.deepseek_agent_provider import DeepSeekAgentProvider
from bridle.agent.providers.openai_client import HttpOpenAICompatibleClient
from bridle.agent.runtime.mailbox import AgentAddress
from bridle.agent.runtime.schemas import AgentProposalSchema, PlanningProposalSchema
from bridle.agent.tools.registry import AgentToolRegistry
from bridle.api.errors import ConflictError
from bridle.features.project_map.store import ProjectPlanStore
from bridle.logging.facade import get_logging_facade
from tests.helpers.app_factory import create_test_app
from tests.helpers.gateway import gateway_for_client, submit_turn_and_wait

pytestmark = pytest.mark.skipif(
    os.getenv("BRIDLE_RUN_LIVE_API_TESTS") != "1",
    reason="paid live API tests require the dedicated fail-closed B08 wrapper",
)

_EVIDENCE_SCHEMA = "bridle.live_api_evidence/v1"
_COST_CEILING_USD_PER_MILLION_TOKENS = Decimal("4")


@dataclass
class _LiveRunLedger:
    """Aggregate both paid live cases under one hard process-local budget."""

    max_provider_calls: int
    max_output_tokens: int
    max_total_tokens: int
    started_at: float = field(default_factory=time.monotonic)
    provider_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    request_ids: list[str] = field(default_factory=list)
    ordinary_reply_verified: bool = False
    failure_layer: str = "provider"

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class _BudgetedHttpClient:
    """Inject the output-token cap and retain only safe request accounting."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        ledger: _LiveRunLedger,
    ) -> None:
        self._client = client
        self._ledger = ledger

    @property
    def provider_calls(self) -> int:
        return self._ledger.provider_calls

    @property
    def prompt_tokens(self) -> int:
        return self._ledger.prompt_tokens

    @property
    def completion_tokens(self) -> int:
        return self._ledger.completion_tokens

    @property
    def request_ids(self) -> list[str]:
        return self._ledger.request_ids

    @property
    def total_tokens(self) -> int:
        return self._ledger.total_tokens

    async def post(
        self,
        url: str,
        *,
        content: bytes,
        headers: dict[str, str],
        timeout: httpx.Timeout,
    ) -> httpx.Response:
        self._ledger.failure_layer = "provider"
        remaining_output = (
            self._ledger.max_output_tokens - self._ledger.completion_tokens
        )
        remaining_total = self._ledger.max_total_tokens - self._ledger.total_tokens
        if remaining_output <= 0:
            raise RuntimeError("b08_live_output_token_budget_exhausted")
        if remaining_total <= 0:
            raise RuntimeError("b08_live_total_token_budget_exhausted")
        if self._ledger.provider_calls >= self._ledger.max_provider_calls:
            raise RuntimeError("b08_live_provider_call_budget_exhausted")
        body = json.loads(content.decode("utf-8"))
        body["max_tokens"] = min(remaining_output, remaining_total)
        self._ledger.provider_calls += 1
        self._ledger.failure_layer = "transport"
        try:
            response = await self._client.post(
                url,
                content=json.dumps(body, separators=(",", ":")).encode("utf-8"),
                headers=headers,
                timeout=timeout,
            )
        except BaseException:
            self._ledger.failure_layer = "transport"
            raise
        else:
            self._ledger.failure_layer = "provider"
        try:
            response_payload = response.json()
        except ValueError as exc:
            if response.is_success:
                raise RuntimeError("b08_live_provider_usage_invalid") from exc
            response_payload = {}
        request_id = str(
            response.headers.get("x-request-id")
            or (
                response_payload.get("id")
                if isinstance(response_payload, dict)
                else ""
            )
            or ""
        ).strip()
        if request_id:
            self._ledger.request_ids.append(request_id)
        if not response.is_success:
            return response
        if not isinstance(response_payload, dict):
            raise RuntimeError("b08_live_provider_usage_invalid")
        usage = response_payload.get("usage")
        if not isinstance(usage, dict):
            raise RuntimeError("b08_live_provider_usage_invalid")
        usage_values: dict[str, int] = {}
        for field_name in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise RuntimeError("b08_live_provider_usage_invalid")
            usage_values[field_name] = value
        prompt_tokens = usage_values["prompt_tokens"]
        completion_tokens = usage_values["completion_tokens"]
        if prompt_tokens + completion_tokens != usage_values["total_tokens"]:
            raise RuntimeError("b08_live_provider_usage_invalid")
        self._ledger.prompt_tokens += prompt_tokens
        self._ledger.completion_tokens += completion_tokens
        if self._ledger.completion_tokens > self._ledger.max_output_tokens:
            raise RuntimeError("b08_live_output_token_budget_exhausted")
        if self.total_tokens > self._ledger.max_total_tokens:
            raise RuntimeError("b08_live_total_token_budget_exhausted")
        return response


def _positive_int(name: str) -> int:
    value = int(os.environ[name])
    if value <= 0:
        raise RuntimeError(f"b08_live_budget_invalid:{name}")
    return value


@pytest.fixture(scope="module")
def live_run_ledger() -> _LiveRunLedger:
    return _LiveRunLedger(
        max_provider_calls=_positive_int("BRIDLE_LIVE_API_MAX_PROVIDER_CALLS"),
        max_output_tokens=_positive_int("BRIDLE_LIVE_API_MAX_OUTPUT_TOKENS"),
        max_total_tokens=_positive_int("BRIDLE_LIVE_API_MAX_TOTAL_TOKENS"),
    )


async def _execute_completed(
    registry: AgentToolRegistry,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    tool_call_id: str,
) -> dict[str, Any]:
    result = await registry.execute(tool_name, arguments, tool_call_id=tool_call_id)
    assert result.get("status") == "completed", result
    return result


async def _open_ready_session(client: AsyncClient, root: Path) -> tuple[dict, dict]:
    source = root / "src" / "b08_probe.py"
    source.parent.mkdir(parents=True)
    source.write_text("READY = True\n", encoding="utf-8")
    opened = await client.post("/api/v1/projects/open", json={"path": str(root)})
    assert opened.status_code == 200, opened.text
    project = opened.json()
    store = ProjectPlanStore(root, project_id=project["id"])
    store.rescan()
    store.run_semantic_scan()
    assert store.readiness()["scan_status"] == "ready"
    created = await client.post(
        "/api/v1/sessions",
        json={"project_id": project["id"], "title": "B08 live Parent Child"},
    )
    assert created.status_code == 201, created.text
    return project, created.json()


@dataclass
class _LiveFlowState:
    node_id: str = "b08-live-sidecar"
    parent_turn_id: str = ""
    trace_id: str = ""
    dispatch_result: dict[str, Any] | None = None
    await_result: dict[str, Any] | None = None
    child_provider_creates: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


class _LiveParentProvider:
    name = "b08-live-parent-runtime-driver"

    def __init__(self, registry: AgentToolRegistry, state: _LiveFlowState) -> None:
        self._registry = registry
        self._state = state

    async def generate(self, context: Any) -> AgentProposalSchema:
        sandbox = context.tool_capabilities["sandbox"]
        self._state.parent_turn_id = str(sandbox["provider_invocation_id"])
        self._state.trace_id = str(sandbox["trace_id"])
        await _execute_completed(
            self._registry,
            "patch_plan_nodes",
            {
                "add_nodes": [
                    {
                        "id": self._state.node_id,
                        "title": "B08 controlled real DeepSeek Child",
                        "goal": (
                            "Call read_project_map exactly once with layer plan and mode overview. "
                            "After the tool result, return a completed sidecar proposal "
                            "with empty findings and evidence_refs."
                        ),
                        "node_type": "research",
                        "files": [],
                        "tests": [],
                    }
                ]
            },
            tool_call_id="b08-parent-create-child-node",
        )
        self._state.dispatch_result = await _execute_completed(
            self._registry,
            "dispatch_child_agent",
            {"node_id": self._state.node_id, "target_role": "sidecar"},
            tool_call_id="b08-parent-dispatch-child",
        )
        attempt_id = str(self._state.dispatch_result["attempt_id"])
        self._state.await_result = await _execute_completed(
            self._registry,
            "await_child_result",
            {"attempt_id": attempt_id},
            tool_call_id="b08-parent-await-child",
        )
        return PlanningProposalSchema(
            role="planning",
            terminal_status="completed",
            reason="",
            summary="b08-live-parent-child-completed",
            orchestration_summary="one real DeepSeek Child was dispatched and returned",
            child_attempt_ids=[attempt_id],
        )


class _LiveProviderFactory:
    def __init__(
        self,
        *,
        transport: HttpOpenAICompatibleClient,
        model: str,
        max_wall_seconds: int,
        run_id: str,
        state: _LiveFlowState,
        ledger: _LiveRunLedger,
    ) -> None:
        self._transport = transport
        self._model = model
        self._max_wall_seconds = max_wall_seconds
        self._run_id = run_id
        self._state = state
        self._ledger = ledger

    def create(self, context: Any = None, **kwargs: Any) -> Any:
        assert context is not None
        registry = kwargs.get("tool_registry")
        assert isinstance(registry, AgentToolRegistry)
        if context.role == "planning":
            return _LiveParentProvider(registry, self._state)
        assert context.role == "sidecar"
        self._ledger.failure_layer = "provider"
        self._state.child_provider_creates += 1
        original_read = registry._runtime_handlers["read_project_map"]

        async def observed_read(arguments: dict[str, Any]) -> dict[str, Any]:
            self._state.tool_calls.append(dict(arguments))
            self._ledger.failure_layer = "tool"
            result = await original_read(arguments)
            self._ledger.failure_layer = "provider"
            return result

        registry._runtime_handlers["read_project_map"] = observed_read
        return DeepSeekAgentProvider(
            client=self._transport,
            model=self._model,
            max_wall_seconds=float(self._max_wall_seconds),
            registry=registry,
            timeout_seconds=float(self._max_wall_seconds),
            run_id=self._run_id,
            node_id=str(context.node["id"]),
        )


def _atomic_write_evidence(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _failure_error_code(exc: BaseException) -> str:
    for candidate in (
        getattr(exc, "error_code", None),
        getattr(getattr(exc, "api_error", None), "code", None),
        str(exc) if isinstance(exc, RuntimeError) else None,
    ):
        if isinstance(candidate, str) and re.fullmatch(
            r"[a-z][a-z0-9_.-]{0,127}", candidate
        ):
            return candidate
    normalized_type = re.sub(
        r"(?<!^)(?=[A-Z])",
        "_",
        type(exc).__name__,
    ).casefold()
    return normalized_type[:128]


def _write_failure_evidence(
    path: Path,
    *,
    provider: str,
    model: str,
    layer: str,
    exc: BaseException,
) -> None:
    allowed_layers = {
        "transport",
        "provider",
        "tool",
        "runtime",
        "observability",
        "container",
    }
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            existing = None
        if isinstance(existing, dict):
            existing_failure = existing.get("failure")
            if (
                set(existing) == {
                    "schema",
                    "complete",
                    "status",
                    "provider",
                    "model",
                    "failure",
                }
                and existing.get("schema") == _EVIDENCE_SCHEMA
                and existing.get("complete") is False
                and existing.get("status") == "failed"
                and existing.get("provider") == provider
                and existing.get("model") == model
                and isinstance(existing_failure, dict)
                and set(existing_failure) == {"layer", "error_code"}
                and existing_failure.get("layer") in allowed_layers
                and isinstance(existing_failure.get("error_code"), str)
                and re.fullmatch(
                    r"[a-z][a-z0-9_.-]{0,127}",
                    existing_failure["error_code"],
                )
            ):
                return
    if layer not in allowed_layers:
        layer = "runtime"
    _atomic_write_evidence(
        path,
        {
            "schema": _EVIDENCE_SCHEMA,
            "complete": False,
            "status": "failed",
            "provider": provider,
            "model": model,
            "failure": {
                "layer": layer,
                "error_code": _failure_error_code(exc),
            },
        },
    )


@pytest.mark.asyncio
async def test_controlled_real_deepseek_ordinary_reply(
    live_run_ledger: _LiveRunLedger,
) -> None:
    """Verify one ordinary DeepSeek response under the shared paid budget."""
    run_id = os.environ["BRIDLE_LIVE_API_RUN_ID"]
    evidence_path = Path(os.environ["BRIDLE_LIVE_API_EVIDENCE_FILE"])
    provider_name = os.environ["BRIDLE_AGENT_PROVIDER"]
    model = os.environ["BRIDLE_AGENT_MODEL"]
    max_wall_seconds = _positive_int("BRIDLE_LIVE_API_MAX_WALL_SECONDS")
    calls_before = live_run_ledger.provider_calls
    tokens_before = live_run_ledger.total_tokens
    request_ids_before = len(live_run_ledger.request_ids)
    live_run_ledger.failure_layer = "provider"
    logger = get_logging_facade()
    logger.info_event(
        "b08_live_ordinary_reply",
        "started",
        run_id=run_id,
        provider=provider_name,
        model=model,
        phase="provider",
    )
    try:
        async with httpx.AsyncClient(
            proxy=os.environ["BRIDLE_AGENT_PROXY"],
            trust_env=False,
            timeout=float(max_wall_seconds),
        ) as raw_client:
            budgeted_client = _BudgetedHttpClient(
                raw_client,
                ledger=live_run_ledger,
            )
            provider_transport = HttpOpenAICompatibleClient(
                api_key=os.environ["BRIDLE_AGENT_API_KEY"],
                base_url=os.environ["BRIDLE_AGENT_BASE_URL"].rstrip("/"),
                http_client=budgeted_client,
            )
            response = await provider_transport.chat_completion(
                messages=[
                    {
                        "role": "user",
                        "content": "Reply with one short acknowledgement and do not call tools.",
                    }
                ],
                model=model,
                tools=None,
                timeout_seconds=float(max_wall_seconds),
            )
        choices = response.get("choices") or []
        assert len(choices) == 1
        message = choices[0].get("message") or {}
        assert str(message.get("content") or "").strip()
        assert not message.get("tool_calls")
        assert live_run_ledger.provider_calls > calls_before
        assert live_run_ledger.total_tokens > tokens_before
        assert len(live_run_ledger.request_ids) > request_ids_before
        live_run_ledger.ordinary_reply_verified = True
        logger.info_event(
            "b08_live_ordinary_reply",
            "completed",
            run_id=run_id,
            provider=provider_name,
            model=model,
            phase="provider",
            detail={
                "provider_calls": live_run_ledger.provider_calls - calls_before,
                "total_tokens": live_run_ledger.total_tokens - tokens_before,
            },
        )
    except Exception as exc:
        _write_failure_evidence(
            evidence_path,
            provider=provider_name,
            model=model,
            layer=live_run_ledger.failure_layer,
            exc=exc,
        )
        logger.error_event(
            "b08_live_ordinary_reply",
            "failed",
            run_id=run_id,
            provider=provider_name,
            model=model,
            phase=live_run_ledger.failure_layer,
            error_code=type(exc).__name__,
        )
        raise


@pytest.mark.asyncio
async def test_controlled_real_deepseek_parent_child_chain(
    db: Any,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_run_ledger: _LiveRunLedger,
) -> None:
    """Exercise one real DeepSeek Child through the production Parent runtime."""
    started = live_run_ledger.started_at
    live_environment = {
        name: os.environ[name]
        for name in (
            "BRIDLE_AGENT_PROVIDER",
            "BRIDLE_AGENT_MODEL",
            "BRIDLE_AGENT_API_KEY",
            "BRIDLE_AGENT_BASE_URL",
            "BRIDLE_AGENT_PROXY",
            "BRIDLE_OBSERVABILITY_MODE",
            "BRIDLE_OBSERVABILITY_OUTBOX_PATH",
            "LANGFUSE_PUBLIC_KEY",
            "LANGFUSE_SECRET_KEY",
            "LANGFUSE_HOST",
        )
    }
    run_id = os.environ["BRIDLE_LIVE_API_RUN_ID"]
    evidence_path = Path(os.environ["BRIDLE_LIVE_API_EVIDENCE_FILE"])
    provider_name = os.environ["BRIDLE_AGENT_PROVIDER"]
    model = os.environ["BRIDLE_AGENT_MODEL"]
    api_key = os.environ["BRIDLE_AGENT_API_KEY"]
    base_url = os.environ["BRIDLE_AGENT_BASE_URL"].rstrip("/")
    proxy = os.environ["BRIDLE_AGENT_PROXY"]
    max_provider_calls = _positive_int("BRIDLE_LIVE_API_MAX_PROVIDER_CALLS")
    max_output_tokens = _positive_int("BRIDLE_LIVE_API_MAX_OUTPUT_TOKENS")
    max_total_tokens = _positive_int("BRIDLE_LIVE_API_MAX_TOTAL_TOKENS")
    max_wall_seconds = _positive_int("BRIDLE_LIVE_API_MAX_WALL_SECONDS")
    max_cost_usd = Decimal(os.environ["BRIDLE_LIVE_API_MAX_COST_USD"])
    assert live_run_ledger.max_provider_calls == max_provider_calls
    assert live_run_ledger.max_output_tokens == max_output_tokens
    assert live_run_ledger.max_total_tokens == max_total_tokens
    live_run_ledger.failure_layer = "runtime"
    logger = get_logging_facade()
    logger.info_event(
        "b08_live_parent_child_chain",
        "started",
        run_id=run_id,
        provider=provider_name,
        model=model,
        phase="local_observability_preflight",
    )

    try:
        assert live_run_ledger.ordinary_reply_verified is True
        app = await create_test_app(monkeypatch, test_workspace, db=db)
        for name, value in live_environment.items():
            monkeypatch.setenv(name, value)
        runtime_transport = ASGITransport(app=app)
        project_root = test_workspace / "b08-live-project"
        project_root.mkdir()
        async with app.router.lifespan_context(app), AsyncClient(
            transport=runtime_transport,
            base_url="http://test",
        ) as runtime_client:
            project, session = await _open_ready_session(runtime_client, project_root)
            observability = app.state.observability
            live_run_ledger.failure_layer = "observability"
            preflight_trace = observability.start_trace(
                "b08.live.local_observability_preflight",
                trace_id=f"preflight-{uuid4().hex}",
            )
            observability.record_event("b08.live.local_observability_ready")
            preflight_trace.end(status="completed")
            observability.flush(fail_closed=True)
            preflight_count = observability.local_observation_count(
                preflight_trace.trace_id
            )
            preflight_verification = observability.verify_trace(
                preflight_trace.trace_id,
                expected_observations=preflight_count,
                timeout_seconds=10.0,
            )
            assert preflight_verification.verified is True
            live_run_ledger.failure_layer = "runtime"

            async with httpx.AsyncClient(
                proxy=proxy,
                trust_env=False,
                timeout=float(max_wall_seconds),
            ) as raw_client:
                budgeted_client = _BudgetedHttpClient(
                    raw_client,
                    ledger=live_run_ledger,
                )
                provider_transport = HttpOpenAICompatibleClient(
                    api_key=api_key,
                    base_url=base_url,
                    http_client=budgeted_client,
                )
                state = _LiveFlowState()
                provider_factory = _LiveProviderFactory(
                    transport=provider_transport,
                    model=model,
                    max_wall_seconds=max_wall_seconds,
                    run_id=run_id,
                    state=state,
                    ledger=live_run_ledger,
                )
                gateway = gateway_for_client(runtime_client)
                original_factory = gateway._provider_factory
                gateway._provider_factory = provider_factory
                try:
                    live_run_ledger.failure_layer = "runtime"
                    response = await submit_turn_and_wait(
                        runtime_client,
                        session["id"],
                        json={"content": "dispatch and await one real DeepSeek sidecar"},
                        timeout=float(max_wall_seconds),
                    )
                finally:
                    gateway._provider_factory = original_factory

            live_run_ledger.failure_layer = "runtime"
            assert response.status_code == 201, response.text
            assert response.json()["content"] == "b08-live-parent-child-completed"
            assert state.dispatch_result is not None
            assert state.await_result is not None
            attempt_id = str(state.dispatch_result["attempt_id"])
            assert state.await_result["attempt_id"] == attempt_id
            assert state.await_result["status"] == "completed"
            assert state.await_result["node_resolution"] == "applied"
            persisted_proposal = state.await_result["result"]["proposal"]
            assert persisted_proposal["role"] == "sidecar"
            assert persisted_proposal["terminal_status"] == "completed"
            assert state.child_provider_creates == 1
            assert len(state.tool_calls) == 1
            assert state.tool_calls[0].get("mode") == "overview"

            store = ProjectPlanStore(project_root, project_id=project["id"])
            attempt = store.get_child_attempt(attempt_id)
            durable_result = store.get_child_attempt_result(attempt_id)
            assert attempt["parent_turn_id"] == state.parent_turn_id
            assert attempt["owner_session_id"] == session["id"]
            assert attempt["status"] == "completed"
            assert attempt["provider_request_state"] == "finished"
            assert durable_result["result_message_id"] == f"child-result-{attempt_id}"
            assert durable_result["result_status"] == "completed"
            assert durable_result["node_resolution"] == "applied"

            provider_calls_before_duplicate = budgeted_client.provider_calls
            durable_result_before_duplicate = dict(durable_result)
            mail_database = project_root / ".bridle" / "mail.db"
            with closing(sqlite3.connect(mail_database)) as mail_connection:
                mail_rows_before_duplicate = int(
                    mail_connection.execute(
                        "SELECT COUNT(*) FROM mail_messages"
                    ).fetchone()[0]
                )
            _, runtime_coordinator = await gateway._components_for(db)

            async def duplicate_destroy() -> None:
                raise AssertionError("duplicate_result_must_not_destroy_runtime")

            with pytest.raises(ConflictError) as duplicate_conflict:
                await runtime_coordinator.deliver_child_result(
                    attempt_id=attempt_id,
                    result_message_id=f"child-result-conflict-{attempt_id}",
                    source=AgentAddress(
                        project["id"],
                        f"child-{attempt_id}",
                        int(attempt["generation"]),
                    ),
                    target=AgentAddress(
                        project["id"],
                        f"session-{session['id']}",
                        1,
                    ),
                    payload={"attempt_id": attempt_id, "status": "completed"},
                    destroy=duplicate_destroy,
                    destroy_required=False,
                    trace_id=state.trace_id,
                )
            duplicate_error_code = duplicate_conflict.value.api_error.code
            assert duplicate_error_code == "runtime_child_attempt_receipt_conflict"
            assert budgeted_client.provider_calls == provider_calls_before_duplicate
            assert store.get_child_attempt_result(attempt_id) == durable_result_before_duplicate
            with closing(sqlite3.connect(mail_database)) as mail_connection:
                assert int(
                    mail_connection.execute(
                        "SELECT COUNT(*) FROM mail_messages"
                    ).fetchone()[0]
                ) == mail_rows_before_duplicate

            live_run_ledger.failure_layer = "observability"
            observability.flush(fail_closed=True)
            observation_count = observability.local_observation_count(state.trace_id)
            assert observation_count > 0
            verification = observability.verify_trace(
                state.trace_id,
                expected_observations=observation_count,
                timeout_seconds=10.0,
            )
            assert verification.verified is True
            live_run_ledger.failure_layer = "runtime"
            closed = await runtime_client.post(f"/api/v1/sessions/{session['id']}/close")
            assert closed.status_code == 200, closed.text

        live_run_ledger.failure_layer = "provider"
        assert budgeted_client.provider_calls > 0
        assert len(budgeted_client.request_ids) == budgeted_client.provider_calls
        assert budgeted_client.total_tokens > 0
        estimated_cost_usd = (
            Decimal(budgeted_client.total_tokens)
            * _COST_CEILING_USD_PER_MILLION_TOKENS
            / Decimal(1_000_000)
        )
        assert estimated_cost_usd <= max_cost_usd
        actual_wall_seconds = time.monotonic() - started
        assert actual_wall_seconds <= max_wall_seconds
        live_run_ledger.failure_layer = "container"
        docker_summary = json.loads(
            (
                Path(os.environ["BRIDLE_B07_DOCKER_EVIDENCE_DIR"])
                / "session-summary.json"
            ).read_text(encoding="utf-8")
        )
        assert docker_summary["platform"] == "linux"
        live_run_ledger.failure_layer = "runtime"
        evidence = {
            "schema": _EVIDENCE_SCHEMA,
            "complete": True,
            "status": "passed",
            "provider": provider_name,
            "model": model,
            "budget": {
                "max_provider_calls": max_provider_calls,
                "max_output_tokens": max_output_tokens,
                "max_total_tokens": max_total_tokens,
                "max_cost_usd": float(max_cost_usd),
                "max_wall_seconds": max_wall_seconds,
                "actual_provider_calls": budgeted_client.provider_calls,
                "actual_total_tokens": budgeted_client.total_tokens,
                "estimated_cost_usd": float(estimated_cost_usd),
                "actual_wall_seconds": actual_wall_seconds,
            },
            "categories": {
                "transport": {
                    "status": "passed",
                    "request_id": budgeted_client.request_ids[-1],
                    "usage": {
                        "prompt_tokens": budgeted_client.prompt_tokens,
                        "completion_tokens": budgeted_client.completion_tokens,
                        "total_tokens": budgeted_client.total_tokens,
                    },
                },
                "provider": {
                    "status": "passed",
                    "provider": provider_name,
                    "model": model,
                    "ordinary_reply_verified": live_run_ledger.ordinary_reply_verified,
                },
                "tool": {
                    "status": "passed",
                    "tool_name": "read_project_map",
                    "call_count": len(state.tool_calls),
                },
                "runtime": {
                    "status": "passed",
                    "parent_turn_id": state.parent_turn_id,
                    "child_attempt_id": attempt_id,
                    "result_message_id": durable_result["result_message_id"],
                    "mail_status": "delivered",
                    "provider_request_state": attempt["provider_request_state"],
                    "node_resolution": durable_result["node_resolution"],
                    "child_provider": provider_name,
                    "trace_id": state.trace_id,
                    "terminal_status": persisted_proposal["terminal_status"],
                    "duplicate_result_blocked": True,
                    "duplicate_error_code": duplicate_error_code,
                },
                "observability": {
                    "status": "passed",
                    "trace_id": state.trace_id,
                    "observation_count": observation_count,
                },
                "container": {
                    "status": "passed",
                    "docker_session_id": docker_summary["session_id"],
                    "platform": docker_summary["platform"],
                    "source_digest": os.environ["BRIDLE_REVIEW_SOURCE_DIGEST"],
                    "image_digest": os.environ["BRIDLE_REVIEW_IMAGE_DIGEST"],
                    "github_sha": os.environ["GITHUB_SHA"],
                },
            },
        }
        _atomic_write_evidence(evidence_path, evidence)
        logger.info_event(
            "b08_live_parent_child_chain",
            "completed",
            run_id=run_id,
            trace_id=state.trace_id,
            provider=provider_name,
            model=model,
            phase="complete",
            detail={
                "provider_calls": budgeted_client.provider_calls,
                "total_tokens": budgeted_client.total_tokens,
                "tool_name": "read_project_map",
                "child_attempt_id": attempt_id,
                "result_message_id": durable_result["result_message_id"],
            },
        )
    except Exception as exc:
        _write_failure_evidence(
            evidence_path,
            provider=provider_name,
            model=model,
            layer=live_run_ledger.failure_layer,
            exc=exc,
        )
        logger.error_event(
            "b08_live_parent_child_chain",
            "failed",
            run_id=run_id,
            provider=provider_name,
            model=model,
            phase=live_run_ledger.failure_layer,
            error_code=type(exc).__name__,
        )
        raise
