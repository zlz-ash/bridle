"""Tests for DeepSeekAgentProvider with mock client."""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

import bridle.agent.providers.deepseek_agent_provider as deepseek_module
from bridle.agent.context.types import ToolDescriptor
from bridle.agent.providers.deepseek_agent_provider import (
    DeepSeekAgentProvider,
    DeepSeekProviderError,
    parse_proposal_content,
    preview_model_response,
    sanitize_model_response_text,
    summarize_chat_response_envelope,
)
from bridle.agent.runtime.schemas import AgentContext, AgentProposalSchema
from bridle.agent.safety.sandbox_policy import SandboxPolicy
from bridle.agent.tools.catalog import TOOL_DEFINITIONS_BY_NAME
from bridle.agent.tools.registry import AgentToolRegistry
from bridle.agent.tools.sandboxed_executor import SandboxedToolExecutor


def _ctx(test_workspace: Path, **overrides) -> AgentContext:
    snap = {
        "run_id": "run-ds",
        "node_id": "node-ds",
        "workspace_root": str(test_workspace),
        "allowed_files": ["src/a.py"],
        "allowed_test_commands": ["echo ok"],
    }
    base = {
        "role": "executing",
        "instruction": "Implement feature",
        "node": {"id": "n1", "goal": "g"},
        "allowed_files": ["src/a.py"],
        "tests": ["echo ok"],
        "metrics": {},
        "constraints": {},
        "review_checks": [],
        "expected_outputs": {},
        "accessible_context": {},
        "tool_capabilities": {"sandbox": snap},
    }
    base.update(overrides)
    return AgentContext(**base)


def _registry(test_workspace: Path) -> AgentToolRegistry:
    policy = SandboxPolicy.for_run(
        run_id="run-ds",
        node_id="node-ds",
        workspace_root=test_workspace,
        allowed_files=["src/a.py"],
        node_tests=["echo ok"],
    )
    (test_workspace / "src").mkdir(parents=True, exist_ok=True)
    (test_workspace / "src/a.py").write_text("x=1", encoding="utf-8")
    return AgentToolRegistry(SandboxedToolExecutor(policy))


def _completed_response(
    *,
    status: str = "completed",
    summary: str = "done",
    reason: str = "",
) -> dict:
    return {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": json.dumps({
                    "role": "planning",
                    "terminal_status": status,
                    "reason": reason,
                    "summary": summary,
                    "orchestration_summary": summary,
                    "child_attempt_ids": [],
                }),
            },
            "finish_reason": "stop",
        }],
        "usage": {},
    }


def _tool_call_response(index: int) -> dict:
    return {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": f"call-{index}",
                    "type": "function",
                    "function": {
                        "name": "report_blocked",
                        "arguments": json.dumps({"reason": f"round-{index}"}),
                    },
                }],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {},
    }


def _tool_calls_response(
    *calls: tuple[str, str, dict],
) -> dict:
    return {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": tool_call_id,
                        "type": "function",
                        "function": {
                            "name": tool_name,
                            "arguments": json.dumps(arguments),
                        },
                    }
                    for tool_call_id, tool_name, arguments in calls
                ],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {},
    }


class _ObservationRecorder:
    def __init__(self) -> None:
        self.generations: list[dict] = []

    def record_generation(self, **kwargs) -> None:
        self.generations.append({
            "name": kwargs["name"],
            "input_summary": copy.deepcopy(kwargs["input_summary"]),
            "output_summary": copy.deepcopy(kwargs["output_summary"]),
            "metadata": copy.deepcopy(kwargs.get("metadata") or {}),
        })


class TestParseProposalContent:
    def test_parses_raw_json(self) -> None:
        raw = json.dumps({
            "role": "planning",
            "terminal_status": "completed",
            "reason": "",
            "summary": "done",
            "orchestration_summary": "done",
            "child_attempt_ids": [],
        })
        p = parse_proposal_content(raw)
        assert p.summary == "done"

    def test_parses_fenced_json(self) -> None:
        raw = (
            '```json\n{"role":"mapping","terminal_status":"completed","reason":"",'
            '"summary":"s","annotations":[],"evidence_refs":[]}\n```'
        )
        p = parse_proposal_content(raw)
        assert p.summary == "s"


class TestDeepSeekAgentProvider:
    @pytest.mark.asyncio
    async def test_single_round_final_json(self, test_workspace: Path) -> None:
        proposal_json = json.dumps({
            "role": "executing",
            "terminal_status": "blocked",
            "reason": "test-only terminal",
            "summary": "DeepSeek proposal",
            "file_patches": [{"path": "src/a.py", "change_type": "modify", "diff": "d"}],
            "tests_to_run": [],
            "evidence_refs": [],
        })

        class Client:
            async def chat_completion(self, **kwargs):
                return {
                    "choices": [{
                        "message": {"role": "assistant", "content": proposal_json},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 2},
                }

        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=_registry(test_workspace),
        )
        result = await provider.generate(_ctx(test_workspace))
        assert result.summary == "DeepSeek proposal"

    @pytest.mark.asyncio
    async def test_multi_round_tool_call_then_proposal(self, test_workspace: Path) -> None:
        proposal_json = json.dumps({
            "role": "executing",
            "terminal_status": "blocked",
            "reason": "test-only completed call",
            "summary": "after tools",
            "file_patches": [],
            "tests_to_run": [],
            "evidence_refs": [],
        })
        calls = [
            {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "report_blocked",
                                "arguments": json.dumps({"reason": "test-only completed call"}),
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {},
            },
            {
                "choices": [{
                    "message": {"role": "assistant", "content": proposal_json},
                    "finish_reason": "stop",
                }],
                "usage": {},
            },
        ]

        class Client:
            def __init__(self) -> None:
                self.i = 0

            async def chat_completion(self, **kwargs):
                resp = calls[self.i]
                self.i += 1
                return resp

        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=_registry(test_workspace),
        )
        client = Client()
        provider = DeepSeekAgentProvider(
            client=client,
            model="deepseek-v4-flash",
            registry=_registry(test_workspace),
        )
        result = await provider.generate(_ctx(test_workspace))
        assert result.summary == "after tools"
        assert client.i == 2

    @pytest.mark.asyncio
    async def test_max_wall_seconds_exceeded(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        tool_resp = {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "c",
                        "type": "function",
                        "function": {
                            "name": "run_command",
                            "arguments": json.dumps({"path": "src/a.py"}),
                        },
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {},
        }
        clock = [100.0, 100.0, 102.0, 200.0]

        def fake_monotonic() -> float:
            if len(clock) > 1:
                return clock.pop(0)
            return clock[0]

        monkeypatch.setattr("bridle.agent.tools.budget.time.monotonic", fake_monotonic)
        monkeypatch.setattr("bridle.agent.providers.deepseek_agent_provider.time.monotonic", fake_monotonic)

        class Client:
            async def chat_completion(self, **kwargs):
                return tool_resp

        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            max_wall_seconds=1.0,
            registry=_registry(test_workspace),
        )
        with pytest.raises(DeepSeekProviderError) as exc:
            await provider.generate(_ctx(test_workspace))
        assert exc.value.error_code == "tool_budget_exhausted"
        assert exc.value.response_debug.get("budget", {}).get("type") == "wall_seconds"

    @pytest.mark.asyncio
    async def test_out_of_boundary_patch_fails(self, test_workspace: Path) -> None:
        bad = json.dumps({
            "role": "executing",
            "terminal_status": "blocked",
            "reason": "path rejected",
            "summary": "bad",
            "file_patches": [{"path": "src/other.py", "change_type": "modify", "diff": "d"}],
            "tests_to_run": [],
            "evidence_refs": [],
        })

        class Client:
            async def chat_completion(self, **kwargs):
                return {
                    "choices": [{
                        "message": {"role": "assistant", "content": bad},
                        "finish_reason": "stop",
                    }],
                    "usage": {},
                }

        provider = DeepSeekAgentProvider(
            client=Client(), model="deepseek-chat", registry=_registry(test_workspace),
        )
        with pytest.raises(DeepSeekProviderError) as exc:
            await provider.generate(_ctx(test_workspace))
        assert exc.value.error_code == "PathBoundaryError"

    @pytest.mark.asyncio
    async def test_empty_allowlist_rejects_context_tests_command(self, test_workspace: Path) -> None:
        raw = json.dumps({
            "role": "executing",
            "terminal_status": "completed",
            "reason": "",
            "summary": "bad allowlist",
            "file_patches": [],
            "tests_to_run": ["echo ok"],
            "evidence_refs": [{"tool_call_id": "call-unexecuted"}],
        })

        class Client:
            async def chat_completion(self, **kwargs):
                return {
                    "choices": [{
                        "message": {"role": "assistant", "content": raw},
                        "finish_reason": "stop",
                    }],
                    "usage": {},
                }

        snap = {
            "run_id": "run-ds",
            "node_id": "node-ds",
            "workspace_root": str(test_workspace),
            "allowed_files": ["src/a.py"],
            "allowed_test_commands": [],
        }
        ctx = AgentContext(
            role="executing",
            instruction="x",
            node={"id": "n1"},
            allowed_files=["src/a.py"],
            tests=["echo ok"],
            metrics={},
            constraints={},
            review_checks=[],
            expected_outputs={},
            accessible_context={},
            tool_capabilities={"sandbox": snap},
        )
        provider = DeepSeekAgentProvider(
            client=Client(), model="deepseek-chat", registry=_registry(test_workspace),
        )
        with pytest.raises(DeepSeekProviderError) as exc:
            await provider.generate(ctx)
        assert exc.value.error_code == "CommandPolicyError"


