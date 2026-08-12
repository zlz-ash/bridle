from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from bridle.agent.context.template import ContextTemplateBuilder
from bridle.agent.providers.deepseek_agent_provider import (
    DeepSeekAgentProvider,
    DeepSeekProviderError,
    parse_proposal_content,
)
from bridle.agent.runtime.authorization import (
    AgentAuthorizationService,
    AgentIdentity,
    AgentRole,
    ResourceScope,
    RuntimeAuthorizationContext,
    ToolGrant,
)
from bridle.agent.runtime.role_policy import RuntimeRole, RuntimeRolePolicy
from bridle.agent.runtime.schemas import AgentContext
from bridle.agent.safety.sandbox_policy import SandboxPolicy
from bridle.agent.tools.catalog import TOOL_DEFINITIONS
from bridle.agent.tools.registry import AgentToolRegistry
from bridle.agent.tools.sandboxed_executor import SandboxedToolExecutor

ROLE_TOOLS: dict[RuntimeRole, set[str]] = {
    "planning": {
        "read_project_map",
        "patch_plan_nodes",
        "dispatch_child_agent",
        "await_child_result",
        "report_blocked",
    },
    "mapping": {
        "read_project_map",
        "propose_semantic_annotation",
        "report_blocked",
    },
    "executing": {
        "read_project_map",
        "run_command",
        "execute_plan_node",
        "report_blocked",
    },
    "sidecar": {"read_project_map", "report_blocked"},
}

ROLE_PROMPT_MARKERS: dict[RuntimeRole, tuple[str, ...]] = {
    "planning": ("planning", "orchestration_summary", "child_attempt_ids"),
    "mapping": ("mapping", "annotations", "evidence_refs", "blind_spot_decisions"),
    "executing": ("executing", "file_patches", "tests_to_run"),
    "sidecar": ("sidecar", "findings", "evidence_refs"),
}


class _ScriptedClient:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = iter(responses)
        self.requests: list[dict[str, Any]] = []

    async def chat_completion(self, **kwargs: Any) -> dict[str, Any]:
        self.requests.append(kwargs)
        return next(self._responses)


class _CommandBackend:
    def __init__(
        self,
        results: Mapping[str, tuple[str, int]] | None = None,
    ) -> None:
        self.results = dict(results or {})
        self.calls: list[str] = []

    async def run_command(
        self,
        command: str,
        *,
        policy: SandboxPolicy,
    ) -> dict[str, Any]:
        del policy
        self.calls.append(command)
        status, exit_code = self.results.get(command, ("completed", 0))
        return {
            "status": status,
            "exit_code": exit_code,
            "command": command,
        }

    def authorization_boundary(self) -> dict[str, Any]:
        return {
            "candidate_id": "candidate-role-contract",
            "node_id": "node-role-contract",
            "module_id": "module-role-contract",
            "write_set": [],
            "readonly_files": [],
            "network_allowed": False,
            "boundary_fingerprint": "boundary-role-contract",
        }


def _context(
    root: Path,
    *,
    role: RuntimeRole,
    tests: list[str] | None = None,
    invocation_id: str = "attempt-current",
    generation: int = 1,
) -> AgentContext:
    allowed_tests = list(tests or ["echo ok"])
    sandbox = {
        "run_id": invocation_id,
        "node_id": "node-role-contract",
        "workspace_root": str(root),
        "allowed_files": ["src/a.py"],
        "allowed_test_commands": allowed_tests,
        "network_allowed": False,
        "provider_invocation_id": invocation_id,
        "provider_generation": generation,
    }
    return AgentContext(
        role=role,
        instruction="Complete only the assigned role responsibility.",
        node={"id": "node-role-contract", "goal": "verify role contract"},
        allowed_files=["src/a.py"],
        tests=allowed_tests,
        metrics={},
        constraints={},
        review_checks=[],
        expected_outputs={},
        accessible_context={},
        tool_capabilities={
            **RuntimeRolePolicy.manifest(role),
            "sandbox": sandbox,
        },
    )


