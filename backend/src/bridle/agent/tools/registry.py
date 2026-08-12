"""AgentToolRegistry bridge from DeepSeek tool calls to SandboxedToolExecutor."""
from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from pydantic import ValidationError

from bridle.agent.context.types import ToolDescriptor
from bridle.agent.runtime.authorization import (
    AuthorizationRequest,
    RuntimeAuthorizationContext,
)
from bridle.agent.runtime.schemas import AgentContext
from bridle.agent.safety.sandbox_policy import SandboxPolicy
from bridle.agent.tools.catalog import (
    BASE_TOOL_NAMES,
    TOOL_DEFINITIONS,
    TOOL_DEFINITIONS_BY_NAME,
    ToolDefinition,
)
from bridle.agent.tools.proposal_test_validator import resolve_allowed_test_commands
from bridle.agent.tools.sandboxed_executor import SandboxedToolExecutor
from bridle.logging.jsonl import log_event

RuntimeToolHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]

def classify_tool_error(error_code: str, raw: dict[str, Any] | None = None) -> tuple[str, bool]:
    _ARGUMENT_ERRORS = frozenset({
        "invalid_tool_arguments",
        "unknown_tool",
        "InvalidChangeType",
        "InvalidDiff",
    })
    _POLICY_ERRORS = frozenset({
        "PathBoundaryError",
        "CommandPolicyError",
        "NetworkDisabled",
        "FileNotFound",
        "PatchApplyError",
        "AccessRequestRequired",
        "runtime_turn_authorization_required",
        "runtime_authorization_context_mismatch",
        "grant_expired",
        "grant_revoked",
        "invalid_grant_hash",
        "tool_not_granted",
        "role_capability_denied",
        "default_deny",
        "explicit_deny",
        "unknown_resource",
        "candidate_authorization_boundary_missing",
        "candidate_authorization_boundary_mismatch",
    })
    _TIMEOUT_ERRORS = frozenset({
        "TestCommandTimeout",
    })
    _TEST_FAILURE_ERRORS = frozenset({
        "TestCommandFailed",
    })
    if error_code in _ARGUMENT_ERRORS:
        return "argument", False
    if error_code in _POLICY_ERRORS:
        return "policy", False
    if error_code in _TIMEOUT_ERRORS:
        return "runtime_timeout", True
    if error_code in _TEST_FAILURE_ERRORS:
        return "test_failure", True
    if raw and raw.get("timed_out"):
        return "runtime_timeout", True
    if raw and raw.get("results"):
        for r in raw.get("results", []):
            if r.get("policy_rejected"):
                return "policy", False
            if r.get("timed_out"):
                return "runtime_timeout", True
    return "runtime", True