class TestDeepSeekProviderValidation:
    @pytest.mark.asyncio
    async def test_failure_log_has_error_code_and_duration(
        self,
        test_workspace: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        caplog.set_level(logging.INFO, logger="bridle")

        class Client:
            def __init__(self) -> None:
                self.calls = 0

            async def chat_completion(self, **kwargs):
                self.calls += 1
                if self.calls > 1:
                    raise DeepSeekProviderError("invalid_agent_proposal")
                return {
                    "choices": [{
                        "message": {"role": "assistant", "content": "not-json"},
                        "finish_reason": "stop",
                    }],
                    "usage": {},
                }

        provider = DeepSeekAgentProvider(
            client=Client(), model="deepseek-chat", registry=_registry(test_workspace),
        )
        with pytest.raises(DeepSeekProviderError):
            await provider.generate(_ctx(test_workspace))

        invalid_logs = [
            r for r in caplog.records
            if getattr(r, "action", None) == "deepseek_final_proposal_invalid"
        ]
        assert len(invalid_logs) == 1
        record = invalid_logs[0]
        assert getattr(record, "detail", {}).get("error_code") == "invalid_agent_proposal"
        assert getattr(record, "duration_ms", None) is not None
        assert "sk-" not in caplog.text

    @pytest.mark.asyncio
    async def test_non_allowlist_tests_fails(self, test_workspace: Path) -> None:
        raw = json.dumps({
            "role": "executing",
            "terminal_status": "completed",
            "reason": "",
            "summary": "bad tests",
            "file_patches": [],
            "tests_to_run": ["echo not-allowed"],
            "evidence_refs": [{"tool_call_id": "call-unexecuted"}],
        })

        class Client:
            async def chat_completion(self, **kwargs):
                return {
                    "choices": [{
                        "message": {"role": "assistant", "content": raw},
                        "finish_reason": "stop",
                    }],
                    "usage": {},
                }

        provider = DeepSeekAgentProvider(
            client=Client(), model="deepseek-chat", registry=_registry(test_workspace),
        )
        with pytest.raises(DeepSeekProviderError) as exc:
            await provider.generate(_ctx(test_workspace))
        assert exc.value.error_code == "CommandPolicyError"


_VOLATILE_RESULT_KEYS = (
    "duration",
    "duration_ms",
    "elapsed_ms",
    "latency_ms",
    "timestamp",
    "created_at",
    "updated_at",
    "started_at",
    "finished_at",
    "attempt",
    "attempts",
    "attempt_id",
    "request_id",
    "trace_id",
    "span_id",
    "tool_call_id",
    "container_id",
    "nonce",
    "consecutive_failures",
    "last_error_code",
    "last_retryable",
)


class _StructuredToolResult(BaseModel):
    status: str
    path: Path
    output: str
    request_id: str


class TestSemanticToolResultTracker:
    @pytest.mark.parametrize("volatile_key", _VOLATILE_RESULT_KEYS)
    @pytest.mark.parametrize("nested", [False, True], ids=["top_level", "nested"])
    @pytest.mark.parametrize("case_variant", ["original", "upper"])
    def test_exact_volatile_keys_are_ignored_case_insensitively(
        self,
        volatile_key: str,
        nested: bool,
        case_variant: str,
    ) -> None:
        tracker = deepseek_module.SemanticToolResultTracker()
        key = volatile_key if case_variant == "original" else volatile_key.upper()
        first = {"status": "completed", "payload": {"value": "stable"}}
        second = {"status": "completed", "payload": {"value": "stable"}}
        if nested:
            first["payload"][key] = "first"
            second["payload"][key] = "second"
        else:
            first[key] = "first"
            second[key] = "second"

        assert tracker.record_result("run_command", first).streak == 1
        assert tracker.record_result("run_command", second).streak == 2

    @pytest.mark.parametrize("business_key", [
        "request_ids",
        "duration_total",
        "wait_id",
        "execution_id",
        "node_id",
        "candidate_id",
        "revision",
        "change_seq",
        "exit_code",
        "stdout",
        "stderr",
    ])
    def test_near_miss_and_business_progress_keys_are_retained(
        self,
        business_key: str,
    ) -> None:
        tracker = deepseek_module.SemanticToolResultTracker()
        first = {"status": "completed", "payload": {business_key: "first"}}
        second = {"status": "completed", "payload": {business_key: "second"}}

        tracker.record_result("run_command", first)

        assert tracker.record_result("run_command", second).streak == 1

    def test_canonical_json_sorts_dicts_but_preserves_list_order(self) -> None:
        tracker = deepseek_module.SemanticToolResultTracker()
        first = {
            "status": "completed",
            "payload": {"b": 2, "a": [{"right": 2, "left": 1}, "tail"]},
        }
        reordered_dict = {
            "payload": {"a": [{"left": 1, "right": 2}, "tail"], "b": 2},
            "status": "completed",
        }
        reordered_list = {
            "status": "completed",
            "payload": {"a": ["tail", {"left": 1, "right": 2}], "b": 2},
        }

        tracker.record_result("read_project_map", first)
        assert tracker.record_result("read_project_map", reordered_dict).streak == 2
        assert tracker.record_result("read_project_map", reordered_list).streak == 1

    def test_json_mode_values_and_newlines_are_normalized_before_hashing(
        self,
        test_workspace: Path,
    ) -> None:
        tracker = deepseek_module.SemanticToolResultTracker()
        model_result = _StructuredToolResult(
            status="completed",
            path=test_workspace / "src/a.py",
            output="line-one\r\nline-two\rline-three",
            request_id="volatile-a",
        )
        json_result = {
            "status": "completed",
            "path": str(test_workspace / "src/a.py"),
            "output": "line-one\nline-two\nline-three",
            "request_id": "volatile-b",
        }

        tracker.record_result("run_command", model_result)

        assert tracker.record_result("run_command", json_result).streak == 2

    def test_per_tool_extra_volatile_fields_use_exact_case_insensitive_keys(
        self,
    ) -> None:
        tracker = deepseek_module.SemanticToolResultTracker()
        first = {
            "status": "completed",
            "payload": {"custom_clock": 1, "custom_clock_total": 1},
        }
        second = {
            "status": "completed",
            "payload": {"CUSTOM_CLOCK": 2, "custom_clock_total": 1},
        }
        progressed = {
            "status": "completed",
            "payload": {"custom_clock": 3, "custom_clock_total": 2},
        }

        tracker.record_result(
            "run_command",
            first,
            extra_volatile_fields=("custom_clock",),
        )
        assert tracker.record_result(
            "run_command",
            second,
            extra_volatile_fields=("custom_clock",),
        ).streak == 2
        assert tracker.record_result(
            "run_command",
            progressed,
            extra_volatile_fields=("custom_clock",),
        ).streak == 1

    @pytest.mark.parametrize("status", ["completed", "failed"])
    def test_success_and_failure_both_block_on_third_identical_result(
        self,
        status: str,
    ) -> None:
        tracker = deepseek_module.SemanticToolResultTracker()
        result = {"status": status, "error_code": "same" if status == "failed" else ""}

        observations = [
            tracker.record_result("report_blocked", result)
            for _ in range(3)
        ]

        assert [item.streak for item in observations] == [1, 2, 3]
        assert [item.repeated for item in observations] == [False, False, True]

    def test_tool_or_semantic_result_change_resets_global_streak(self) -> None:
        tracker = deepseek_module.SemanticToolResultTracker()
        stable = {"status": "completed", "revision": 1}

        assert tracker.record_result("read_project_map", stable).streak == 1
        assert tracker.record_result("read_project_map", stable).streak == 2
        assert tracker.record_result("execute_plan_node", stable).streak == 1
        assert tracker.record_result("read_project_map", stable).streak == 1
        assert tracker.record_result(
            "read_project_map",
            {"status": "completed", "revision": 2},
        ).streak == 1


class TestRepeatedSemanticToolResultBlocking:
    @pytest.mark.asyncio
    async def test_third_sequential_result_returns_exact_blocked_proposal_and_safe_logs(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        responses = [
            _tool_calls_response(
                (f"call-{index}", "report_blocked", {"reason": f"argument-{index}"}),
            )
            for index in range(1, 4)
        ]
        responses.append(_completed_response(summary="must not be requested"))
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            deepseek_module,
            "log_event",
            lambda action, status, **kwargs: events.append((action, status, kwargs)),
        )

        class Client:
            def __init__(self) -> None:
                self.calls = 0

            async def chat_completion(self, **kwargs):
                response = responses[self.calls]
                self.calls += 1
                return response

        class Registry(AgentToolRegistry):
            def __init__(self, executor) -> None:
                super().__init__(executor)
                self.calls: list[tuple[str, dict, str]] = []

            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                self.calls.append((tool_name, arguments, tool_call_id))
                return {
                    "status": "completed",
                    "stdout": "sensitive-full-result",
                    "request_id": f"volatile-{len(self.calls)}",
                    "duration_ms": len(self.calls),
                }

        client = Client()
        base_registry = _registry(test_workspace)
        registry = Registry(base_registry._executor)
        provider = DeepSeekAgentProvider(
            client=client,
            model="deepseek-v4-flash",
            registry=registry,
        )

        proposal = await provider.generate(_ctx(test_workspace, role="planning"))

        assert proposal.terminal_status == "blocked"
        assert proposal.reason == "repeated_tool_result"
        assert proposal.summary == (
            "Tool execution stopped because the same semantic result repeated three times."
        )
        assert proposal.orchestration_summary == proposal.summary
        assert proposal.child_attempt_ids == []
        assert client.calls == 3
        assert len(registry.calls) == 3
        assert [call[1]["reason"] for call in registry.calls] == [
            "argument-1",
            "argument-2",
            "argument-3",
        ]

        repeated_events = [
            event for event in events
            if event[0] == "deepseek_repeated_tool_result"
        ]
        completed_events = [
            event for event in events
            if event[0] == "deepseek_request_completed"
        ]
        assert len(repeated_events) == 1
        assert len(completed_events) == 1
        action, status, kwargs = repeated_events[0]
        assert action == "deepseek_repeated_tool_result"
        assert status == "blocked"
        assert kwargs["detail"]["tool_name"] == "report_blocked"
        assert kwargs["detail"]["streak"] == 3
        assert kwargs["detail"]["reason"] == "repeated_tool_result"
        digest = kwargs["detail"]["digest"]
        assert len(digest) == 64
        int(digest, 16)
        assert completed_events[0][1] == "blocked"
        rendered_events = json.dumps(events, default=str)
        assert "argument-1" not in rendered_events
        assert "sensitive-full-result" not in rendered_events
        assert '"stdout"' not in rendered_events
        assert '"stderr"' not in rendered_events
        assert not any(
            action in {"deepseek_final_proposal_invalid", "deepseek_final_proposal_parsed"}
            for action, _, _ in events
        )

    @pytest.mark.asyncio
    async def test_third_result_stops_remaining_calls_in_same_batch(
        self,
        test_workspace: Path,
    ) -> None:
        response = _tool_calls_response(*[
            (f"batch-{index}", "report_blocked", {"reason": f"argument-{index}"})
            for index in range(1, 5)
        ])

        class Client:
            def __init__(self) -> None:
                self.calls = 0

            async def chat_completion(self, **kwargs):
                self.calls += 1
                return response

        class Registry(AgentToolRegistry):
            def __init__(self, executor) -> None:
                super().__init__(executor)
                self.tool_call_ids: list[str] = []

            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                self.tool_call_ids.append(tool_call_id)
                return {
                    "status": "failed",
                    "error_code": "same_failure",
                    "attempt_id": tool_call_id,
                }

        client = Client()
        base_registry = _registry(test_workspace)
        registry = Registry(base_registry._executor)
        provider = DeepSeekAgentProvider(
            client=client,
            model="deepseek-v4-flash",
            registry=registry,
        )

        proposal = await provider.generate(_ctx(test_workspace, role="planning"))

        assert proposal.terminal_status == "blocked"
        assert client.calls == 1
        assert registry.tool_call_ids == ["batch-1", "batch-2", "batch-3"]

    @pytest.mark.asyncio
    async def test_structured_timeout_result_counts_toward_repetition(
        self,
        test_workspace: Path,
    ) -> None:
        responses = [
            _tool_calls_response(
                (f"timeout-{index}", "run_command", {"command": f"test-{index}"}),
            )
            for index in range(1, 4)
        ]

        class Client:
            def __init__(self) -> None:
                self.calls = 0

            async def chat_completion(self, **kwargs):
                response = responses[self.calls]
                self.calls += 1
                return response

        class Registry(AgentToolRegistry):
            def __init__(self, executor) -> None:
                super().__init__(executor)
                self.calls = 0

            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                self.calls += 1
                return {
                    "status": "failed",
                    "error_code": "TestCommandTimeout",
                    "timed_out": True,
                    "elapsed_ms": self.calls * 100,
                }

        client = Client()
        base_registry = _registry(test_workspace)
        registry = Registry(base_registry._executor)
        provider = DeepSeekAgentProvider(
            client=client,
            model="deepseek-v4-flash",
            registry=registry,
        )

        proposal = await provider.generate(_ctx(test_workspace, role="planning"))

        assert proposal.reason == "repeated_tool_result"
        assert client.calls == 3
        assert registry.calls == 3

    @pytest.mark.asyncio
    async def test_real_semantic_progress_can_exceed_legacy_thresholds(
        self,
        test_workspace: Path,
    ) -> None:
        responses = [
            _tool_calls_response(
                (
                    f"progress-{index}",
                    "read_project_map",
                    {"layer": "plan", "mode": "overview"},
                ),
            )
            for index in range(1, 7)
        ]
        responses.append(_completed_response(summary="progress completed"))

        class Client:
            def __init__(self) -> None:
                self.calls = 0

            async def chat_completion(self, **kwargs):
                response = responses[self.calls]
                self.calls += 1
                return response

        class Registry(AgentToolRegistry):
            def __init__(self, executor) -> None:
                super().__init__(executor)
                self.calls = 0

            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                self.calls += 1
                return {
                    "status": "completed",
                    "revision": self.calls,
                    "request_id": f"volatile-{self.calls}",
                }

        client = Client()
        base_registry = _registry(test_workspace)
        registry = Registry(base_registry._executor)
        provider = DeepSeekAgentProvider(
            client=client,
            model="deepseek-v4-flash",
            registry=registry,
        )

        proposal = await provider.generate(_ctx(test_workspace, role="planning"))

        assert proposal.terminal_status == "completed"
        assert proposal.summary == "progress completed"
        assert client.calls == 7
        assert registry.calls == 6

    @pytest.mark.asyncio
    async def test_wall_watchdog_wins_while_third_handler_is_pending(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        third_started = asyncio.Event()
        third_cancelled = asyncio.Event()
        release = asyncio.Event()
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            deepseek_module,
            "log_event",
            lambda action, status, **kwargs: events.append((action, status, kwargs)),
        )
        response = _tool_calls_response(*[
            (f"wall-{index}", "report_blocked", {"reason": "same"})
            for index in range(1, 4)
        ])

        class Client:
            async def chat_completion(self, **kwargs):
                return response

        class Registry(AgentToolRegistry):
            def __init__(self, executor) -> None:
                super().__init__(executor)
                self.started = 0
                self.completed = 0

            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                self.started += 1
                if self.started == 3:
                    third_started.set()
                    try:
                        await release.wait()
                    finally:
                        third_cancelled.set()
                self.completed += 1
                return {"status": "completed", "value": "same"}

        base_registry = _registry(test_workspace)
        registry = Registry(base_registry._executor)
        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            max_wall_seconds=1.0,
            registry=registry,
        )

        with pytest.raises(DeepSeekProviderError) as exc:
            await asyncio.wait_for(
                provider.generate(_ctx(test_workspace)),
                timeout=1.8,
            )

        assert exc.value.error_code == "tool_budget_exhausted"
        assert third_started.is_set()
        assert third_cancelled.is_set()
        assert registry.started == 3
        assert registry.completed == 2
        assert not any(
            action == "deepseek_repeated_tool_result"
            for action, _, _ in events
        )
        assert not any(
            action == "deepseek_request_completed"
            for action, _, _ in events
        )

    @pytest.mark.asyncio
    async def test_task_cancellation_wins_while_third_handler_is_pending(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        third_started = asyncio.Event()
        third_cancelled = asyncio.Event()
        release = asyncio.Event()
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            deepseek_module,
            "log_event",
            lambda action, status, **kwargs: events.append((action, status, kwargs)),
        )
        response = _tool_calls_response(*[
            (f"cancel-{index}", "report_blocked", {"reason": "same"})
            for index in range(1, 4)
        ])

        class Client:
            async def chat_completion(self, **kwargs):
                return response

        class Registry(AgentToolRegistry):
            def __init__(self, executor) -> None:
                super().__init__(executor)
                self.started = 0
                self.completed = 0

            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                self.started += 1
                if self.started == 3:
                    third_started.set()
                    try:
                        await release.wait()
                    finally:
                        third_cancelled.set()
                self.completed += 1
                return {"status": "completed", "value": "same"}

        base_registry = _registry(test_workspace)
        registry = Registry(base_registry._executor)
        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=registry,
        )
        task = asyncio.create_task(provider.generate(_ctx(test_workspace)))
        await asyncio.wait_for(third_started.wait(), timeout=1.0)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert third_cancelled.is_set()
        assert registry.started == 3
        assert registry.completed == 2
        assert not any(
            action == "deepseek_repeated_tool_result"
            for action, _, _ in events
        )
        assert not any(
            action == "deepseek_request_completed"
            for action, _, _ in events
        )