def _authorization_context(
    tool_names: set[str],
    *,
    generation: int,
) -> RuntimeAuthorizationContext:
    service = AgentAuthorizationService()
    grant = service.resolve(
        identity=AgentIdentity(
            principal_id="agent-role-contract",
            role=AgentRole.IMPLEMENTER,
            project_id="project-role-contract",
            session_id="session-role-contract",
            run_id="run-role-contract",
            agent_id="agent-role-contract",
        ),
        policy_version="role-contract-v1",
        resource_scopes=(
            ResourceScope(
                "agent_run",
                frozenset({"execute_command", "report", "dispatch"}),
            ),
            ResourceScope("map_revision", frozenset({"read", "propose"})),
            ResourceScope("plan_operation", frozenset({"write", "execute"})),
            ResourceScope(
                "candidate",
                frozenset({"execute"}),
                (("candidate_id", "candidate-role-contract"),),
            ),
        ),
        tool_grants=tuple(ToolGrant(name) for name in sorted(tool_names)),
    )
    return RuntimeAuthorizationContext(
        authorization_service=service,
        grant=grant,
        project_id="project-role-contract",
        session_id="session-role-contract",
        agent_id="agent-role-contract",
        generation=generation,
        candidate_tool_ids=frozenset(tool_names),
        trace_id="trace-role-contract",
        turn_id=f"turn-role-contract-{generation}",
        node_id="node-role-contract",
    )


def _registry(
    root: Path,
    *,
    role: RuntimeRole,
    tests: list[str] | None = None,
    backend: _CommandBackend | None = None,
    generation: int = 1,
) -> AgentToolRegistry:
    allowed_tests = list(tests or ["echo ok"])
    policy = SandboxPolicy.for_run(
        run_id="run-role-contract",
        node_id="node-role-contract",
        workspace_root=root,
        allowed_files=["src/a.py"],
        node_tests=allowed_tests,
        network_allowed=False,
    )
    tool_names = set(RuntimeRolePolicy.allowed_tool_names(role))

    async def runtime_handler(arguments: dict[str, Any]) -> dict[str, Any]:
        return {"status": "completed", "arguments": arguments}

    runtime_handlers = {
        definition.name: runtime_handler
        for definition in TOOL_DEFINITIONS
        if definition.runtime and definition.name in tool_names
    }
    return AgentToolRegistry(
        SandboxedToolExecutor(policy, test_backend=backend or _CommandBackend()),
        runtime_handlers=runtime_handlers,
        role_capabilities=RuntimeRolePolicy.manifest(role),
        authorization_context=_authorization_context(
            tool_names,
            generation=generation,
        ),
        sandbox_attributes={
            "candidate_id": "candidate-role-contract",
            "module_id": "module-role-contract",
            "boundary_fingerprint": "boundary-role-contract",
        },
    )


def _provider(
    client: _ScriptedClient,
    registry: AgentToolRegistry,
) -> DeepSeekAgentProvider:
    return DeepSeekAgentProvider(
        client=client,
        model="deepseek-v4-flash",
        registry=registry,
        run_id="run-role-contract",
        node_id="node-role-contract",
    )


def _terminal_response(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": json.dumps(payload),
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {},
    }


def _run_command_response(tool_call_id: str, command: str) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": tool_call_id,
                            "type": "function",
                            "function": {
                                "name": "run_command",
                                "arguments": json.dumps({"command": command}),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {},
    }


def _role_payload(
    role: RuntimeRole,
    *,
    terminal_status: str = "completed",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "role": role,
        "terminal_status": terminal_status,
        "reason": "local blocker" if terminal_status == "blocked" else "",
        "summary": f"{role} result",
    }
    if role == "planning":
        payload.update(
            orchestration_summary="dispatch complete",
            child_attempt_ids=[],
        )
    elif role == "mapping":
        payload.update(annotations=[], evidence_refs=[])
    elif role == "executing":
        payload.update(
            file_patches=[],
            tests_to_run=[] if terminal_status == "blocked" else ["echo ok"],
            evidence_refs=(
                []
                if terminal_status == "blocked"
                else [{"tool_call_id": "call-role-schema"}]
            ),
        )
    else:
        payload.update(findings=[], evidence_refs=[])
    return payload


def _executing_payload(
    *,
    tests: list[str],
    tool_call_ids: list[str],
) -> dict[str, Any]:
    return {
        "role": "executing",
        "terminal_status": "completed",
        "reason": "",
        "summary": "execution complete",
        "file_patches": [],
        "tests_to_run": tests,
        "evidence_refs": [
            {"tool_call_id": tool_call_id}
            for tool_call_id in tool_call_ids
        ],
    }


@pytest.mark.parametrize("role", tuple(ROLE_TOOLS))
def test_each_role_parses_to_its_own_terminal_schema(role: RuntimeRole) -> None:
    proposal = parse_proposal_content(json.dumps(_role_payload(role)))

    assert proposal.role == role


def test_role_terminal_schemas_are_distinct_models() -> None:
    proposal_types = {
        type(parse_proposal_content(json.dumps(_role_payload(role))))
        for role in ROLE_TOOLS
    }

    assert len(proposal_types) == 4


