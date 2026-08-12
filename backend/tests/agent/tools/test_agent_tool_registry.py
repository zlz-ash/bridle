from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from bridle.agent.runtime.authorization import (
    AgentAuthorizationService,
    AgentIdentity,
    AgentRole,
    ResourceScope,
    RuntimeAuthorizationContext,
    ToolGrant,
)
from bridle.agent.safety.sandbox_policy import SandboxPolicy
from bridle.agent.tools.catalog import TOOL_DEFINITIONS
from bridle.agent.tools.registry import AgentToolRegistry
from bridle.agent.tools.sandboxed_executor import SandboxedToolExecutor


class _ContainerBackend:
    def __init__(
        self,
        *,
        node_id: str = "node-registry",
        module_id: str = "module-registry",
        write_set: list[str] | None = None,
        readonly_files: list[str] | None = None,
        network_allowed: bool = False,
        boundary_fingerprint: str = "boundary-1",
    ) -> None:
        self.calls: list[str] = []
        self.node_id = node_id
        self.module_id = module_id
        self.write_set = list(write_set or [])
        self.readonly_files = list(readonly_files or [])
        self.network_allowed = network_allowed
        self.boundary_fingerprint = boundary_fingerprint

    async def run_command(self, command: str, *, policy: SandboxPolicy) -> dict:
        self.calls.append(command)
        return {"status": "completed", "exit_code": 0, "command": command}

    def authorization_boundary(self) -> dict:
        return {
            "candidate_id": "candidate-1",
            "node_id": self.node_id,
            "module_id": self.module_id,
            "write_set": list(self.write_set),
            "readonly_files": list(self.readonly_files),
            "network_allowed": self.network_allowed,
            "boundary_fingerprint": self.boundary_fingerprint,
        }


def _authorization_context(
    tool_names: set[str],
    *,
    resource_scopes: tuple[ResourceScope, ...] | None = None,
    decision_logger: Callable[[Mapping[str, object]], None] | None = None,
    derived: bool = False,
) -> RuntimeAuthorizationContext:
    service = AgentAuthorizationService(decision_logger=decision_logger)
    grant = service.resolve(
        identity=AgentIdentity(
            principal_id="agent-1",
            role=AgentRole.IMPLEMENTER,
            project_id="project-1",
            session_id="session-1",
            run_id="run-registry",
            agent_id="agent-1",
        ),
        policy_version="registry-test-v1",
        resource_scopes=resource_scopes
        or (
            ResourceScope(
                "agent_run",
                frozenset({"execute_command", "report", "dispatch"}),
            ),
            ResourceScope(
                "map_revision",
                frozenset({"read", "propose"}),
            ),
            ResourceScope(
                "plan_operation",
                frozenset({"write", "execute"}),
            ),
            ResourceScope(
                "candidate",
                frozenset({"execute"}),
                (("candidate_id", "candidate-1"),),
            ),
        ),
        tool_grants=tuple(ToolGrant(name) for name in sorted(tool_names)),
    )
    if derived:
        grant = service.derive(
            grant,
            identity=grant.identity,
            resource_scopes=grant.resource_scopes,
            tool_grants=grant.tool_grants,
            skill_grants=grant.skill_grants,
            budget_grant=grant.budget_grant,
        )
    return RuntimeAuthorizationContext(
        authorization_service=service,
        grant=grant,
        project_id="project-1",
        session_id="session-1",
        agent_id="agent-1",
        generation=1,
        candidate_tool_ids=frozenset(tool_names),
        trace_id="trace-registry",
        turn_id="turn-registry",
        node_id="node-registry",
    )