class AgentToolRegistry:
    """Execute registered tools through sandbox policy."""

    def __init__(
        self,
        executor: SandboxedToolExecutor,
        *,
        runtime_handlers: dict[str, RuntimeToolHandler] | None = None,
        role_capabilities: dict[str, Any] | None = None,
        authorization_context: RuntimeAuthorizationContext | None = None,
        sandbox_attributes: dict[str, Any] | None = None,
    ) -> None:
        handlers = dict(runtime_handlers or {})
        runtime_names = {
            definition.name
            for definition in TOOL_DEFINITIONS
            if definition.runtime
        }
        unknown_handlers = sorted(set(handlers) - runtime_names)
        if unknown_handlers:
            raise ValueError(
                "unknown_runtime_tool_handlers: "
                + ", ".join(unknown_handlers)
            )
        self._executor = executor
        self._policy = executor.policy
        self._runtime_handlers = handlers
        self._role_capabilities = dict(role_capabilities or {})
        self._authorization_context = authorization_context
        self._sandbox_attributes = dict(sandbox_attributes or {})

    @classmethod
    def from_context(
        cls,
        context: AgentContext,
        *,
        runtime_handlers: dict[str, RuntimeToolHandler] | None = None,
        test_backend: Any | None = None,
        authorization_context: RuntimeAuthorizationContext | None = None,
    ) -> AgentToolRegistry:
        snap = context.tool_capabilities.get("sandbox", {}) if context.tool_capabilities else {}
        allowed_tests = list(resolve_allowed_test_commands(snap, context.tests))
        policy = SandboxPolicy.for_run(
            run_id=str(snap.get("run_id", "unknown")),
            node_id=str(snap.get("node_id", "unknown")),
            workspace_root=str(snap.get("workspace_root", ".")),
            allowed_files=list(snap.get("allowed_files") or context.allowed_files),
            node_tests=allowed_tests,
            command_timeout_seconds=int(snap.get("command_timeout_seconds", 60)),
            network_allowed=bool(snap.get("network_allowed", False)),
        )
        readonly = snap.get("readonly_files") or []
        if readonly:
            policy = policy.with_readonly_files(frozenset(str(p) for p in readonly))
        backend = test_backend or snap.get("_container_test_backend")
        return cls(
            SandboxedToolExecutor(
                policy,
                test_backend=backend,
            ),
            runtime_handlers=runtime_handlers,
            role_capabilities=context.tool_capabilities,
            authorization_context=authorization_context,
            sandbox_attributes=dict(snap),
        )

    @classmethod
    def tool_descriptors(cls) -> list[ToolDescriptor]:
        return [definition.descriptor for definition in TOOL_DEFINITIONS]

    def available_tool_definitions(
        self,
        authorization_context: RuntimeAuthorizationContext | None = None,
    ) -> tuple[ToolDefinition, ...]:
        context = self._effective_authorization_context(authorization_context)
        if context is None:
            return ()
        if context.authorization_service.grant_status(context.grant) != "allowed":
            return ()
        granted_tools = {
            grant.tool_id
            for grant in context.grant.tool_grants
            if "execute" in grant.actions
        }
        return tuple(
            definition
            for definition in TOOL_DEFINITIONS
            if (
                self._has_implementation(definition)
                and self._role_allows(definition.name)
                and definition.name in context.candidate_tool_ids
                and definition.name in granted_tools
                and (
                    definition.name != "run_command"
                    or context.grant.parent_grant_hash is None
                    or self._authorization_boundary_error(context) is None
                )
            )
        )

    def available_tool_descriptors(
        self,
        authorization_context: RuntimeAuthorizationContext | None = None,
    ) -> list[ToolDescriptor]:
        """List callable tools; handler/capability input exits as the exact provider-visible set."""
        return [
            definition.descriptor
            for definition in self.available_tool_definitions(
                authorization_context,
            )
        ]

    def frozen_copy(self) -> AgentToolRegistry:
        """Detach one runtime generation from later registry mutations."""
        return type(self)(
            self._executor,
            runtime_handlers=dict(self._runtime_handlers),
            role_capabilities=copy.deepcopy(self._role_capabilities),
            authorization_context=self._authorization_context,
            sandbox_attributes=copy.deepcopy(self._sandbox_attributes),
        )

    def _has_implementation(self, definition: ToolDefinition) -> bool:
        return (
            definition.name in BASE_TOOL_NAMES
            or definition.name in self._runtime_handlers
        )

    def _role_allows(self, tool_name: str) -> bool:
        rule = self._role_capabilities.get(tool_name)
        return isinstance(rule, dict) and rule.get("allowed") is True

    def _effective_authorization_context(
        self,
        explicit: RuntimeAuthorizationContext | None,
    ) -> RuntimeAuthorizationContext | None:
        bound = self._authorization_context
        if explicit is None:
            return bound
        if bound is None or explicit is bound:
            return explicit
        if (
            explicit.authorization_service is not bound.authorization_service
            or explicit.project_id != bound.project_id
            or explicit.session_id != bound.session_id
            or explicit.agent_id != bound.agent_id
            or explicit.generation != bound.generation
            or explicit.turn_id != bound.turn_id
            or explicit.node_id != bound.node_id
            or not explicit.candidate_tool_ids <= bound.candidate_tool_ids
            or explicit.grant.parent_grant_hash != bound.grant.grant_hash
        ):
            return None
        return explicit

    async def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        tool_call_id: str,
        authorization_context: RuntimeAuthorizationContext | None = None,
    ) -> dict[str, Any]:
        tool_dimensions = self._tool_log_dimensions(tool_name, arguments)
        log_event(
            "deepseek_tool_call_requested",
            "started",
            run_id=self._policy.run_id,
            node_id=self._policy.node_id,
            detail={
                "tool_name": tool_name,
                "tool_call_id": tool_call_id,
                **tool_dimensions,
            },
        )

        definition = TOOL_DEFINITIONS_BY_NAME.get(tool_name)
        if definition is None or not self._has_implementation(definition):
            decision_id = self._record_preflight_denial(
                tool_name,
                "unknown_tool",
                authorization_context,
            )
            result = self._failure(
                "unknown_tool",
                f"Tool '{tool_name}' is not registered",
                decision_id=decision_id,
            )
            self._log_tool_done(tool_name, tool_call_id, result, tool_dimensions)
            return result

        try:
            validated = definition.arguments_model.model_validate(arguments)
            normalized_arguments = validated.model_dump(mode="python")
        except (ValidationError, ValueError, TypeError) as exc:
            decision_id = self._record_preflight_denial(
                tool_name,
                "invalid_tool_arguments",
                authorization_context,
            )
            result = self._failure(
                "invalid_tool_arguments",
                str(exc),
                decision_id=decision_id,
            )
            self._log_tool_done(tool_name, tool_call_id, result, tool_dimensions)
            return result

        if not self._role_allows(tool_name):
            decision_id = self._record_preflight_denial(
                tool_name,
                "role_capability_denied",
                authorization_context,
            )
            result = self._failure(
                "role_capability_denied",
                "Tool is not allowed for the current project role",
                decision_id=decision_id,
            )
            self._log_tool_done(tool_name, tool_call_id, result, tool_dimensions)
            return result

        context = self._effective_authorization_context(authorization_context)
        if context is None:
            error_code = (
                "runtime_authorization_context_mismatch"
                if authorization_context is not None
                or self._authorization_context is not None
                else "runtime_turn_authorization_required"
            )
            decision_id = self._record_preflight_denial(
                tool_name,
                error_code,
                authorization_context,
            )
            result = self._failure(
                error_code,
                "A valid runtime turn authorization context is required",
                decision_id=decision_id,
            )
            self._log_tool_done(tool_name, tool_call_id, result, tool_dimensions)
            return result

        boundary_resource_requests: tuple[AuthorizationRequest, ...] = ()
        if tool_name == "run_command":
            (
                boundary_error,
                boundary_resource_requests,
            ) = self._run_command_boundary_requests()
            if boundary_error is not None:
                decision_id = self._record_preflight_denial(
                    tool_name,
                    boundary_error,
                    authorization_context,
                )
                result = self._failure(
                    boundary_error,
                    "Candidate execution boundary exceeds the authorized snapshot",
                    decision_id=decision_id,
                )
                self._log_tool_done(tool_name, tool_call_id, result, tool_dimensions)
                return result

        try:
            authorized = await context.authorization_service.execute_tool_authorized(
                context,
                tool_id=tool_name,
                resource_requests=self._resource_requests(
                    tool_name,
                    normalized_arguments,
                    context,
                )
                + boundary_resource_requests,
                continuation=lambda: self._dispatch(
                    tool_name,
                    normalized_arguments,
                ),
            )
            if not authorized.executed:
                raw = {
                    "status": "failed",
                    "error_code": authorized.decision.reason,
                    "message": "Tool authorization denied",
                    "decision_id": authorized.decision.decision_id,
                }
            elif not isinstance(authorized.result, dict):
                raw = {
                    "status": "failed",
                    "error_code": "invalid_tool_result",
                    "message": "Tool handler must return an object",
                }
            else:
                raw = authorized.result
        except (ValidationError, ValueError, TypeError) as exc:
            raw = {
                "status": "failed",
                "error_code": "invalid_tool_arguments",
                "message": str(exc),
            }
        except Exception as exc:
            raw = {
                "status": "failed",
                "error_code": type(exc).__name__,
                "message": str(exc),
            }

        result = self._normalize_tool_result(raw)
        self._log_tool_done(tool_name, tool_call_id, result, tool_dimensions)
        return result

    async def _dispatch(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        handler = self._runtime_handlers.get(tool_name)
        if handler is not None:
            result = await handler(arguments)
            handler_status = result.get("status")
            if handler_status not in {"completed", "failed"}:
                normalized = dict(result)
                if handler_status is not None:
                    normalized["result_status"] = handler_status
                normalized["status"] = "completed"
                return normalized
            return result
        if tool_name == "run_command":
            return await self._executor.run_command(arguments["command"])
        if tool_name == "report_blocked":
            return await self._executor.report_blocked(
                arguments["reason"],
                arguments.get("evidence"),
            )
        return {
            "status": "failed",
            "error_code": "unknown_tool",
            "message": f"Tool '{tool_name}' is not registered",
        }

    def _record_preflight_denial(
        self,
        tool_name: str,
        reason: str,
        explicit_context: RuntimeAuthorizationContext | None,
    ) -> str | None:
        context = self._authorization_context or explicit_context
        if context is None:
            return None
        decision = context.authorization_service.record_tool_denial(
            context.grant,
            tool_id=tool_name,
            reason=reason,
            context=context,
        )
        return decision.decision_id

    def _resource_requests(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        context: RuntimeAuthorizationContext,
    ) -> tuple[AuthorizationRequest, ...]:
        project_id = context.project_id
        if tool_name == "run_command":
            return (
                AuthorizationRequest(
                    "agent_run",
                    "execute_command",
                    self._attributes(
                        project_id=project_id,
                        session_id=context.session_id,
                        agent_id=context.agent_id,
                        generation=context.generation,
                        run_id=self._policy.run_id,
                        node_id=self._policy.node_id,
                        candidate_id=self._sandbox_attributes.get("candidate_id"),
                    ),
                ),
            )
        if tool_name == "report_blocked":
            return (
                AuthorizationRequest(
                    "agent_run",
                    "report",
                    self._attributes(
                        project_id=project_id,
                        session_id=context.session_id,
                        agent_id=context.agent_id,
                        generation=context.generation,
                        run_id=self._policy.run_id,
                        node_id=self._policy.node_id,
                    ),
                ),
            )
        if tool_name == "read_project_map":
            return (
                AuthorizationRequest(
                    "map_revision",
                    "read",
                    self._attributes(
                        project_id=project_id,
                        layer=arguments["layer"],
                        mode=arguments["mode"],
                        node_id=arguments.get("node_id"),
                        wait_id=arguments.get("wait_id"),
                    ),
                ),
            )
        if tool_name == "patch_plan_nodes":
            operation_fields = (
                ("add", "add_nodes"),
                ("update", "update_nodes"),
                ("remove", "remove_node_ids"),
                ("replace", "replace_dependencies"),
            )
            operations = [
                operation
                for operation, field_name in operation_fields
                if arguments.get(field_name)
            ] or ["none"]
            return tuple(
                AuthorizationRequest(
                    "plan_operation",
                    "write",
                    self._attributes(
                        project_id=project_id,
                        operation=operation,
                    ),
                )
                for operation in operations
            )
        if tool_name == "execute_plan_node":
            return (
                AuthorizationRequest(
                    "plan_operation",
                    "execute",
                    self._attributes(
                        project_id=project_id,
                        node_id=arguments["node_id"],
                        candidate_id=self._sandbox_attributes.get("candidate_id"),
                    ),
                ),
            )
        if tool_name == "propose_semantic_annotation":
            return (
                AuthorizationRequest(
                    "map_revision",
                    "propose",
                    self._attributes(
                        project_id=project_id,
                        source_id=arguments["source_id"],
                        seed_id=arguments["seed_id"],
                    ),
                ),
            )
        if tool_name == "dispatch_child_agent":
            return (
                AuthorizationRequest(
                    "agent_run",
                    "dispatch",
                    self._attributes(
                        project_id=project_id,
                        node_id=arguments["node_id"],
                        target_role=arguments["target_role"],
                    ),
                ),
            )
        if tool_name == "await_child_result":
            return (
                AuthorizationRequest(
                    "agent_run",
                    "await",
                    self._attributes(
                        project_id=project_id,
                        attempt_id=arguments["attempt_id"],
                    ),
                ),
            )
        return ()

    @staticmethod
    def _attributes(**values: Any) -> tuple[tuple[str, str], ...]:
        return tuple(
            (name, str(value))
            for name, value in values.items()
            if value is not None and str(value) != ""
        )

    def _authorization_boundary_error(
        self,
        context: RuntimeAuthorizationContext,
    ) -> str | None:
        error, requests = self._run_command_boundary_requests()
        if error is not None:
            return error
        service = context.authorization_service
        if any(
            not service.allows_resource_without_recording(
                context.grant,
                resource_type=request.resource_type,
                action=request.action,
                attributes=dict(request.attributes),
            )
            for request in requests
        ):
            return "candidate_authorization_boundary_mismatch"
        return None

    def _run_command_boundary_requests(
        self,
    ) -> tuple[str | None, tuple[AuthorizationRequest, ...]]:
        boundary = self._executor.authorization_boundary()
        if boundary is None:
            return "candidate_authorization_boundary_missing", ()

        candidate_id = str(boundary.get("candidate_id", "")).strip()
        node_id = str(boundary.get("node_id", "")).strip()
        module_id = str(boundary.get("module_id", "")).strip()
        fingerprint = str(
            boundary.get("boundary_fingerprint", "")
        ).strip()
        write_set = {
            str(path)
            for path in boundary.get("write_set", ())
            if str(path)
        }
        readonly_files = {
            str(path)
            for path in boundary.get("readonly_files", ())
            if str(path)
        }
        policy_writable = set(self._policy.allowed_files) - set(
            self._policy.readonly_files
        )
        expected_candidate_id = str(
            self._sandbox_attributes.get("candidate_id") or ""
        ).strip()
        expected_module_id = str(
            self._sandbox_attributes.get("module_id") or ""
        ).strip()
        expected_fingerprint = str(
            self._sandbox_attributes.get("boundary_fingerprint") or ""
        ).strip()
        if (
            not fingerprint
            or not expected_fingerprint
            or fingerprint != expected_fingerprint
            or not candidate_id
            or candidate_id != expected_candidate_id
            or not node_id
            or node_id != self._policy.node_id
            or not module_id
            or module_id != expected_module_id
            or not write_set <= policy_writable
            or not readonly_files <= set(self._policy.readonly_files)
            or bool(boundary.get("network_allowed"))
            and not self._policy.network_allowed
        ):
            return "candidate_authorization_boundary_mismatch", ()

        resource_requests = [
            AuthorizationRequest(
                "candidate",
                "execute",
                self._attributes(candidate_id=candidate_id),
            ),
            *(
                AuthorizationRequest(
                    "workspace_path",
                    "write",
                    self._attributes(path=path),
                )
                for path in sorted(write_set)
            ),
            *(
                AuthorizationRequest(
                    "workspace_path",
                    "read",
                    self._attributes(path=path),
                )
                for path in sorted(readonly_files)
            ),
        ]
        if boundary.get("network_allowed"):
            resource_requests.append(
                AuthorizationRequest(
                    "network",
                    "access",
                    self._attributes(candidate_id=candidate_id),
                )
            )
        return None, tuple(resource_requests)

    def _failure(
        self,
        error_code: str,
        message: str,
        *,
        decision_id: str | None = None,
    ) -> dict[str, Any]:
        raw: dict[str, Any] = {
            "status": "failed",
            "error_code": error_code,
            "message": message,
        }
        if decision_id is not None:
            raw["decision_id"] = decision_id
        return self._normalize_tool_result(raw)

    def tool_result_content(self, result: dict[str, Any]) -> str:
        """JSON string for DeepSeek role=tool message."""
        return json.dumps(result, ensure_ascii=False, default=str)

    def _normalize_tool_result(self, raw: dict[str, Any]) -> dict[str, Any]:
        status = raw.get("status", "failed")
        out: dict[str, Any] = dict(raw)
        out["status"] = status
        if status == "failed":
            error_code = raw.get("error_code", "")
            category, retryable = classify_tool_error(error_code, raw)
            out.setdefault("category", category)
            out.setdefault("retryable", retryable)
        if status == "completed":
            out.setdefault("category", "success")
            out.setdefault("retryable", False)
        return out

    @staticmethod
    def _tool_log_dimensions(tool_name: str, arguments: Mapping[str, Any]) -> dict[str, str]:
        if tool_name != "read_project_map":
            return {}
        layer = arguments.get("layer")
        mode = arguments.get("mode", "overview")
        dimensions: dict[str, str] = {}
        if layer in {"plan", "semantic", "code"}:
            dimensions["layer"] = str(layer)
        if mode in {"overview", "node", "children", "subgraph", "search", "execution"}:
            dimensions["mode"] = str(mode)
        return dimensions

    def _log_tool_done(
        self,
        tool_name: str,
        tool_call_id: str,
        result: dict[str, Any],
        tool_dimensions: Mapping[str, str] | None = None,
    ) -> None:
        status = result.get("status", "failed")
        action = "deepseek_tool_call_completed" if status == "completed" else "deepseek_tool_call_failed"
        log_event(
            action,
            status,
            run_id=self._policy.run_id,
            node_id=self._policy.node_id,
            detail={
                "tool_name": tool_name,
                "tool_call_id": tool_call_id,
                "error_code": result.get("error_code"),
                "category": result.get("category"),
                "retryable": result.get("retryable"),
                **dict(tool_dimensions or {}),
            },
        )