@pytest.mark.parametrize(
    ("role", "forbidden_field", "forbidden_value"),
    [
        ("planning", "file_patches", []),
        ("planning", "annotations", []),
        ("mapping", "tests_to_run", []),
        ("mapping", "file_patches", []),
        ("sidecar", "tests_to_run", []),
        ("sidecar", "file_patches", []),
    ],
)
def test_non_executing_roles_reject_out_of_role_fields(
    role: RuntimeRole,
    forbidden_field: str,
    forbidden_value: object,
) -> None:
    payload = _role_payload(role)
    payload[forbidden_field] = forbidden_value

    with pytest.raises(DeepSeekProviderError) as exc_info:
        parse_proposal_content(json.dumps(payload))

    assert exc_info.value.error_code == "invalid_agent_proposal"


def test_execution_evidence_ref_rejects_model_declared_green_facts() -> None:
    payload = _executing_payload(
        tests=["echo ok"],
        tool_call_ids=["call-real"],
    )
    payload["evidence_refs"] = [
        {
            "tool_call_id": "call-real",
            "status": "green",
            "exit_code": 0,
            "command": "echo ok",
            "attempt_id": "attempt-current",
            "generation": 1,
        }
    ]

    with pytest.raises(DeepSeekProviderError) as exc_info:
        parse_proposal_content(json.dumps(payload))

    assert exc_info.value.error_code == "invalid_agent_proposal"


def test_invalid_mapping_proposal_reports_only_safe_field_diagnostics() -> None:
    payload = _role_payload("mapping")
    payload["module_groups"] = [
        {
            "module_id": "module-a",
            "name": "Module A",
            "member_ids": "sensitive-model-value",
            "evidence_entity_ids": ["entity-1"],
            "confidence": 0.9,
        }
    ]

    with pytest.raises(DeepSeekProviderError) as exc_info:
        parse_proposal_content(json.dumps(payload))

    debug = exc_info.value.response_debug
    assert debug["validation_errors"] == [
        {
            "location": ["mapping", "module_groups", 0, "member_ids"],
            "type": "list_type",
        }
    ]
    assert "sensitive-model-value" not in json.dumps(debug)


def test_context_builder_uses_four_independent_role_prompts(
    test_workspace: Path,
) -> None:
    prompts: dict[RuntimeRole, str] = {}
    for role, markers in ROLE_PROMPT_MARKERS.items():
        messages = ContextTemplateBuilder(
            _context(test_workspace, role=role)
        ).build_messages()
        system_prompt = str(messages[0]["content"])
        folded_prompt = system_prompt.casefold()
        assert all(marker.casefold() in folded_prompt for marker in markers)
        prompts[role] = system_prompt

    assert len(set(prompts.values())) == 4
    mapping_prompt = prompts["mapping"].casefold()
    assert all(
        field in mapping_prompt
        for field in (
            "module_groups",
            "module_id",
            "member_ids",
            "evidence_entity_ids",
            "confidence",
            "inferences",
            "source_id",
            "blind_spot_id",
            "blind_spot_decisions",
            "not_map_relevant",
            "needs_human",
        )
    )
    assert "smallest coherent architecture-level modules" in mapping_prompt
    assert "do not preserve child batch" in mapping_prompt
    assert "no predetermined module count" in mapping_prompt
    assert "must not be standalone modules" in mapping_prompt
    assert "independently usable public boundary" in mapping_prompt
    assert "sole product objective is to generate and complete a navigable project map" in mapping_prompt
    assert "do not re-analyze source code for facts that static analysis has already established" in mapping_prompt
    assert "only analyze code when a supplied map uncertainty or blind spot" in mapping_prompt
    assert "minimum code relevant to that uncertainty" in mapping_prompt
    assert "never search for or report bugs" in mapping_prompt
    assert "create code issues" in mapping_prompt
    assert "only when an ambiguity affects the project map" in mapping_prompt
    assert "not map arbitration" in mapping_prompt