def _registry(
    root: Path,
    *,
    authorized: bool = True,
    tool_names: set[str] | None = None,
    resource_scopes: tuple[ResourceScope, ...] | None = None,
    decision_logger: Callable[[Mapping[str, object]], None] | None = None,
    derived_authorization: bool = False,
    test_backend: _ContainerBackend | None = None,
    **kwargs,
) -> AgentToolRegistry:
    policy = SandboxPolicy.for_run(
        run_id="run-registry",
        node_id="node-registry",
        workspace_root=root,
        allowed_files=[],
        node_tests=[],
        network_allowed=False,
    )
    handlers = kwargs.get("runtime_handlers") or {}
    names = tool_names or {"run_command", "report_blocked", *handlers}
    role_capabilities = kwargs.pop(
        "role_capabilities",
        {name: {"allowed": True} for name in names},
    )
    return AgentToolRegistry(
        SandboxedToolExecutor(
            policy,
            test_backend=test_backend or _ContainerBackend(),
        ),
        authorization_context=(
            _authorization_context(
                names,
                resource_scopes=resource_scopes,
                decision_logger=decision_logger,
                derived=derived_authorization,
            )
            if authorized
            else None
        ),
        sandbox_attributes={
            "candidate_id": "candidate-1",
            "module_id": "module-registry",
            "boundary_fingerprint": "boundary-1",
        },
        role_capabilities=role_capabilities,
        **kwargs,
    )


def test_registry_describes_only_the_minimal_model_tool_set() -> None:
    assert [item.name for item in AgentToolRegistry.tool_descriptors()] == [
        "run_command",
        "report_blocked",
        "read_project_map",
        "patch_plan_nodes",
        "execute_plan_node",
        "propose_semantic_annotation",
        "dispatch_child_agent",
        "await_child_result",
    ]
    assert AgentToolRegistry.tool_descriptors() == [
        definition.descriptor
        for definition in TOOL_DEFINITIONS
    ]


@pytest.mark.asyncio
async def test_registry_executes_arbitrary_container_command(test_workspace: Path) -> None:
    result = await _registry(test_workspace).execute(
        "run_command",
        {"command": "python -V"},
        tool_call_id="tool-1",
    )

    assert result["status"] == "completed"
    assert result["exit_code"] == 0
    assert result["category"] == "success"


@pytest.mark.asyncio
async def test_registry_rejects_invalid_or_unknown_calls(test_workspace: Path) -> None:
    registry = _registry(test_workspace)

    invalid = await registry.execute("run_command", {}, tool_call_id="tool-2")
    unknown = await registry.execute("obsolete_tool", {}, tool_call_id="tool-3")

    assert invalid["error_code"] == "invalid_tool_arguments"
    assert invalid["category"] == "argument"
    assert unknown["error_code"] == "unknown_tool"
    assert unknown["category"] == "argument"


@pytest.mark.asyncio
async def test_runtime_handler_reuses_registry_dispatch(test_workspace: Path) -> None:
    async def execute_node(arguments: dict) -> dict:
        return {
            "status": "completed",
            "node_id": arguments["node_id"],
            "wait_id": "wait-1",
            "state": "waiting",
        }

    registry = _registry(
        test_workspace,
        runtime_handlers={"execute_plan_node": execute_node},
    )

    result = await registry.execute(
        "execute_plan_node",
        {"node_id": "node-1"},
        tool_call_id="tool-4",
    )

    assert result["status"] == "completed"
    assert result["node_id"] == "node-1"
    assert result["wait_id"] == "wait-1"