class TestProviderToolDefinitionSnapshot:
    @pytest.mark.asyncio
    async def test_each_request_uses_one_immutable_definition_snapshot_for_prompt_and_tools(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def definition(name: str) -> SimpleNamespace:
            return SimpleNamespace(
                descriptor=ToolDescriptor(
                    name=name,
                    purpose=f"purpose-{name}",
                    when_to_use=f"when-{name}",
                    input_summary=f"input-{name}",
                    output_summary=f"output-{name}",
                    constraints=f"constraints-{name}",
                ),
            )

        batches = [
            [definition("zeta_tool"), definition("alpha_tool")],
            [definition("alpha_tool")],
        ]
        built_snapshots: list[tuple[SimpleNamespace, ...]] = []

        def build_tools(definitions: tuple[SimpleNamespace, ...]) -> list[dict]:
            assert isinstance(definitions, tuple)
            built_snapshots.append(definitions)
            return [
                {
                    "type": "function",
                    "function": {
                        "name": item.descriptor.name,
                        "description": item.descriptor.purpose,
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
                for item in definitions
            ]

        monkeypatch.setattr(
            deepseek_module,
            "build_openai_function_tools",
            build_tools,
            raising=False,
        )

        class Registry(AgentToolRegistry):
            def __init__(self, executor) -> None:
                super().__init__(executor)
                self.snapshot_calls = 0

            def available_tool_definitions(self):
                batch = batches[self.snapshot_calls]
                self.snapshot_calls += 1
                return list(batch)

        captured: list[dict] = []

        class Client:
            async def chat_completion(self, **kwargs):
                captured.append(copy.deepcopy(kwargs))
                if len(captured) == 1:
                    return {
                        "choices": [{
                            "message": {"role": "assistant", "content": ""},
                            "finish_reason": "stop",
                        }],
                        "usage": {},
                    }
                return _completed_response(summary="snapshot complete")

        base_registry = _registry(test_workspace)
        registry = Registry(base_registry._executor)
        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=registry,
        )

        proposal = await provider.generate(_ctx(test_workspace, role="planning"))

        assert proposal.summary == "snapshot complete"
        assert registry.snapshot_calls == 2
        assert len(built_snapshots) == 2
        assert all(isinstance(snapshot, tuple) for snapshot in built_snapshots)
        expected_batches = [["zeta_tool", "alpha_tool"], ["alpha_tool"]]
        for request, expected_names in zip(captured, expected_batches, strict=True):
            schema_names = [tool["function"]["name"] for tool in request["tools"]]
            assert schema_names == expected_names
            prompt = json.dumps(request["messages"], ensure_ascii=False)
            positions = [prompt.index(name) for name in expected_names]
            assert positions == sorted(positions)
            absent = {"zeta_tool", "alpha_tool"} - set(expected_names)
            assert all(name not in prompt for name in absent)

    def test_strict_tools_true_fails_during_construction(
        self,
        test_workspace: Path,
    ) -> None:
        class Client:
            def __init__(self) -> None:
                self.calls = 0

            async def chat_completion(self, **kwargs):
                self.calls += 1
                return _completed_response()

        client = Client()
        provider = None

        with pytest.raises(DeepSeekProviderError) as exc:
            provider = DeepSeekAgentProvider(
                client=client,
                model="deepseek-v4-flash",
                registry=_registry(test_workspace),
                strict_tools=True,
            )

        assert exc.value.error_code == "deepseek_strict_tools_disabled"
        assert provider is None
        assert client.calls == 0


class TestReasoningContentInToolLoop:
    @pytest.mark.asyncio
    async def test_tool_round_preserves_reasoning_content_in_next_request(
        self, test_workspace: Path
    ) -> None:
        proposal_json = json.dumps({
            "role": "planning",
            "terminal_status": "completed",
            "reason": "",
            "summary": "after thinking tools",
            "orchestration_summary": "after thinking tools",
            "child_attempt_ids": [],
        })
        calls = [
            {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "reasoning_content": "thinking-token",
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "run_command",
                                "arguments": json.dumps({"path": "src/a.py"}),
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {},
            },
            {
                "choices": [{
                    "message": {"role": "assistant", "content": proposal_json},
                    "finish_reason": "stop",
                }],
                "usage": {},
            },
        ]
        captured: list[list[dict]] = []

        class Client:
            def __init__(self) -> None:
                self.i = 0

            async def chat_completion(self, **kwargs):
                captured.append(list(kwargs.get("messages") or []))
                resp = calls[self.i]
                self.i += 1
                return resp

        client = Client()
        provider = DeepSeekAgentProvider(
            client=client,
            model="deepseek-v4-flash",
            registry=_registry(test_workspace),
        )
        result = await provider.generate(_ctx(test_workspace, role="planning"))
        assert result.summary == "after thinking tools"
        assert len(captured) == 2
        second_request = captured[1]
        assistant_tool_msgs = [
            msg for msg in second_request
            if msg.get("role") == "assistant" and msg.get("tool_calls")
        ]
        assert len(assistant_tool_msgs) == 1
        assert assistant_tool_msgs[0].get("reasoning_content") == "thinking-token"

    @pytest.mark.asyncio
    async def test_tool_round_without_reasoning_content_unchanged(
        self, test_workspace: Path
    ) -> None:
        proposal_json = json.dumps({
            "role": "planning",
            "terminal_status": "completed",
            "reason": "",
            "summary": "plain tools",
            "orchestration_summary": "plain tools",
            "child_attempt_ids": [],
        })
        calls = [
            {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "run_command",
                                "arguments": json.dumps({"path": "src/a.py"}),
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {},
            },
            {
                "choices": [{
                    "message": {"role": "assistant", "content": proposal_json},
                    "finish_reason": "stop",
                }],
                "usage": {},
            },
        ]
        captured: list[list[dict]] = []

        class Client:
            def __init__(self) -> None:
                self.i = 0

            async def chat_completion(self, **kwargs):
                captured.append(list(kwargs.get("messages") or []))
                resp = calls[self.i]
                self.i += 1
                return resp

        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=_registry(test_workspace),
        )
        await provider.generate(_ctx(test_workspace, role="planning"))
        assistant_tool_msgs = [
            msg for msg in captured[1]
            if msg.get("role") == "assistant" and msg.get("tool_calls")
        ]
        assert len(assistant_tool_msgs) == 1
        assert "reasoning_content" not in assistant_tool_msgs[0]


class TestEmptyResponseDebug:
    def test_summarize_envelope_for_null_content(self) -> None:
        response = {
            "choices": [{
                "message": {"role": "assistant", "content": None, "reasoning_content": "hidden"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 0},
        }
        debug = summarize_chat_response_envelope(response)
        assert debug["choice_count"] == 1
        assert debug["finish_reason"] == "stop"
        assert debug["content_is_null"] is True
        assert debug["content_length"] == 0
        assert debug["tool_call_count"] == 0
        assert debug["has_reasoning_content"] is True
        assert "reasoning_content" in debug["message_keys"] or debug["reasoning_content_preview"]

    @pytest.mark.asyncio
    async def test_empty_content_receives_repair_feedback(self, test_workspace: Path) -> None:
        captured: list[list[dict]] = []
        responses = [
            {
                "choices": [{
                    "message": {"role": "assistant", "content": None},
                    "finish_reason": "stop",
                }],
                "usage": {"total_tokens": 10},
            },
            _completed_response(summary="repaired empty response"),
        ]

        class Client:
            async def chat_completion(self, **kwargs):
                captured.append(copy.deepcopy(kwargs["messages"]))
                return responses[len(captured) - 1]

        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-chat",
            registry=_registry(test_workspace),
        )
        proposal = await provider.generate(_ctx(test_workspace, role="planning"))
        assert proposal.terminal_status == "completed"
        assert proposal.summary == "repaired empty response"
        assert len(captured) == 2
        assert captured[1][-1]["role"] == "user"
        assert "terminal_status" in captured[1][-1]["content"]


class TestNoChoicesTopLevelDebug:
    def test_error_envelope_summarized_and_redacted(self) -> None:
        response = {
            "error": {
                "code": "bad_model",
                "message": "model not found API_KEY: xyz98765",
            },
        }
        debug = summarize_chat_response_envelope(response)
        assert debug["choice_count"] == 0
        assert "error" in debug["top_level_keys"]
        assert debug["has_error"] is True
        assert debug["error_code"] == "bad_model"
        assert "model not found" in debug["error_message_preview"]
        assert "xyz98765" not in debug["error_message_preview"]

    def test_data_wrapper_envelope(self) -> None:
        response = {
            "data": {
                "choices": [],
                "request_id": "req-1",
            },
        }
        debug = summarize_chat_response_envelope(response)
        assert debug["choice_count"] == 0
        assert debug["has_data"] is True
        assert "choices" in debug["data_keys"]

    def test_result_wrapper_envelope(self) -> None:
        response = {
            "result": {
                "output": {"text": "hello"},
                "status": "done",
            },
        }
        debug = summarize_chat_response_envelope(response)
        assert debug["choice_count"] == 0
        assert debug["has_result"] is True
        assert "output" in debug["result_keys"]

    def test_top_level_output_type(self) -> None:
        response = {"output": "plain-text-output"}
        debug = summarize_chat_response_envelope(response)
        assert debug["has_output"] is True
        assert debug["output_type"] == "str"

    def test_standard_choices_omits_top_level_error_detail(self) -> None:
        response = {
            "choices": [{"message": {"role": "assistant", "content": "{}"}, "finish_reason": "stop"}],
        }
        debug = summarize_chat_response_envelope(response)
        assert debug["choice_count"] == 1
        assert "top_level_keys" not in debug


class TestSanitizeModelResponseText:
    @pytest.mark.parametrize(
        ("raw", "secret", "context"),
        [
            ("config SOME_TOKEN=abc12345 ok", "abc12345", "SOME_TOKEN"),
            ("set API_KEY: xyz98765", "xyz98765", "API_KEY"),
            ('{"password": "p@ssw0rd", "summary": "x"}', "p@ssw0rd", "password"),
            ("Authorization: Bearer token-value", "token-value", "Bearer ***"),
            ("Authorization: Basic basic-secret", "basic-secret", "Basic ***"),
            ('{"authorization": "json-secret", "summary": "x"}', "json-secret", "authorization"),
            ("Authorization: plain-auth-token", "plain-auth-token", "Authorization"),
        ],
    )
    def test_sanitize_redacts_sensitive_key_values(self, raw: str, secret: str, context: str) -> None:
        redacted = sanitize_model_response_text(raw)
        assert secret not in redacted
        assert context in redacted
        assert "***" in redacted

    def test_preview_model_response_truncates_after_redaction(self) -> None:
        raw = "x" * 800 + " SOME_TOKEN=abc12345"
        preview = preview_model_response(raw, max_len=200)
        assert "abc12345" not in preview
        assert "[truncated]" in preview
        assert len(preview) <= 250


class TestContextWindowContracts:
    @pytest.mark.asyncio
    async def test_successful_tool_result_lifecycle_and_observation(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorder = _ObservationRecorder()
        monkeypatch.setattr(deepseek_module, "get_observability", lambda: recorder)
        captured_requests: list[dict] = []
        responses = [
            _tool_call_response(1),
            _tool_call_response(2),
            _tool_call_response(3),
            _completed_response(),
        ]

        class Registry(AgentToolRegistry):
            def __init__(self, executor) -> None:
                super().__init__(executor)
                self.index = 0

            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                self.index += 1
                return {
                    "status": "completed",
                    "success": True,
                    "id": f"result-{self.index}",
                    "path": "src/a.py",
                    "sha256": f"sha-{self.index}",
                    "cursor": f"cursor-{self.index}",
                    "exit_code": 0,
                    "unknown_payload": f"unknown-{self.index}-" + "x" * 300,
                }

        class Client:
            async def chat_completion(self, **kwargs):
                captured_requests.append(copy.deepcopy(kwargs))
                return responses[len(captured_requests) - 1]

        base_registry = _registry(test_workspace)
        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=Registry(base_registry._executor),
        )
        result = await provider.generate(_ctx(test_workspace, role="planning"))

        assert result.terminal_status == "completed"
        full_result = next(
            item for item in captured_requests[1]["messages"]
            if item.get("tool_call_id") == "call-1"
        )
        first_later_result = next(
            item for item in captured_requests[2]["messages"]
            if item.get("tool_call_id") == "call-1"
        )
        second_later_result = next(
            item for item in captured_requests[3]["messages"]
            if item.get("tool_call_id") == "call-1"
        )
        full_payload = json.loads(full_result["content"])
        assert full_payload["unknown_payload"].startswith("unknown-1-")
        assert first_later_result["content"] == full_result["content"]
        assert second_later_result["content"] == full_result["content"]
        events = provider.drain_conversation_events()
        assert [event["role"] for event in events] == [
            "assistant", "tool", "assistant", "tool", "assistant", "tool",
        ]
        assert events[1]["tool_result"]["result"] == full_payload
        assert provider.drain_conversation_events() == []
        assert recorder.generations[1]["input_summary"]["messages"] == captured_requests[1]["messages"]
        assert "unknown-1-" in json.dumps(
            recorder.generations[1]["input_summary"],
            ensure_ascii=False,
        )

    @pytest.mark.asyncio
    async def test_failed_tool_result_lifecycle_and_observation(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorder = _ObservationRecorder()
        monkeypatch.setattr(deepseek_module, "get_observability", lambda: recorder)
        captured_requests: list[dict] = []
        responses = [
            _tool_call_response(1),
            _tool_call_response(2),
            _tool_call_response(3),
            _completed_response(),
        ]
        long_message = "concise failure " + "z" * 2_000

        class Registry(AgentToolRegistry):
            def __init__(self, executor) -> None:
                super().__init__(executor)
                self.index = 0

            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                self.index += 1
                return {
                    "status": "failed",
                    "success": False,
                    "error_code": "command_failed",
                    "error_type": "ProcessError",
                    "exit_code": 17,
                    "category": "command",
                    "retryable": False,
                    "message": long_message,
                    "unknown_payload": f"failed-unknown-{self.index}-" + "y" * 300,
                }

        class Client:
            async def chat_completion(self, **kwargs):
                captured_requests.append(copy.deepcopy(kwargs))
                return responses[len(captured_requests) - 1]

        base_registry = _registry(test_workspace)
        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=Registry(base_registry._executor),
        )
        await provider.generate(_ctx(test_workspace, role="planning"))

        full_result = next(
            item for item in captured_requests[1]["messages"]
            if item.get("tool_call_id") == "call-1"
        )
        first_later_result = next(
            item for item in captured_requests[2]["messages"]
            if item.get("tool_call_id") == "call-1"
        )
        second_later_result = next(
            item for item in captured_requests[3]["messages"]
            if item.get("tool_call_id") == "call-1"
        )
        full_payload = json.loads(full_result["content"])
        assert full_payload["message"] == long_message
        assert full_payload["unknown_payload"].startswith("failed-unknown-1-")
        assert first_later_result["content"] == full_result["content"]
        assert second_later_result["content"] == full_result["content"]
        events = provider.drain_conversation_events()
        assert events[1]["tool_result"]["result"] == full_payload
        assert recorder.generations[1]["input_summary"]["messages"] == captured_requests[1]["messages"]
        assert "failed-unknown-1-" in json.dumps(
            recorder.generations[1]["input_summary"],
            ensure_ascii=False,
        )
        assert long_message in json.dumps(
            recorder.generations[1]["input_summary"],
            ensure_ascii=False,
        )

    @pytest.mark.asyncio
    async def test_invalid_and_empty_terminal_receive_repair_feedback(
        self,
        test_workspace: Path,
    ) -> None:
        async def run_repair(initial_content) -> tuple[AgentProposalSchema, list[list[dict]]]:
            captured: list[list[dict]] = []
            responses = [
                {
                    "choices": [{
                        "message": {"role": "assistant", "content": initial_content},
                        "finish_reason": "stop",
                    }],
                    "usage": {},
                },
                _completed_response(summary="fixed"),
            ]

            class Client:
                async def chat_completion(self, **kwargs):
                    captured.append(copy.deepcopy(kwargs["messages"]))
                    return responses[len(captured) - 1]

            provider = DeepSeekAgentProvider(
                client=Client(),
                model="deepseek-v4-flash",
                registry=_registry(test_workspace),
            )
            return await provider.generate(_ctx(test_workspace, role="planning")), captured

        for initial in ("not-json", None, "", "   "):
            proposal, captured = await run_repair(initial)
            assert proposal.terminal_status == "completed"
            assert proposal.summary == "fixed"
            assert len(captured) == 2
            assert captured[1][-1]["role"] == "user"
            assert "terminal_status" in captured[1][-1]["content"]

        blocked, _ = await run_repair(json.dumps({
            "role": "planning",
            "terminal_status": "blocked",
            "reason": "dependency unavailable",
            "summary": "cannot continue",
            "orchestration_summary": "cannot continue",
            "child_attempt_ids": [],
        }))
        assert blocked.terminal_status == "blocked"
        assert blocked.reason == "dependency unavailable"

    @pytest.mark.asyncio
    async def test_model_requests_keep_full_local_observation(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        recorder = _ObservationRecorder()
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(deepseek_module, "get_observability", lambda: recorder)
        monkeypatch.setattr(
            deepseek_module,
            "log_event",
            lambda action, status, **kwargs: events.append((action, status, kwargs)),
        )

        memory_requests: list[dict] = []

        class MemoryClient:
            async def chat_completion(self, **kwargs):
                memory_requests.append(copy.deepcopy(kwargs))
                return {
                    "choices": [{
                        "message": {"role": "assistant", "content": "optimized memory"},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 3},
                }

        memory_provider = DeepSeekAgentProvider(
            client=MemoryClient(),
            model="deepseek-v4-flash",
            registry=_registry(test_workspace),
        )
        await memory_provider.optimize_memory(
            "prior summary",
            [{"role": "user", "content": "evicted original"}],
        )

        conversation_requests: list[dict] = []

        class Registry(AgentToolRegistry):
            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                return {
                    "status": "completed",
                    "success": True,
                    "id": "observed-result",
                    "unknown_payload": "full-observed-payload",
                }

        class ConversationClient:
            async def chat_completion(self, **kwargs):
                conversation_requests.append(copy.deepcopy(kwargs))
                return (
                    _tool_call_response(1)
                    if len(conversation_requests) == 1
                    else _completed_response()
                )

        base_registry = _registry(test_workspace)
        conversation_provider = DeepSeekAgentProvider(
            client=ConversationClient(),
            model="deepseek-v4-flash",
            registry=Registry(base_registry._executor),
        )
        await conversation_provider.generate(_ctx(test_workspace, role="planning"))

        assert len(recorder.generations) == 3
        memory_generation = recorder.generations[0]
        assert memory_generation["name"] == "memory.optimizer"
        assert memory_generation["input_summary"] == {
            "messages": memory_requests[0]["messages"],
            "tools": [],
            "messages_count": 2,
            "tools_count": 0,
        }
        assert memory_generation["output_summary"]["choices"][0]["message"]["content"] == "optimized memory"
        assert "full-observed-payload" in json.dumps(
            recorder.generations[2]["input_summary"],
            ensure_ascii=False,
        )
        actions = {action for action, _, _ in events}
        assert {
            "deepseek_memory_optimizer",
            "deepseek_context_budget_checked",
            "deepseek_final_proposal_parsed",
            "deepseek_request_completed",
        } <= actions

    @pytest.mark.asyncio
    async def test_cancelled_generation_logs_and_propagates(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            deepseek_module,
            "log_event",
            lambda action, status, **kwargs: events.append((action, status, kwargs)),
        )

        class Client:
            async def chat_completion(self, **kwargs):
                started.set()
                await release.wait()
                return _completed_response()

        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=_registry(test_workspace),
        )
        task = asyncio.create_task(provider.generate(_ctx(test_workspace)))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert any(
            action == "deepseek_request_cancelled"
            and status == "failed"
            and kwargs["detail"]["error_code"] == "cancelled"
            for action, status, kwargs in events
        )
        assert not any(action == "deepseek_request_completed" for action, _, _ in events)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("blocked_stage", ["model_request", "runtime_tool"])
    async def test_wall_watchdog_cancels_blocking_model_and_runtime_tool_awaits(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
        blocked_stage: str,
    ) -> None:
        entered = asyncio.Event()
        cancelled = asyncio.Event()
        release = asyncio.Event()
        request_timeouts: list[float] = []
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            deepseek_module,
            "log_event",
            lambda action, status, **kwargs: events.append((action, status, kwargs)),
        )

        class Client:
            async def chat_completion(self, **kwargs):
                request_timeouts.append(kwargs["timeout_seconds"])
                if blocked_stage == "model_request":
                    entered.set()
                    try:
                        await release.wait()
                    finally:
                        cancelled.set()
                return {
                    "choices": [{
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{
                                "id": "blocking-runtime-tool",
                                "type": "function",
                                "function": {
                                    "name": "read_project_map",
                                    "arguments": json.dumps(
                                        {"layer": "plan", "mode": "overview"}
                                    ),
                                },
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }],
                    "usage": {},
                }

        async def blocking_runtime_handler(_arguments: dict) -> dict:
            entered.set()
            try:
                await release.wait()
            finally:
                cancelled.set()
            return {"status": "success"}

        class Registry(AgentToolRegistry):
            def available_tool_definitions(self):
                return (TOOL_DEFINITIONS_BY_NAME["read_project_map"],)

            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                return await blocking_runtime_handler(arguments)

        context = _ctx(test_workspace)
        base_registry = _registry(test_workspace)
        registry = Registry(base_registry._executor)
        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            max_wall_seconds=1.0,
            timeout_seconds=17,
            registry=registry,
        )
        started_at = asyncio.get_running_loop().time()
        with pytest.raises(DeepSeekProviderError) as exc:
            await asyncio.wait_for(provider.generate(context), timeout=2.0)
        elapsed = asyncio.get_running_loop().time() - started_at

        assert 0.8 <= elapsed < 1.8
        assert entered.is_set()
        assert cancelled.is_set()
        assert request_timeouts == [17]
        assert exc.value.error_code == "tool_budget_exhausted"
        assert exc.value.response_debug.get("budget", {}).get("type") == "wall_seconds"
        assert any(
            action == "deepseek_final_proposal_invalid"
            and status == "failed"
            and kwargs["detail"]["error_code"] == "tool_budget_exhausted"
            for action, status, kwargs in events
        )

    @pytest.mark.asyncio
    async def test_wall_watchdog_uses_one_absolute_deadline_across_awaits(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        handler_entered = asyncio.Event()
        handler_cancelled = asyncio.Event()
        release = asyncio.Event()
        request_timeouts: list[float] = []
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            deepseek_module,
            "log_event",
            lambda action, status, **kwargs: events.append((action, status, kwargs)),
        )

        class Client:
            async def chat_completion(self, **kwargs):
                request_timeouts.append(kwargs["timeout_seconds"])
                await asyncio.sleep(0.65)
                return {
                    "choices": [{
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{
                                "id": "shared-wall-deadline",
                                "type": "function",
                                "function": {
                                    "name": "read_project_map",
                                    "arguments": json.dumps(
                                        {"layer": "plan", "mode": "overview"}
                                    ),
                                },
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }],
                    "usage": {},
                }

        async def blocking_runtime_handler(_arguments: dict) -> dict:
            handler_entered.set()
            try:
                await release.wait()
            finally:
                handler_cancelled.set()
            return {"status": "success"}

        class Registry(AgentToolRegistry):
            def available_tool_definitions(self):
                return (TOOL_DEFINITIONS_BY_NAME["read_project_map"],)

            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                return await blocking_runtime_handler(arguments)

        context = _ctx(test_workspace)
        base_registry = _registry(test_workspace)
        registry = Registry(base_registry._executor)
        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            max_wall_seconds=1.0,
            timeout_seconds=29,
            registry=registry,
        )
        started_at = asyncio.get_running_loop().time()
        with pytest.raises(DeepSeekProviderError) as exc:
            await asyncio.wait_for(provider.generate(context), timeout=1.8)
        elapsed = asyncio.get_running_loop().time() - started_at

        assert 0.85 <= elapsed < 1.4
        assert handler_entered.is_set()
        assert handler_cancelled.is_set()
        assert request_timeouts == [29]
        assert exc.value.error_code == "tool_budget_exhausted"
        assert exc.value.response_debug.get("budget", {}).get("type") == "wall_seconds"
        assert any(
            action == "deepseek_final_proposal_invalid"
            and status == "failed"
            and kwargs["detail"]["error_code"] == "tool_budget_exhausted"
            for action, status, kwargs in events
        )

    @pytest.mark.asyncio
    async def test_memory_optimizer_sends_no_tools(self, test_workspace: Path) -> None:
        captured: list[dict] = []

        class Client:
            async def chat_completion(self, **kwargs):
                captured.append(kwargs)
                return {
                    "choices": [{
                        "message": {"role": "assistant", "content": "optimized memory"},
                        "finish_reason": "stop",
                    }],
                    "usage": {},
                }

        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=_registry(test_workspace),
        )
        result = await provider.optimize_memory(
            "prior summary",
            [{"role": "user", "content": "evicted only"}],
        )

        assert result == "optimized memory"
        assert len(captured) == 1
        assert not captured[0].get("tools")
        rendered = json.dumps(captured[0]["messages"])
        assert "prior summary" in rendered
        assert "evicted only" in rendered

    @pytest.mark.asyncio
    async def test_tool_result_remains_full_across_model_rounds_and_exports_events(
        self,
        test_workspace: Path,
    ) -> None:
        completed = json.dumps({
            "role": "planning",
            "terminal_status": "completed",
            "reason": "",
            "summary": "done",
            "orchestration_summary": "done",
            "child_attempt_ids": [],
        })
        tool_rounds = [
            {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": f"call-{index}",
                            "type": "function",
                            "function": {
                                "name": "report_blocked",
                                "arguments": json.dumps({"reason": f"round-{index}"}),
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {},
            }
            for index in (1, 2)
        ]
        responses = [
            *tool_rounds,
            {
                "choices": [{
                    "message": {"role": "assistant", "content": completed},
                    "finish_reason": "stop",
                }],
                "usage": {},
            },
        ]

        class Registry(AgentToolRegistry):
            def __init__(self, executor) -> None:
                super().__init__(executor)
                self.result_index = 0

            async def execute(self, tool_name: str, arguments: dict, *, tool_call_id: str):
                self.result_index += 1
                return {
                    "status": "completed",
                    "success": True,
                    "id": f"result-{self.result_index}",
                    "path": "src/a.py",
                    "sha256": f"hash-{self.result_index}",
                    "payload": "large-unknown-value-" * 100,
                }

        captured: list[list[dict]] = []

        class Client:
            def __init__(self) -> None:
                self.index = 0

            async def chat_completion(self, **kwargs):
                captured.append(json.loads(json.dumps(kwargs["messages"])))
                response = responses[self.index]
                self.index += 1
                return response

        base_registry = _registry(test_workspace)
        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=Registry(base_registry._executor),
        )
        await provider.generate(_ctx(test_workspace, role="planning"))

        second_tools = [item for item in captured[1] if item.get("role") == "tool"]
        third_tools = [item for item in captured[2] if item.get("role") == "tool"]
        assert "large-unknown-value" in second_tools[0]["content"]
        assert third_tools[0]["content"] == second_tools[0]["content"]
        assert "large-unknown-value" in third_tools[1]["content"]
        events = provider.drain_conversation_events()
        assert [event["role"] for event in events] == [
            "assistant", "tool", "assistant", "tool",
        ]
        assert events[0]["tool_calls"][0]["id"] == "call-1"
        assert events[1]["tool_result"]["tool_call_id"] == "call-1"
        assert events[1]["tool_result"]["result"]["payload"].startswith(
            "large-unknown-value-"
        )

    @pytest.mark.asyncio
    async def test_protected_context_over_budget_fails_before_model_request(
        self,
        test_workspace: Path,
    ) -> None:
        class RequestTokenizer:
            def count_request(self, *, messages: list[dict], tools: list[dict]) -> int:
                assert messages
                assert isinstance(tools, list)
                return 101

        class Client:
            def __init__(self) -> None:
                self.calls = 0

            async def chat_completion(self, **kwargs):
                self.calls += 1
                return _completed_response()

        client = Client()
        provider = DeepSeekAgentProvider(
            client=client,
            model="deepseek-v4-flash",
            registry=_registry(test_workspace),
            request_tokenizer=RequestTokenizer(),
            max_context_tokens=100,
        )

        with pytest.raises(DeepSeekProviderError) as exc_info:
            await provider.generate(_ctx(test_workspace, role="planning"))

        assert exc_info.value.error_code == "context_window_budget_exceeded"
        assert client.calls == 0

    @pytest.mark.asyncio
    async def test_invalid_terminal_receives_repair_feedback_then_completed(
        self,
        test_workspace: Path,
    ) -> None:
        responses = [
            json.dumps({"summary": "missing terminal", "file_patches": [], "tests_to_run": []}),
            json.dumps({
                "role": "planning",
                "terminal_status": "completed",
                "reason": "",
                "summary": "fixed",
                "orchestration_summary": "fixed",
                "child_attempt_ids": [],
            }),
        ]
        captured: list[list[dict]] = []

        class Client:
            async def chat_completion(self, **kwargs):
                captured.append(json.loads(json.dumps(kwargs["messages"])))
                content = responses[len(captured) - 1]
                return {
                    "choices": [{
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }],
                    "usage": {},
                }

        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=_registry(test_workspace),
        )
        result = await provider.generate(_ctx(test_workspace, role="planning"))

        assert result.terminal_status == "completed"
        assert result.summary == "fixed"
        assert len(captured) == 2
        assert captured[1][-2] == {
            "role": "assistant",
            "content": responses[0],
        }
        repair_feedback = captured[1][-1]
        assert repair_feedback["role"] == "user"
        assert "terminal_status" in repair_feedback["content"]
        assert "completed" in repair_feedback["content"]
        assert "blocked" in repair_feedback["content"]

    @pytest.mark.asyncio
    async def test_blocked_terminal_returns_reason(self, test_workspace: Path) -> None:
        blocked = json.dumps({
            "role": "planning",
            "terminal_status": "blocked",
            "reason": "dependency unavailable",
            "summary": "cannot continue",
            "orchestration_summary": "cannot continue",
            "child_attempt_ids": [],
        })

        class Client:
            async def chat_completion(self, **kwargs):
                return {
                    "choices": [{
                        "message": {"role": "assistant", "content": blocked},
                        "finish_reason": "stop",
                    }],
                    "usage": {},
                }

        provider = DeepSeekAgentProvider(
            client=Client(),
            model="deepseek-v4-flash",
            registry=_registry(test_workspace),
        )
        result = await provider.generate(_ctx(test_workspace, role="planning"))

        assert result.terminal_status == "blocked"
        assert result.reason == "dependency unavailable"