@pytest.mark.asyncio
async def test_mapping_provider_requests_json_object_output(
    test_workspace: Path,
) -> None:
    client = _ScriptedClient([_terminal_response(_role_payload("mapping"))])
    provider = _provider(
        client,
        _registry(test_workspace, role="mapping"),
    )

    await provider.generate(_context(test_workspace, role="mapping"))

    assert client.requests[0]["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
@pytest.mark.parametrize("role", tuple(ROLE_TOOLS))
async def test_provider_exposes_only_role_visible_tools(
    test_workspace: Path,
    role: RuntimeRole,
) -> None:
    client = _ScriptedClient(
        [_terminal_response(_role_payload(role, terminal_status="blocked"))]
    )
    provider = _provider(
        client,
        _registry(test_workspace, role=role),
    )

    await provider.generate(_context(test_workspace, role=role))

    visible_tools = {
        str(item["function"]["name"])
        for item in client.requests[0]["tools"]
    }
    assert set(RuntimeRolePolicy.allowed_tool_names(role)) == ROLE_TOOLS[role]
    assert visible_tools == ROLE_TOOLS[role]


@pytest.mark.asyncio
async def test_provider_rejects_a_valid_proposal_for_the_wrong_role(
    test_workspace: Path,
) -> None:
    client = _ScriptedClient([_terminal_response(_role_payload("planning"))])
    provider = _provider(
        client,
        _registry(test_workspace, role="mapping"),
    )

    with pytest.raises(DeepSeekProviderError):
        await provider.generate(_context(test_workspace, role="mapping"))


@pytest.mark.asyncio
async def test_executing_completed_accepts_current_successful_command_receipt(
    test_workspace: Path,
) -> None:
    backend = _CommandBackend()
    client = _ScriptedClient(
        [
            _run_command_response("call-current", "echo ok"),
            _terminal_response(
                _executing_payload(
                    tests=["echo ok"],
                    tool_call_ids=["call-current"],
                )
            ),
        ]
    )
    provider = _provider(
        client,
        _registry(
            test_workspace,
            role="executing",
            backend=backend,
        ),
    )

    proposal = await provider.generate(
        _context(test_workspace, role="executing")
    )

    assert proposal.terminal_status == "completed"
    assert proposal.tests_to_run == ["echo ok"]
    assert [item.tool_call_id for item in proposal.evidence_refs] == ["call-current"]
    assert backend.calls == ["echo ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    ["unknown_tool_call", "failed_command", "unexecuted_test", "command_mismatch"],
)
async def test_executing_completed_rejects_invalid_tool_ledger_evidence(
    test_workspace: Path,
    scenario: str,
) -> None:
    backend = _CommandBackend()
    tests = ["echo ok"]
    responses: list[dict[str, Any]]
    if scenario == "unknown_tool_call":
        responses = [
            _terminal_response(
                _executing_payload(
                    tests=tests,
                    tool_call_ids=["call-unknown"],
                )
            )
        ]
    elif scenario == "failed_command":
        tests = ["echo fail"]
        backend = _CommandBackend({"echo fail": ("failed", 1)})
        responses = [
            _run_command_response("call-failed", "echo fail"),
            _terminal_response(
                _executing_payload(
                    tests=tests,
                    tool_call_ids=["call-failed"],
                )
            ),
        ]
    elif scenario == "unexecuted_test":
        tests = ["echo ok", "echo second"]
        responses = [
            _run_command_response("call-first", "echo ok"),
            _terminal_response(
                _executing_payload(
                    tests=tests,
                    tool_call_ids=["call-first"],
                )
            ),
        ]
    else:
        tests = ["echo expected"]
        responses = [
            _run_command_response("call-mismatch", "echo actual"),
            _terminal_response(
                _executing_payload(
                    tests=tests,
                    tool_call_ids=["call-mismatch"],
                )
            ),
        ]

    client = _ScriptedClient(responses)
    provider = _provider(
        client,
        _registry(
            test_workspace,
            role="executing",
            tests=tests,
            backend=backend,
        ),
    )

    with pytest.raises(DeepSeekProviderError):
        await provider.generate(
            _context(test_workspace, role="executing", tests=tests)
        )


@pytest.mark.asyncio
async def test_execution_ledger_does_not_leak_across_provider_generations(
    test_workspace: Path,
) -> None:
    backend = _CommandBackend()
    client = _ScriptedClient(
        [
            _run_command_response("call-old-generation", "echo ok"),
            _terminal_response(_role_payload("executing", terminal_status="blocked")),
            _terminal_response(
                _executing_payload(
                    tests=["echo ok"],
                    tool_call_ids=["call-old-generation"],
                )
            ),
        ]
    )
    provider = _provider(
        client,
        _registry(
            test_workspace,
            role="executing",
            backend=backend,
        ),
    )

    first = await provider.generate(
        _context(
            test_workspace,
            role="executing",
            invocation_id="attempt-old",
            generation=1,
        )
    )
    assert first.terminal_status == "blocked"

    with pytest.raises(DeepSeekProviderError):
        await provider.generate(
            _context(
                test_workspace,
                role="executing",
                invocation_id="attempt-current",
                generation=2,
            )
        )