@pytest.mark.asyncio
async def test_role_capability_denial_precedes_dispatch(test_workspace: Path) -> None:
    registry = _registry(
        test_workspace,
        role_capabilities={"run_command": {"allowed": False}},
    )

    result = await registry.execute(
        "run_command",
        {"command": "python -V"},
        tool_call_id="tool-5",
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "role_capability_denied"


@pytest.mark.asyncio
async def test_missing_role_capability_rule_is_hidden_and_denied(
    test_workspace: Path,
) -> None:
    calls: list[dict] = []
    events: list[dict[str, object]] = []

    async def read_map(arguments: dict) -> dict:
        calls.append(arguments)
        return {"status": "completed"}

    registry = _registry(
        test_workspace,
        tool_names={"read_project_map"},
        runtime_handlers={"read_project_map": read_map},
        role_capabilities={},
        decision_logger=lambda event: events.append(dict(event)),
    )

    assert registry.available_tool_definitions() == ()
    result = await registry.execute(
        "read_project_map",
        {"layer": "plan"},
        tool_call_id="tool-missing-role-rule",
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "role_capability_denied"
    assert result["decision_id"] == events[0]["decision_id"]
    assert calls == []
    assert len(events) == 1
    assert events[0]["event"] == "runtime.authorization_decision"
    assert events[0]["allowed"] is False
    assert events[0]["reason"] == "role_capability_denied"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_error"),
    [
        ("unknown_tool", "unknown_tool"),
        ("invalid_arguments", "invalid_tool_arguments"),
        ("role_denied", "role_capability_denied"),
        ("context_mismatch", "runtime_authorization_context_mismatch"),
    ],
)
async def test_registry_preflight_denials_emit_one_redacted_authorization_decision(
    test_workspace: Path,
    case: str,
    expected_error: str,
) -> None:
    events: list[dict[str, object]] = []
    registry = _registry(
        test_workspace,
        role_capabilities=(
            {"report_blocked": {"allowed": False}}
            if case == "role_denied"
            else {"report_blocked": {"allowed": True}}
        ),
        decision_logger=lambda event: events.append(dict(event)),
    )
    tool_name = "obsolete_tool" if case == "unknown_tool" else "report_blocked"
    explicit_context = None
    if case == "context_mismatch":
        explicit_context = _authorization_context({"report_blocked"})
    arguments = (
        {}
        if case == "invalid_arguments"
        else {"reason": "do not log this secret"}
    )

    result = await registry.execute(
        tool_name,
        arguments,
        tool_call_id="do-not-log-this-call-id",
        authorization_context=explicit_context,
    )

    assert result["status"] == "failed"
    assert result["error_code"] == expected_error
    assert len(events) == 1
    assert result["decision_id"] == events[0]["decision_id"]
    assert events[0]["event"] == "runtime.authorization_decision"
    assert events[0]["allowed"] is False
    assert events[0]["reason"] == expected_error
    serialized = str(events)
    assert "do not log this secret" not in serialized
    assert "do-not-log-this-call-id" not in serialized


@pytest.mark.asyncio
async def test_authorization_service_denial_is_not_logged_twice(
    test_workspace: Path,
) -> None:
    calls: list[dict] = []
    events: list[dict[str, object]] = []

    async def read_map(arguments: dict) -> dict:
        calls.append(arguments)
        return {"status": "completed"}

    registry = _registry(
        test_workspace,
        tool_names={"read_project_map"},
        runtime_handlers={"read_project_map": read_map},
        resource_scopes=(
            ResourceScope("agent_run", frozenset({"report"})),
        ),
        decision_logger=lambda event: events.append(dict(event)),
    )

    result = await registry.execute(
        "read_project_map",
        {"layer": "plan"},
        tool_call_id="tool-resource-denied-once",
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "default_deny"
    assert result["decision_id"] == events[0]["decision_id"]
    assert calls == []
    assert len(events) == 1
    assert events[0]["reason"] == "default_deny"


@pytest.mark.asyncio
async def test_read_project_map_audit_records_layer_and_mode(
    test_workspace: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    events: list[dict[str, object]] = []

    async def read_map(arguments: dict) -> dict:
        return {"status": "completed", **arguments}

    registry = _registry(
        test_workspace,
        tool_names={"read_project_map"},
        runtime_handlers={"read_project_map": read_map},
        decision_logger=lambda event: events.append(dict(event)),
    )
    caplog.set_level("INFO", logger="bridle")

    result = await registry.execute(
        "read_project_map",
        {"layer": "semantic", "mode": "search", "query": "module"},
        tool_call_id="tool-map-audit",
    )

    assert result["status"] == "completed"
    context = registry._authorization_context
    assert context is not None
    request = registry._resource_requests(
        "read_project_map",
        {"layer": "semantic", "mode": "search"},
        context,
    )[0]
    assert dict(request.attributes)["layer"] == "semantic"
    assert dict(request.attributes)["mode"] == "search"
    tool_logs = [
        record
        for record in caplog.records
        if getattr(record, "action", "").startswith("deepseek_tool_call_")
    ]
    assert len(tool_logs) == 2
    assert all(record.detail["layer"] == "semantic" for record in tool_logs)
    assert all(record.detail["mode"] == "search" for record in tool_logs)


@pytest.mark.asyncio
async def test_run_command_visibility_is_log_free_and_execution_logs_once(
    test_workspace: Path,
) -> None:
    events: list[dict[str, object]] = []
    backend = _ContainerBackend()
    registry = _registry(
        test_workspace,
        decision_logger=lambda event: events.append(dict(event)),
        derived_authorization=True,
        test_backend=backend,
    )

    visible = registry.available_tool_definitions()

    assert [definition.name for definition in visible] == [
        "run_command",
        "report_blocked",
    ]
    assert events == []

    result = await registry.execute(
        "run_command",
        {"command": "python -V"},
        tool_call_id="tool-run-command-once",
    )

    assert result["status"] == "completed"
    assert backend.calls == ["python -V"]
    assert len(events) == 1
    assert events[0]["event"] == "runtime.authorization_decision"
    assert events[0]["tool"] == "run_command"
    assert events[0]["trace_id"] == "trace-registry"
    assert events[0]["turn_id"] == "turn-registry"
    assert events[0]["run_id"] == "run-registry"
    assert events[0]["generation"] == 1


@pytest.mark.asyncio
async def test_run_command_resource_denial_logs_once_without_dispatch(
    test_workspace: Path,
) -> None:
    events: list[dict[str, object]] = []
    backend = _ContainerBackend()
    registry = _registry(
        test_workspace,
        resource_scopes=(
            ResourceScope("agent_run", frozenset({"execute_command"})),
        ),
        decision_logger=lambda event: events.append(dict(event)),
        derived_authorization=True,
        test_backend=backend,
    )

    result = await registry.execute(
        "run_command",
        {"command": "python -V"},
        tool_call_id="tool-run-command-denied-once",
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "default_deny"
    assert result["decision_id"] == events[0]["decision_id"]
    assert backend.calls == []
    assert len(events) == 1
    assert events[0]["allowed"] is False
    assert events[0]["reason"] == "default_deny"
    assert events[0]["tool"] == "run_command"
    assert events[0]["trace_id"] == "trace-registry"
    assert events[0]["turn_id"] == "turn-registry"
    assert events[0]["run_id"] == "run-registry"
    assert events[0]["generation"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary_overrides",
    [
        pytest.param({"write_set": ["outside.py"]}, id="write-set"),
        pytest.param({"readonly_files": ["outside.py"]}, id="readonly-files"),
        pytest.param({"network_allowed": True}, id="network"),
        pytest.param({"node_id": "different-node"}, id="node-id"),
        pytest.param({"module_id": "different-module"}, id="module-id"),
        pytest.param(
            {"boundary_fingerprint": "different-boundary"},
            id="boundary-fingerprint",
        ),
    ],
)
async def test_run_command_structural_boundary_mismatch_is_hidden_and_denied(
    test_workspace: Path,
    boundary_overrides: dict,
) -> None:
    events: list[dict[str, object]] = []
    backend = _ContainerBackend(**boundary_overrides)
    registry = _registry(
        test_workspace,
        decision_logger=lambda event: events.append(dict(event)),
        derived_authorization=True,
        test_backend=backend,
    )

    assert "run_command" not in {
        definition.name for definition in registry.available_tool_definitions()
    }
    assert events == []

    result = await registry.execute(
        "run_command",
        {"command": "python -V"},
        tool_call_id="tool-run-command-boundary-mismatch",
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "candidate_authorization_boundary_mismatch"
    assert result["decision_id"] == events[0]["decision_id"]
    assert backend.calls == []
    assert len(events) == 1
    assert events[0]["tool"] == "run_command"
    assert events[0]["reason"] == "candidate_authorization_boundary_mismatch"
    assert events[0]["trace_id"] == "trace-registry"
    assert events[0]["turn_id"] == "turn-registry"
    assert events[0]["run_id"] == "run-registry"
    assert events[0]["generation"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("turn_id", "node_id"),
    [
        ("different-turn", "node-registry"),
        (None, "different-node"),
    ],
)
async def test_bound_registry_rejects_stale_turn_or_node_context_before_handler(
    test_workspace: Path,
    turn_id: str | None,
    node_id: str,
) -> None:
    calls: list[dict] = []
    events: list[dict[str, object]] = []

    async def read_map(arguments: dict) -> dict:
        calls.append(arguments)
        return {"status": "completed"}

    registry = _registry(
        test_workspace,
        tool_names={"read_project_map"},
        runtime_handlers={"read_project_map": read_map},
        decision_logger=lambda event: events.append(dict(event)),
    )
    bound = registry._authorization_context
    assert bound is not None
    explicit_grant = bound.authorization_service.derive(
        bound.grant,
        identity=bound.grant.identity,
        resource_scopes=bound.grant.resource_scopes,
        tool_grants=bound.grant.tool_grants,
        skill_grants=bound.grant.skill_grants,
        budget_grant=bound.grant.budget_grant,
    )
    explicit = RuntimeAuthorizationContext(
        authorization_service=bound.authorization_service,
        grant=explicit_grant,
        project_id=bound.project_id,
        session_id=bound.session_id,
        agent_id=bound.agent_id,
        generation=bound.generation,
        candidate_tool_ids=bound.candidate_tool_ids,
        turn_id=turn_id,
        node_id=node_id,
    )

    result = await registry.execute(
        "read_project_map",
        {"layer": "plan"},
        tool_call_id="tool-stale-turn-or-node",
        authorization_context=explicit,
    )

    assert result["status"] == "failed"
    assert result["error_code"] == "runtime_authorization_context_mismatch"
    assert result["decision_id"] == events[0]["decision_id"]
    assert calls == []
    assert len(events) == 1
    assert events[0]["reason"] == "runtime_authorization_context_mismatch"


def test_registry_rejects_handlers_outside_the_catalog(
    test_workspace: Path,
) -> None:
    with pytest.raises(ValueError, match="unknown_runtime_tool_handlers"):
        _registry(
            test_workspace,
            runtime_handlers={"legacy_tool": lambda _: {}},
        )


@pytest.mark.asyncio
async def test_pydantic_validation_precedes_runtime_handler(
    test_workspace: Path,
) -> None:
    calls: list[dict] = []

    async def execute_node(arguments: dict) -> dict:
        calls.append(arguments)
        return {"status": "completed"}

    registry = _registry(
        test_workspace,
        runtime_handlers={"execute_plan_node": execute_node},
    )
    result = await registry.execute(
        "execute_plan_node",
        {"node_id": "node-1", "unexpected": True},
        tool_call_id="tool-validation",
    )

    assert result["error_code"] == "invalid_tool_arguments"
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"node_id": "node-1"},
        {"node_id": "node-1", "target_role": "reviewing"},
    ],
)
async def test_registry_rejects_invalid_dispatch_role_before_handler(
    test_workspace: Path,
    arguments: dict[str, str],
) -> None:
    calls: list[dict] = []

    async def dispatch_child(dispatch_arguments: dict) -> dict:
        calls.append(dispatch_arguments)
        return {"status": "queued", "attempt_id": "attempt-1"}

    registry = _registry(
        test_workspace,
        runtime_handlers={"dispatch_child_agent": dispatch_child},
    )
    result = await registry.execute(
        "dispatch_child_agent",
        arguments,
        tool_call_id="tool-dispatch-validation",
    )

    assert result["error_code"] == "invalid_tool_arguments"
    assert calls == []


@pytest.mark.asyncio
async def test_registry_requires_turn_authorization(
    test_workspace: Path,
) -> None:
    result = await _registry(
        test_workspace,
        authorized=False,
    ).execute(
        "report_blocked",
        {"reason": "missing"},
        tool_call_id="tool-no-auth",
    )

    assert result["error_code"] == "runtime_turn_authorization_required"


@pytest.mark.asyncio
async def test_registry_reauthorizes_after_revocation(
    test_workspace: Path,
) -> None:
    registry = _registry(test_workspace)
    context = registry._authorization_context
    assert context is not None
    assert [item.name for item in registry.available_tool_definitions()] == [
        "run_command",
        "report_blocked",
    ]

    context.grant.revocation.revoke()

    assert registry.available_tool_definitions() == ()
    result = await registry.execute(
        "report_blocked",
        {"reason": "revoked"},
        tool_call_id="tool-revoked",
    )
    assert result["error_code"] == "grant_revoked"


@pytest.mark.asyncio
async def test_resource_denial_prevents_handler_start(
    test_workspace: Path,
) -> None:
    calls: list[dict] = []

    async def read_map(arguments: dict) -> dict:
        calls.append(arguments)
        return {"status": "completed"}

    registry = _registry(
        test_workspace,
        runtime_handlers={"read_project_map": read_map},
        resource_scopes=(
            ResourceScope("agent_run", frozenset({"report"})),
        ),
    )
    result = await registry.execute(
        "read_project_map",
        {"layer": "plan"},
        tool_call_id="tool-resource-denied",
    )

    assert result["error_code"] == "default_deny"
    assert calls == []

