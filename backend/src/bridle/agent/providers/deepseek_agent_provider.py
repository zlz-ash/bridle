"""DeepSeek agent provider with tool-call loop."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError
from pydantic_core import to_jsonable_python

from bridle.agent.context.template import ContextTemplateBuilder
from bridle.agent.memory.deepseek_tokenizer import (
    DeepSeekRequestTokenizer,
    DeepSeekTokenizerError,
)
from bridle.agent.providers.errors import UpstreamProviderError
from bridle.agent.runtime.schemas import (
    AgentContext,
    AgentProposalSchema,
    ExecutingProposalSchema,
    MappingProposalSchema,
    PlanningProposalSchema,
    RuntimeRoleLiteral,
    SidecarProposalSchema,
)
from bridle.agent.tools.budget import ToolBudgetLimits, ToolBudgetTracker, summarize_tool_args
from bridle.agent.tools.catalog import ToolDefinition, build_openai_function_tools
from bridle.agent.tools.proposal_path_validator import ProposalPathValidator
from bridle.agent.tools.proposal_test_validator import (
    ProviderToolReceipt,
    normalize_tool_command,
    validate_execution_evidence,
    validate_proposal_tests_to_run,
)
from bridle.agent.tools.registry import AgentToolRegistry
from bridle.logging.jsonl import log_event
from bridle.observability import get_observability
from bridle.observability.schema import PromptLineage

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)
_PROPOSAL_ADAPTER = TypeAdapter(AgentProposalSchema)

_REPEATED_TOOL_RESULT_LIMIT = 3
_VOLATILE_TOOL_RESULT_FIELDS = frozenset({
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
})


def _normalize_semantic_result(
    value: Any,
    *,
    volatile_fields: frozenset[str],
) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _normalize_semantic_result(item, volatile_fields=volatile_fields)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            if str(key).casefold() not in volatile_fields
        }
    if isinstance(value, list):
        return [
            _normalize_semantic_result(item, volatile_fields=volatile_fields)
            for item in value
        ]
    if isinstance(value, str):
        return value.replace("\r\n", "\n").replace("\r", "\n")
    return value


def _semantic_result_digest(
    tool_name: str,
    result: Any,
    *,
    extra_volatile_fields: tuple[str, ...] = (),
) -> str:
    json_value = to_jsonable_python(result)
    volatile_fields = _VOLATILE_TOOL_RESULT_FIELDS.union(
        field.casefold() for field in extra_volatile_fields
    )
    semantic_result = _normalize_semantic_result(
        json_value,
        volatile_fields=volatile_fields,
    )
    canonical_result = json.dumps(
        semantic_result,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    digest_input = tool_name.encode("utf-8") + b"\0" + canonical_result
    return hashlib.sha256(digest_input).hexdigest()


@dataclass(frozen=True)
class SemanticToolResultObservation:
    digest: str
    streak: int
    repeated: bool


class SemanticToolResultTracker:
    def __init__(self) -> None:
        self._last_digest: str | None = None
        self._streak = 0

    def record_result(
        self,
        tool_name: str,
        result: Any,
        *,
        extra_volatile_fields: tuple[str, ...] = (),
    ) -> SemanticToolResultObservation:
        digest = _semantic_result_digest(
            tool_name,
            result,
            extra_volatile_fields=extra_volatile_fields,
        )
        if digest == self._last_digest:
            self._streak += 1
        else:
            self._last_digest = digest
            self._streak = 1
        return SemanticToolResultObservation(
            digest=digest,
            streak=self._streak,
            repeated=self._streak >= _REPEATED_TOOL_RESULT_LIMIT,
        )


class DeepSeekProviderError(Exception):
    def __init__(
        self,
        error_code: str,
        message: str = "",
        *,
        model_final_response_preview: str = "",
        response_debug: dict[str, Any] | None = None,
    ) -> None:
        self.error_code = error_code
        self.model_final_response_preview = model_final_response_preview
        self.response_debug = dict(response_debug or {})
        super().__init__(message or error_code)


_MODEL_RESPONSE_PREVIEW_MAX = 500
_BEARER_PREVIEW_RE = re.compile(r"(?i)Bearer\s+[A-Za-z0-9._\-]+")
_BASIC_PREVIEW_RE = re.compile(r"(?i)Basic\s+[A-Za-z0-9+/=._\-]+")
_SK_PREVIEW_RE = re.compile(r"sk-[A-Za-z0-9]{8,}")
_JSON_KV_RE = re.compile(
    r'("(?:\\.|[^"\\])+")\s*:\s*("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^\s,}}\]]+)',
)
_ENV_KV_RE = re.compile(
    r"([A-Za-z_][\w-]*)\s*([:=])\s*"
    r'("(?:\\.|[^"\\])*"|\'[^\']*\'|[^\s#,;\]}}]+)',
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(Authorization)\s*:\s*(Bearer\s+\S+|Basic\s+\S+|\S+)",
)


def _key_name_is_sensitive(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    if re.search(r"api[_-]?key|apikey", normalized):
        return True
    if any(part in normalized for part in ("authorization", "password", "secret")):
        return True
    return "token" in normalized


def _strip_wrapping_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _redact_authorization_value(value: str) -> str:
    stripped = _strip_wrapping_quotes(value)
    lower = stripped.lower()
    if lower.startswith("bearer "):
        return "Bearer ***"
    if lower.startswith("basic "):
        return "Basic ***"
    return "***"


def sanitize_model_response_text(content: str) -> str:
    text = str(content)

    def _redact_auth_header(match: re.Match[str]) -> str:
        return f"{match.group(1)}: {_redact_authorization_value(match.group(2))}"

    text = _AUTH_HEADER_RE.sub(_redact_auth_header, text)
    text = _BEARER_PREVIEW_RE.sub("Bearer ***", text)
    text = _BASIC_PREVIEW_RE.sub("Basic ***", text)
    text = _SK_PREVIEW_RE.sub("sk-***", text)

    def _redact_json_kv(match: re.Match[str]) -> str:
        key_quoted = match.group(1)
        key = key_quoted[1:-1]
        if not _key_name_is_sensitive(key):
            return match.group(0)
        if key.lower().replace("-", "_") == "authorization":
            return f'{key_quoted}: "{_redact_authorization_value(match.group(2))}"'
        return f"{key_quoted}: ***"

    def _redact_env_kv(match: re.Match[str]) -> str:
        key, sep = match.group(1), match.group(2)
        if key.lower().replace("-", "_") == "authorization":
            return match.group(0)
        if not _key_name_is_sensitive(key):
            return match.group(0)
        return f"{key}{sep}***"

    text = _JSON_KV_RE.sub(_redact_json_kv, text)
    text = _ENV_KV_RE.sub(_redact_env_kv, text)
    return text


def _sorted_dict_keys(value: Any) -> list[str]:
    if isinstance(value, dict):
        return sorted(str(key) for key in value)
    return []


def _summarize_top_level_when_no_choices(
    response: dict[str, Any],
    optional_preview: Any,
) -> dict[str, Any]:
    error = response.get("error") if isinstance(response.get("error"), dict) else None
    data = response.get("data")
    result = response.get("result")
    output = response.get("output")
    summary = {
        "top_level_keys": _sorted_dict_keys(response),
        "response_type": type(response).__name__,
        "has_error": error is not None,
        "error_keys": _sorted_dict_keys(error),
        "error_code": "",
        "error_message_preview": "",
        "has_data": data is not None,
        "data_keys": _sorted_dict_keys(data),
        "has_result": result is not None,
        "result_keys": _sorted_dict_keys(result),
        "has_output": output is not None,
        "output_type": type(output).__name__ if output is not None else "",
    }
    if error is not None:
        summary["error_code"] = str(error.get("code") or error.get("type") or "")
        message = error.get("message") or error.get("msg") or ""
        summary["error_message_preview"] = optional_preview(message)
    return summary


def summarize_chat_response_envelope(
    response: dict[str, Any],
    *,
    choice_index: int = 0,
) -> dict[str, Any]:
    choices = response.get("choices")
    if not isinstance(choices, list):
        choices = []
    choice = choices[choice_index] if choice_index < len(choices) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    content = message.get("content")
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
    reasoning = message.get("reasoning_content")
    refusal = message.get("refusal")
    annotations = message.get("annotations")
    tool_calls = message.get("tool_calls") if isinstance(message.get("tool_calls"), list) else []

    def _optional_preview(value: Any) -> str:
        if value is None:
            return ""
        text = str(value).strip()
        if not text:
            return ""
        return preview_model_response(text, max_len=120)

    summary = {
        "choice_count": len(choices),
        "finish_reason": str(choice.get("finish_reason") or ""),
        "message_keys": sorted(str(key) for key in message),
        "content_is_null": content is None,
        "content_length": 0 if content is None else len(str(content)),
        "tool_call_count": len(tool_calls),
        "has_reasoning_content": bool(_optional_preview(reasoning)),
        "has_refusal": bool(_optional_preview(refusal)),
        "has_annotations": annotations is not None and bool(annotations),
        "usage_keys": sorted(str(key) for key in usage),
        "reasoning_content_preview": _optional_preview(reasoning),
        "refusal_preview": _optional_preview(refusal),
    }
    if len(choices) == 0:
        summary.update(_summarize_top_level_when_no_choices(response, _optional_preview))
    return summary


def _assistant_tool_round_message(message: dict[str, Any]) -> dict[str, Any]:
    tool_calls = message.get("tool_calls") or []
    payload: dict[str, Any] = {
        "role": "assistant",
        "content": message.get("content"),
        "tool_calls": tool_calls,
    }
    reasoning = message.get("reasoning_content")
    if reasoning is not None and str(reasoning).strip():
        payload["reasoning_content"] = reasoning
    return payload


def preview_model_response(content: str, max_len: int = _MODEL_RESPONSE_PREVIEW_MAX) -> str:
    text = sanitize_model_response_text(content)
    if len(text) <= max_len:
        return text
    half = max_len // 2
    return text[:half] + "...[truncated]..." + text[-half:]


class DeepSeekAgentProvider:
    name = "deepseek"

    def __init__(
        self,
        *,
        client: Any,
        model: str,
        max_wall_seconds: float = 300.0,
        registry: AgentToolRegistry | None,
        strict_tools: bool = False,
        timeout_seconds: float = 120,
        run_id: str | None = None,
        node_id: str | None = None,
        request_tokenizer: Any | None = None,
        max_context_tokens: int = 128_000,
    ) -> None:
        if strict_tools:
            raise DeepSeekProviderError("deepseek_strict_tools_disabled")
        self._client = client
        self._model = model
        self._budget_limits = ToolBudgetLimits(
            max_wall_seconds=max(1.0, float(max_wall_seconds)),
        )
        self._registry = registry
        self._timeout_seconds = timeout_seconds
        self._run_id = run_id
        self._node_id = node_id
        self._request_tokenizer = request_tokenizer or DeepSeekRequestTokenizer(
            model=model
        )
        self._max_context_tokens = max(1, int(max_context_tokens))
        self._conversation_events: list[dict[str, Any]] = []

    def drain_conversation_events(self) -> list[dict[str, Any]]:
        """Return and clear durable tool-call conversation events for this turn."""
        events = copy.deepcopy(self._conversation_events)
        self._conversation_events.clear()
        return events

    async def optimize_memory(self, summary: str, evicted: list[dict[str, Any]]) -> str:
        """Optimize only the prior summary and newly evicted messages, with no tools."""
        log_event(
            "deepseek_memory_optimizer",
            "started",
            run_id=self._run_id,
            node_id=self._node_id,
            detail={"provider": self.name, "evicted_count": len(evicted)},
        )
        messages = [
            {
                "role": "system",
                "content": (
                    "Optimize a rolling short-term memory. Preserve decisions, constraints, "
                    "unresolved work, and identifiers. Return only the optimized memory text."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"prior_summary": summary, "evicted_messages": evicted},
                    ensure_ascii=False,
                    default=str,
                ),
            },
        ]
        start = time.monotonic()
        try:
            response = await self._client.chat_completion(
                messages=messages,
                model=self._model,
                timeout_seconds=self._timeout_seconds,
            )
            self._record_generation(
                request_messages=copy.deepcopy(messages),
                tools=[],
                response=response,
                duration_ms=int((time.monotonic() - start) * 1000),
                run_id=self._run_id,
                node_id=self._node_id,
                name="memory.optimizer",
                prompt_name="session_memory.optimizer",
            )
            choice = (response.get("choices") or [{}])[0]
            content = str((choice.get("message") or {}).get("content") or "").strip()
            if not content:
                raise DeepSeekProviderError("memory_optimizer_empty")
        except asyncio.CancelledError:
            log_event(
                "deepseek_memory_optimizer",
                "failed",
                run_id=self._run_id,
                node_id=self._node_id,
                detail={"provider": self.name, "error_code": "cancelled"},
            )
            raise
        except Exception as exc:
            log_event(
                "deepseek_memory_optimizer",
                "failed",
                run_id=self._run_id,
                node_id=self._node_id,
                detail={"provider": self.name, "error_code": type(exc).__name__},
            )
            raise
        log_event(
            "deepseek_memory_optimizer",
            "completed",
            run_id=self._run_id,
            node_id=self._node_id,
            detail={"provider": self.name, "evicted_count": len(evicted)},
        )
        return content

    async def generate(self, context: AgentContext) -> AgentProposalSchema:
        registry = self._registry
        if registry is None:
            raise DeepSeekProviderError("tool_registry_required")
        policy = registry._policy  # noqa: SLF001 -worker-built registry shares policy
        child_agent_results = (
            context.tool_capabilities.get("child_agent_results", [])
            if context.tool_capabilities
            else []
        )
        messages: list[dict[str, Any]] = []
        self._conversation_events.clear()
        invocation_id, provider_generation = _provider_invocation_identity(context)
        tool_receipts: list[ProviderToolReceipt] = []

        log_event(
            "deepseek_request_started",
            "started",
            run_id=policy.run_id,
            node_id=policy.node_id,
            detail={"provider": self.name, "model": self._model},
        )
        start = time.monotonic()
        wall_deadline = (
            asyncio.get_running_loop().time() + self._budget_limits.max_wall_seconds
        )
        tracker = SemanticToolResultTracker()
        budget_tracker = ToolBudgetTracker(self._budget_limits, start_time=start)
        resource_attempts = 0
        resource_request_id = uuid4().hex

        async def await_with_wall_deadline(awaitable: Any) -> Any:
            wall_timeout = asyncio.timeout_at(wall_deadline)
            try:
                async with wall_timeout:
                    return await awaitable
            except TimeoutError as exc:
                if not wall_timeout.expired():
                    raise
                report = budget_tracker.build_exhausted_report("wall_seconds")
                raise DeepSeekProviderError(
                    "tool_budget_exhausted",
                    "Tool budget exhausted: wall_seconds",
                    response_debug=report,
                ) from exc

        try:
            while True:
                exhausted = budget_tracker.check_before_round()
                if exhausted:
                    report = budget_tracker.build_exhausted_report(exhausted)
                    raise DeepSeekProviderError(
                        "tool_budget_exhausted",
                        f"Tool budget exhausted: {exhausted}",
                        response_debug=report,
                    )
                budget_tracker.begin_round()

                definitions: tuple[ToolDefinition, ...] = tuple(
                    registry.available_tool_definitions()
                )
                tool_context = [
                    definition.descriptor.model_dump()
                    for definition in definitions
                ]
                builder = ContextTemplateBuilder(
                    context,
                    tool_context=tool_context,
                    child_agent_results=child_agent_results,
                    run_id=self._run_id,
                    node_id=self._node_id,
                )
                tools = build_openai_function_tools(definitions)
                request_messages = copy.deepcopy([
                    *builder.build_messages(),
                    *messages,
                ])
                try:
                    request_token_count = int(
                        self._request_tokenizer.count_request(
                            messages=request_messages,
                            tools=tools,
                        )
                    )
                except DeepSeekTokenizerError as exc:
                    log_event(
                        "deepseek_context_budget_checked",
                        "failed",
                        run_id=policy.run_id,
                        node_id=policy.node_id,
                        detail={
                            "provider": self.name,
                            "model": self._model,
                            "error_code": str(exc).split(":", 1)[0],
                        },
                    )
                    raise DeepSeekProviderError(
                        "context_tokenizer_failed",
                        "DeepSeek request tokenization failed",
                    ) from exc
                budget_status = (
                    "completed"
                    if request_token_count <= self._max_context_tokens
                    else "blocked"
                )
                log_event(
                    "deepseek_context_budget_checked",
                    budget_status,
                    run_id=policy.run_id,
                    node_id=policy.node_id,
                    detail={
                        "provider": self.name,
                        "model": self._model,
                        "token_count": request_token_count,
                        "max_context_tokens": self._max_context_tokens,
                    },
                )
                if request_token_count > self._max_context_tokens:
                    raise DeepSeekProviderError(
                        "context_window_budget_exceeded",
                        "DeepSeek request exceeds the protected context budget",
                    )
                response = await await_with_wall_deadline(
                    self._client.chat_completion(
                        messages=request_messages,
                        model=self._model,
                        tools=tools,
                        timeout_seconds=self._timeout_seconds,
                        response_format=(
                            {"type": "json_object"}
                            if context.role == "mapping"
                            else None
                        ),
                    )
                )
                duration_ms = int((time.monotonic() - start) * 1000)
                self._record_generation(
                    request_messages=request_messages,
                    tools=tools,
                    response=response,
                    duration_ms=duration_ms,
                    run_id=policy.run_id,
                    node_id=policy.node_id,
                )
                choice = (response.get("choices") or [{}])[0]
                finish_reason = choice.get("finish_reason")
                if finish_reason == "insufficient_system_resource":
                    resource_attempts += 1
                    log_event(
                        "deepseek_resource_retry",
                        "failed",
                        run_id=policy.run_id,
                        node_id=policy.node_id,
                        detail={
                            "provider": self.name,
                            "error_code": "insufficient_system_resource",
                            "attempt": resource_attempts,
                            "retryable": True,
                            "request_id": resource_request_id,
                        },
                    )
                    if resource_attempts >= 3:
                        raise UpstreamProviderError(
                            provider=self.name,
                            code="insufficient_system_resource",
                            upstream_status=200,
                            upstream_code="insufficient_system_resource",
                            retryable=True,
                            attempts=resource_attempts,
                            request_id=resource_request_id,
                            interruption_state="response_received",
                        )
                    await asyncio.sleep(0.25 * (2 ** (resource_attempts - 1)))
                    continue
                message = choice.get("message") or {}
                tool_calls = message.get("tool_calls") or []

                if tool_calls:
                    assistant_tool_message = _assistant_tool_round_message(message)
                    messages.append(assistant_tool_message)
                    self._conversation_events.append({
                        "role": "assistant",
                        "content": str(assistant_tool_message.get("content") or ""),
                        "tool_calls": copy.deepcopy(
                            assistant_tool_message.get("tool_calls") or []
                        ),
                    })
                    for tc in tool_calls:
                        exhausted = budget_tracker.check_before_tool_call()
                        if exhausted:
                            report = budget_tracker.build_exhausted_report(exhausted)
                            raise DeepSeekProviderError(
                                "tool_budget_exhausted",
                                f"Tool budget exhausted: {exhausted}",
                                response_debug=report,
                            )
                        fn = tc.get("function") or {}
                        tool_name = fn.get("name", "")
                        raw_args = fn.get("arguments") or "{}"
                        try:
                            args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                        except json.JSONDecodeError as exc:
                            raise DeepSeekProviderError(
                                "invalid_tool_arguments",
                                f"Cannot parse tool arguments: {exc}",
                            ) from exc
                        result = await await_with_wall_deadline(
                            registry.execute(
                                tool_name,
                                args,
                                tool_call_id=str(tc.get("id", "")),
                            )
                        )
                        tool_content = registry.tool_result_content(result)
                        tool_message = {
                            "role": "tool",
                            "tool_call_id": tc.get("id"),
                            "name": tool_name,
                            "content": tool_content,
                        }
                        messages.append(tool_message)
                        self._conversation_events.append({
                            "role": "tool",
                            "content": tool_content,
                            "tool_result": {
                                "tool_call_id": str(tc.get("id", "")),
                                "tool_name": str(tool_name),
                                "result": to_jsonable_python(result),
                            },
                        })
                        tool_receipts.append(
                            _build_tool_receipt(
                                invocation_id=invocation_id,
                                generation=provider_generation,
                                tool_call_id=str(tc.get("id", "")),
                                tool_name=str(tool_name),
                                arguments=args,
                                result=result,
                            )
                        )
                        budget_tracker.note_tool_result(tool_name, result)
                        budget_tracker.record_tool_call(
                            tool_name=tool_name,
                            args_summary=summarize_tool_args(args),
                        )
                        definition = next(
                            (
                                item
                                for item in definitions
                                if item.name == tool_name
                            ),
                            None,
                        )
                        extra_volatile_fields = tuple(
                            getattr(definition, "volatile_result_fields", ())
                        )
                        observation = tracker.record_result(
                            tool_name,
                            result,
                            extra_volatile_fields=extra_volatile_fields,
                        )
                        if observation.repeated:
                            duration_ms = int((time.monotonic() - start) * 1000)
                            log_event(
                                "deepseek_repeated_tool_result",
                                "blocked",
                                run_id=policy.run_id,
                                node_id=policy.node_id,
                                duration_ms=duration_ms,
                                detail={
                                    "provider": self.name,
                                    "model": self._model,
                                    "tool_name": tool_name,
                                    "streak": observation.streak,
                                    "reason": "repeated_tool_result",
                                    "digest": observation.digest,
                                },
                            )
                            proposal = _blocked_proposal_for_role(
                                context.role,
                                reason="repeated_tool_result",
                                summary=(
                                    "Tool execution stopped because the same semantic "
                                    "result repeated three times."
                                ),
                            )
                            log_event(
                                "deepseek_request_completed",
                                "blocked",
                                run_id=policy.run_id,
                                node_id=policy.node_id,
                                duration_ms=duration_ms,
                                detail={
                                    "provider": self.name,
                                    "model": self._model,
                                    "terminal_status": "blocked",
                                    "reason": "repeated_tool_result",
                                },
                            )
                            return proposal
                    continue

                content = message.get("content")
                if content and str(content).strip():
                    content_str = str(content)
                    try:
                        proposal = parse_proposal_content(content_str)
                    except DeepSeekProviderError as exc:
                        if exc.error_code != "invalid_agent_proposal":
                            raise
                        messages.append({"role": "assistant", "content": content_str})
                        messages.append({
                            "role": "user",
                            "content": (
                                f"Your terminal response is invalid for role {context.role}. "
                                "Return one JSON object that exactly matches the role-specific "
                                "schema in the system message, with terminal_status set to "
                                "completed or blocked. "
                                f"Validation error: {exc}"
                            ),
                        })
                        log_event(
                            "deepseek_terminal_repair_requested",
                            "completed",
                            run_id=policy.run_id,
                            node_id=policy.node_id,
                            detail={
                                "error_code": exc.error_code,
                                "finish_reason": finish_reason,
                                **exc.response_debug,
                            },
                        )
                        continue
                    _validate_proposal(
                        proposal,
                        context,
                        tool_receipts=tool_receipts,
                        invocation_id=invocation_id,
                        generation=provider_generation,
                        model_content=content_str,
                    )
                    duration_ms = int((time.monotonic() - start) * 1000)
                    log_event(
                        "deepseek_final_proposal_parsed",
                        "completed",
                        run_id=policy.run_id,
                        node_id=policy.node_id,
                        duration_ms=duration_ms,
                        detail={
                            "provider": self.name,
                            "model": self._model,
                            "finish_reason": finish_reason,
                            "terminal_status": proposal.terminal_status,
                            "token_usage": response.get("usage"),
                        },
                    )
                    log_event(
                        "deepseek_request_completed",
                        "completed",
                        run_id=policy.run_id,
                        node_id=policy.node_id,
                        duration_ms=duration_ms,
                        detail={"provider": self.name, "model": self._model},
                    )
                    return proposal

                messages.append({
                    "role": "assistant",
                    "content": "" if content is None else str(content),
                })
                messages.append({
                    "role": "user",
                    "content": (
                        f"Your terminal response is empty for role {context.role}. Return one "
                        "JSON object that exactly matches the role-specific schema in the "
                        "system message, with terminal_status set to completed or blocked."
                    ),
                })
                log_event(
                    "deepseek_terminal_repair_requested",
                    "completed",
                    run_id=policy.run_id,
                    node_id=policy.node_id,
                    detail={"error_code": "invalid_agent_proposal", "reason": "empty_content"},
                )
                continue

        except asyncio.CancelledError:
            duration_ms = int((time.monotonic() - start) * 1000)
            log_event(
                "deepseek_request_cancelled",
                "failed",
                run_id=policy.run_id,
                node_id=policy.node_id,
                duration_ms=duration_ms,
                detail={
                    "error_code": "cancelled",
                    "provider": self.name,
                    "model": self._model,
                },
            )
            raise
        except DeepSeekProviderError as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            log_event(
                "deepseek_final_proposal_invalid",
                "failed",
                run_id=policy.run_id,
                node_id=policy.node_id,
                duration_ms=duration_ms,
                detail={
                    "provider": self.name,
                    "model": self._model,
                    "error_code": exc.error_code,
                },
            )
            raise
        except UpstreamProviderError as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            log_event(
                "deepseek_request_failed",
                "failed",
                run_id=policy.run_id,
                node_id=policy.node_id,
                duration_ms=duration_ms,
                detail={
                    "provider": self.name,
                    "model": self._model,
                    "error_code": exc.code,
                    "http_status": exc.upstream_status,
                    "attempts": exc.attempts,
                    "request_id": exc.request_id,
                    "retryable": exc.retryable,
                },
            )
            raise
        except TimeoutError as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            log_event(
                "deepseek_request_failed",
                "failed",
                run_id=policy.run_id,
                node_id=policy.node_id,
                duration_ms=duration_ms,
                detail={"error_code": "deepseek_timeout", "provider": self.name, "model": self._model},
            )
            raise DeepSeekProviderError("deepseek_timeout") from exc
        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            log_event(
                "deepseek_request_failed",
                "failed",
                run_id=policy.run_id,
                node_id=policy.node_id,
                duration_ms=duration_ms,
                detail={"error_code": type(exc).__name__, "provider": self.name, "model": self._model},
            )
            raise DeepSeekProviderError(type(exc).__name__, str(exc)) from exc

    def _record_generation(
        self,
        *,
        request_messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        response: dict[str, Any],
        duration_ms: int,
        run_id: str | None,
        node_id: str | None,
        name: str = "model.generation",
        prompt_name: str = "node_agent.context_template",
    ) -> None:
        """Record each actual model request with full prompt, tools, and response."""
        get_observability().record_generation(
            name=name,
            model=self._model,
            input_summary={
                "messages": request_messages,
                "tools": tools,
                "messages_count": len(request_messages),
                "tools_count": len(tools),
            },
            output_summary=response,
            usage=response.get("usage") if isinstance(response.get("usage"), dict) else {},
            duration_ms=duration_ms,
            metadata={"run_id": run_id, "node_id": node_id, "provider": self.name},
            prompt_lineage=PromptLineage(
                prompt_name=prompt_name,
                prompt_version="v1",
                rendered_messages=request_messages,
            ),
        )


def parse_proposal_content(content: str) -> AgentProposalSchema:
    text = content.strip()
    match = _JSON_FENCE_RE.search(text)
    if match:
        text = match.group(1).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DeepSeekProviderError(
            "invalid_agent_proposal",
            str(exc),
            model_final_response_preview=preview_model_response(content),
        ) from exc
    try:
        return _PROPOSAL_ADAPTER.validate_python(data)
    except ValidationError as exc:
        validation_errors = [
            {
                "location": list(error.get("loc", ())),
                "type": str(error.get("type", "validation_error")),
            }
            for error in exc.errors(
                include_url=False,
                include_context=False,
                include_input=False,
            )[:20]
        ]
        raise DeepSeekProviderError(
            "invalid_agent_proposal",
            str(exc),
            model_final_response_preview=preview_model_response(content),
            response_debug={"validation_errors": validation_errors},
        ) from exc
    except Exception as exc:
        raise DeepSeekProviderError(
            "invalid_agent_proposal",
            str(exc),
            model_final_response_preview=preview_model_response(content),
        ) from exc


def _validate_proposal(
    proposal: AgentProposalSchema,
    context: AgentContext,
    *,
    tool_receipts: list[ProviderToolReceipt],
    invocation_id: str,
    generation: int,
    model_content: str = "",
) -> None:
    preview = preview_model_response(model_content) if model_content else ""
    snap = context.tool_capabilities.get("sandbox", {}) if context.tool_capabilities else {}
    if proposal.role != context.role:
        log_event(
            "provider.role_output_rejected",
            "failed",
            run_id=str(snap.get("run_id")) if snap.get("run_id") is not None else None,
            node_id=str(snap.get("node_id")) if snap.get("node_id") is not None else None,
            detail={
                "error_code": "invalid_agent_proposal",
                "expected_role": context.role,
                "actual_role": proposal.role,
            },
        )
        raise DeepSeekProviderError(
            "invalid_agent_proposal",
            f"Proposal role {proposal.role!r} does not match context role {context.role!r}",
            model_final_response_preview=preview,
        )

    if not isinstance(proposal, ExecutingProposalSchema):
        return

    file_patches = [fp.model_dump() for fp in proposal.file_patches]
    path_errors = ProposalPathValidator.validate(file_patches, context.allowed_files)
    if path_errors:
        raise DeepSeekProviderError(
            "PathBoundaryError",
            "; ".join(path_errors),
            model_final_response_preview=preview,
        )

    cmd_errors = validate_proposal_tests_to_run(proposal, snap, context.tests)
    if cmd_errors:
        raise DeepSeekProviderError(
            "CommandPolicyError",
            "; ".join(cmd_errors),
            model_final_response_preview=preview,
        )

    evidence_errors = validate_execution_evidence(
        proposal,
        tool_receipts,
        invocation_id=invocation_id,
        generation=generation,
    )
    if evidence_errors:
        log_event(
            "provider.execution_evidence_rejected",
            "failed",
            run_id=str(snap.get("run_id")) if snap.get("run_id") is not None else None,
            node_id=str(snap.get("node_id")) if snap.get("node_id") is not None else None,
            detail={
                "error_code": "invalid_agent_proposal",
                "error_count": len(evidence_errors),
                "generation": generation,
            },
        )
        raise DeepSeekProviderError(
            "invalid_agent_proposal",
            "; ".join(evidence_errors),
            model_final_response_preview=preview,
        )


def _provider_invocation_identity(context: AgentContext) -> tuple[str, int]:
    sandbox = context.tool_capabilities.get("sandbox", {}) if context.tool_capabilities else {}
    raw_identity = next(
        (
            sandbox.get(key)
            for key in (
                "provider_invocation_id",
                "attempt_id",
                "parent_turn_id",
                "turn_id",
                "run_id",
            )
            if sandbox.get(key) is not None
        ),
        "unknown",
    )
    raw_generation = sandbox.get(
        "provider_generation",
        sandbox.get("generation", 0),
    )
    try:
        generation = int(raw_generation)
    except (TypeError, ValueError):
        generation = 0
    return str(raw_identity), generation


def _build_tool_receipt(
    *,
    invocation_id: str,
    generation: int,
    tool_call_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
) -> ProviderToolReceipt:
    raw_exit_code = result.get("exit_code")
    exit_code = (
        int(raw_exit_code)
        if isinstance(raw_exit_code, int) and not isinstance(raw_exit_code, bool)
        else None
    )
    return ProviderToolReceipt(
        invocation_id=invocation_id,
        generation=generation,
        tool_call_id=tool_call_id.strip(),
        tool_name=tool_name,
        normalized_arguments=copy.deepcopy(arguments),
        normalized_command=(
            normalize_tool_command(arguments.get("command"))
            if tool_name == "run_command" and "command" in arguments
            else None
        ),
        result_status=str(result.get("status", "")),
        exit_code=exit_code,
    )


def _blocked_proposal_for_role(
    role: RuntimeRoleLiteral,
    *,
    reason: str,
    summary: str,
) -> AgentProposalSchema:
    common = {
        "terminal_status": "blocked",
        "reason": reason,
        "summary": summary,
    }
    if role == "planning":
        return PlanningProposalSchema(
            role=role,
            orchestration_summary=summary,
            child_attempt_ids=[],
            **common,
        )
    if role == "mapping":
        return MappingProposalSchema(
            role=role,
            annotations=[],
            evidence_refs=[],
            **common,
        )
    if role == "executing":
        return ExecutingProposalSchema(
            role=role,
            file_patches=[],
            tests_to_run=[],
            evidence_refs=[],
            **common,
        )
    return SidecarProposalSchema(
        role=role,
        findings=[],
        evidence_refs=[],
        **common,
    )

