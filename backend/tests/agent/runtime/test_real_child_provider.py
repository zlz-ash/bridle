"""Contracts for role-scoped Child Providers created by the runtime gateway."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import bridle.agent.container.backend as container_backend_module
from bridle.agent.container.image_identity import require_immutable_image_reference
from bridle.agent.runtime.role_policy import RuntimeRolePolicy
from bridle.agent.runtime.schemas import (
    AgentProposalSchema,
    ExecutingProposalSchema,
    ExecutionEvidenceRef,
    MappingProposalSchema,
    PlanningProposalSchema,
    SidecarProposalSchema,
)
from bridle.agent.tools.registry import AgentToolRegistry
from bridle.features.project_map.store import ProjectPlanStore
from tests.helpers.gateway import (
    gateway_for_client,
    install_container_runner_for_client,
    submit_turn_and_wait,
)
from tests.helpers.verification_fixtures import PassingStructuredRunner

_LOCAL_TEST_COMMAND = "pytest tests/test_child_exec.py -q"
_EXPECTED_CHILD_TOOLS = {
    "mapping": frozenset(
        {"read_project_map", "propose_semantic_annotation", "report_blocked"}
    ),
    "executing": frozenset(
        {"read_project_map", "run_command", "execute_plan_node", "report_blocked"}
    ),
    "sidecar": frozenset({"read_project_map", "report_blocked"}),
}
_EXPECTED_AGENT_ROLES = {
    "mapping": "project_mapper",
    "executing": "implementer",
    "sidecar": "reviewer",
}


async def _execute_completed(
    registry: AgentToolRegistry,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    tool_call_id: str,
) -> dict[str, Any]:
    result = await registry.execute(
        tool_name,
        arguments,
        tool_call_id=tool_call_id,
    )
    assert result.get("status") == "completed", result
    return result


async def _open_ready_session(client, root: Path) -> tuple[dict, dict]:
    source = root / "src" / "child_exec.py"
    source.parent.mkdir(parents=True)
    source.write_text("VALUE = 1\n", encoding="utf-8")
    test_file = root / "tests" / "test_child_exec.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_child_exec():\n    assert True\n", encoding="utf-8")

    opened = await client.post("/api/v1/projects/open", json={"path": str(root)})
    assert opened.status_code == 200, opened.text
    project = opened.json()
    store = ProjectPlanStore(root, project_id=project["id"])
    store.rescan()
    store.run_semantic_scan()
    assert store.readiness()["scan_status"] == "ready"
    created = await client.post(
        "/api/v1/sessions",
        json={"project_id": project["id"], "title": "Real child provider"},
    )
    assert created.status_code == 201, created.text
    return project, created.json()


@dataclass
class _ProviderObservation:
    role: str
    project_id: str
    session_id: str
    attempt_id: str
    generation: int
    authorization_generation: int
    identity_role: str
    identity_agent_id: str
    provider_invocation_id: str
    candidate_id: str | None
    boundary_fingerprint: str | None
    allowed_files: tuple[str, ...]
    readonly_files: tuple[str, ...]
    network_allowed: bool
    visible_tools: frozenset[str]
    granted_tools: frozenset[str]
    resource_scopes: tuple[tuple[str, frozenset[str], tuple[tuple[str, str], ...]], ...]
    parent_grant_hash: str | None


@dataclass
class _FlowState:
    target_role: str
    provider_creates: list[tuple[str, str, int, int]] = field(default_factory=list)
    provider_generates: list[tuple[str, str, int, int]] = field(default_factory=list)
    child_observation: _ProviderObservation | None = None
    dispatch_result: dict[str, Any] | None = None
    await_result: dict[str, Any] | None = None
    parent_only_denials: dict[str, dict[str, Any]] = field(default_factory=dict)
    run_command_result: dict[str, Any] | None = None
    role_run_command_denial: dict[str, Any] | None = None
    boundary_denials: dict[str, dict[str, Any]] = field(default_factory=dict)
    forbidden_handler_calls: dict[str, int] = field(default_factory=dict)
    mapping_seed_id: str | None = None
    mapping_source_id: str | None = None
    mapping_file_hash: str | None = None
    mapping_annotation_result: dict[str, Any] | None = None
    execute_plan_node_result: dict[str, Any] | None = None

    @property
    def node_id(self) -> str:
        return f"real-{self.target_role}-child"


class _ParentProvider:
    name = "scripted-real-child-parent"

    def __init__(
        self,
        registry: AgentToolRegistry,
        state: _FlowState,
        instance_id: int,
    ) -> None:
        self._registry = registry
        self._state = state
        self._instance_id = instance_id

    async def generate(self, context) -> AgentProposalSchema:
        sandbox = context.tool_capabilities["sandbox"]
        self._state.provider_generates.append(
            (
                "planning",
                str(sandbox["provider_invocation_id"]),
                int(sandbox["provider_generation"]),
                self._instance_id,
            )
        )
        node = {
            "id": self._state.node_id,
            "title": f"Real {self._state.target_role} child",
            "goal": "Exercise one role-scoped Child Provider",
            "node_type": (
                "code_change" if self._state.target_role == "executing" else "research"
            ),
            "files": (
                ["src/child_exec.py"]
                if self._state.target_role == "executing"
                else []
            ),
            "tests": (
                [_LOCAL_TEST_COMMAND]
                if self._state.target_role == "executing"
                else []
            ),
        }
        if self._state.target_role == "executing":
            node["module_id"] = "real-child-module"
        await _execute_completed(
            self._registry,
            "patch_plan_nodes",
            {"add_nodes": [node]},
            tool_call_id=f"parent-create-{self._state.target_role}-child",
        )
        self._state.dispatch_result = await self._registry.execute(
            "dispatch_child_agent",
            {"node_id": self._state.node_id, "target_role": self._state.target_role},
            tool_call_id=f"parent-dispatch-{self._state.target_role}-child",
        )
        assert self._state.dispatch_result.get("status") == "completed", (
            self._state.dispatch_result
        )
        attempt_id = str(self._state.dispatch_result["attempt_id"])
        self._state.await_result = await _execute_completed(
            self._registry,
            "await_child_result",
            {"attempt_id": attempt_id},
            tool_call_id=f"parent-await-{self._state.target_role}-child",
        )
        return PlanningProposalSchema(
            role="planning",
            terminal_status="completed",
            reason="",
            summary=f"{self._state.target_role}-child-finished",
            orchestration_summary="one real Child Provider was dispatched and awaited",
            child_attempt_ids=[attempt_id],
        )


class _ChildProvider:
    name = "scripted-role-scoped-child"

    def __init__(
        self,
        registry: AgentToolRegistry,
        state: _FlowState,
        runner: PassingStructuredRunner,
        instance_id: int,
    ) -> None:
        self._registry = registry
        self._state = state
        self._runner = runner
        self._instance_id = instance_id

    def _observe(self, context) -> None:
        authorization = self._registry._authorization_context
        assert authorization is not None
        sandbox = context.tool_capabilities["sandbox"]
        grant = authorization.grant
        identity = grant.identity
        self._state.child_observation = _ProviderObservation(
            role=context.role,
            project_id=authorization.project_id,
            session_id=str(authorization.session_id),
            attempt_id=str(context.accessible_context["attempt_id"]),
            generation=int(sandbox["generation"]),
            authorization_generation=authorization.generation,
            identity_role=str(identity.role.value),
            identity_agent_id=str(identity.agent_id),
            provider_invocation_id=str(sandbox["provider_invocation_id"]),
            candidate_id=(
                None
                if sandbox.get("candidate_id") is None
                else str(sandbox["candidate_id"])
            ),
            boundary_fingerprint=(
                None
                if sandbox.get("boundary_fingerprint") is None
                else str(sandbox["boundary_fingerprint"])
            ),
            allowed_files=tuple(str(path) for path in sandbox["allowed_files"]),
            readonly_files=tuple(
                str(path) for path in sandbox["readonly_files"]
            ),
            network_allowed=bool(sandbox["network_allowed"]),
            visible_tools=frozenset(
                definition.name
                for definition in self._registry.available_tool_definitions()
            ),
            granted_tools=frozenset(item.tool_id for item in grant.tool_grants),
            resource_scopes=tuple(
                (scope.resource_type, scope.actions, scope.attributes)
                for scope in grant.resource_scopes
            ),
            parent_grant_hash=grant.parent_grant_hash,
        )

    async def _assert_parent_only_tools_are_preflight_denied(self) -> None:
        payloads = {
            "patch_plan_nodes": {
                "add_nodes": [
                    {
                        "id": "forbidden-child-mutation",
                        "title": "Denied child mutation",
                        "goal": "This parent-only mutation must not reach its handler",
                        "node_type": "research",
                        "files": [],
                        "tests": [],
                    }
                ]
            },
            "dispatch_child_agent": {
                "node_id": self._state.node_id,
                "target_role": "mapping",
            },
            "await_child_result": {
                "attempt_id": str(self._state.dispatch_result["attempt_id"]),
            },
        }
        for tool_name, arguments in payloads.items():
            original_handler = self._registry._runtime_handlers[tool_name]
            self._state.forbidden_handler_calls[tool_name] = 0

            async def counted_handler(
                handler_arguments: dict[str, Any],
                *,
                handler=original_handler,
                name=tool_name,
            ) -> dict[str, Any]:
                self._state.forbidden_handler_calls[name] += 1
                return await handler(handler_arguments)

            self._registry._runtime_handlers[tool_name] = counted_handler
            self._state.parent_only_denials[tool_name] = await self._registry.execute(
                tool_name,
                arguments,
                tool_call_id=f"{self._state.target_role}-{tool_name}-denied",
            )

    async def _assert_executing_boundary_denials_do_not_reach_runner(self) -> None:
        backend = self._registry._executor._test_backend
        assert backend is not None
        original_boundary = backend.authorization_boundary
        baseline = original_boundary()
        variants = {
            "file": {**baseline, "write_set": [*baseline["write_set"], "outside.py"]},
            "candidate": {**baseline, "candidate_id": "outside-candidate"},
            "network": {**baseline, "network_allowed": True},
        }
        try:
            for label, boundary in variants.items():
                backend.authorization_boundary = lambda boundary=boundary: dict(boundary)
                calls_before = len(self._runner.executions)
                denial = await self._registry.execute(
                    "run_command",
                    {"command": _LOCAL_TEST_COMMAND},
                    tool_call_id=f"executing-{label}-boundary-denied",
                )
                assert len(self._runner.executions) == calls_before
                self._state.boundary_denials[label] = denial
        finally:
            backend.authorization_boundary = original_boundary

    async def generate(self, context) -> AgentProposalSchema:
        sandbox = context.tool_capabilities["sandbox"]
        self._state.provider_generates.append(
            (
                context.role,
                str(sandbox["provider_invocation_id"]),
                int(sandbox["provider_generation"]),
                self._instance_id,
            )
        )
        self._observe(context)
        await _execute_completed(
            self._registry,
            "read_project_map",
            {"layer": "plan", "mode": "node", "node_id": self._state.node_id},
            tool_call_id=f"{self._state.target_role}-read-own-node",
        )
        await self._assert_parent_only_tools_are_preflight_denied()

        if self._state.target_role == "mapping":
            assert self._state.mapping_seed_id is not None
            assert self._state.mapping_source_id is not None
            assert self._state.mapping_file_hash is not None
            self._state.mapping_annotation_result = await _execute_completed(
                self._registry,
                "propose_semantic_annotation",
                {
                    "source_id": self._state.mapping_source_id,
                    "summary": "Child mapping annotation",
                    "evidence": {"line": 1},
                    "model": "scripted-child",
                    "confidence": 0.95,
                    "file_hash": self._state.mapping_file_hash,
                    "risk": "low",
                    "seed_id": self._state.mapping_seed_id,
                },
                tool_call_id="mapping-propose-annotation",
            )
            self._state.role_run_command_denial = await self._registry.execute(
                "run_command",
                {"command": _LOCAL_TEST_COMMAND},
                tool_call_id="mapping-run-command-denied",
            )
            return MappingProposalSchema(
                role="mapping",
                terminal_status="completed",
                reason="",
                summary="mapping-child-completed",
                annotations=[],
                evidence_refs=[],
            )
        if self._state.target_role == "sidecar":
            self._state.role_run_command_denial = await self._registry.execute(
                "run_command",
                {"command": _LOCAL_TEST_COMMAND},
                tool_call_id="sidecar-run-command-denied",
            )
            return SidecarProposalSchema(
                role="sidecar",
                terminal_status="completed",
                reason="",
                summary="sidecar-child-completed",
                findings=[],
                evidence_refs=[],
            )

        self._state.execute_plan_node_result = await _execute_completed(
            self._registry,
            "execute_plan_node",
            {"node_id": self._state.node_id},
            tool_call_id="executing-create-node-execution",
        )
        self._state.run_command_result = await self._registry.execute(
            "run_command",
            {"command": _LOCAL_TEST_COMMAND},
            tool_call_id="executing-green-test",
        )
        if self._state.run_command_result.get("status") != "completed":
            return ExecutingProposalSchema(
                role="executing",
                terminal_status="blocked",
                reason=str(self._state.run_command_result.get("error_code")),
                summary="executing child could not reach its candidate runner",
            )
        await self._assert_executing_boundary_denials_do_not_reach_runner()
        return ExecutingProposalSchema(
            role="executing",
            terminal_status="completed",
            reason="",
            summary="executing-child-green",
            tests_to_run=[_LOCAL_TEST_COMMAND],
            evidence_refs=[ExecutionEvidenceRef(tool_call_id="executing-green-test")],
        )


def _install_provider_factory(
    client,
    monkeypatch: pytest.MonkeyPatch,
    state: _FlowState,
    runner: PassingStructuredRunner,
) -> None:
    sequence = 0

    def create_provider(context=None, **kwargs):
        nonlocal sequence
        assert context is not None
        registry = kwargs.get("tool_registry")
        assert isinstance(registry, AgentToolRegistry)
        sequence += 1
        instance_id = sequence
        sandbox = context.tool_capabilities["sandbox"]
        state.provider_creates.append(
            (
                context.role,
                str(sandbox["provider_invocation_id"]),
                int(sandbox["provider_generation"]),
                instance_id,
            )
        )
        if context.role == "planning":
            return _ParentProvider(registry, state, instance_id)
        assert context.role == state.target_role
        return _ChildProvider(registry, state, runner, instance_id)

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("target_role", ["mapping", "executing", "sidecar"])
async def test_real_child_provider(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_role: str,
) -> None:
    monkeypatch.setattr(
        container_backend_module,
        "resolve_image_identity",
        require_immutable_image_reference,
    )
    root = test_workspace / f"rcp-{target_role[0]}"
    root.mkdir()
    project, session = await _open_ready_session(client, root)
    runner = PassingStructuredRunner(root)
    install_container_runner_for_client(client, root, runner)
    state = _FlowState(target_role=target_role)
    if target_role == "mapping":
        state.mapping_seed_id = "real-mapping-child-seed"
        state.mapping_file_hash = hashlib.sha256(
            (root / "src" / "child_exec.py").read_bytes()
        ).hexdigest()
        with closing(
            sqlite3.connect(root / ".bridle" / "plan.db")
        ) as connection:
            source = connection.execute(
                "SELECT id FROM code_entities WHERE path = ? ORDER BY id LIMIT 1",
                ("src/child_exec.py",),
            ).fetchone()
            assert source is not None
            state.mapping_source_id = str(source[0])
            connection.execute(
                "INSERT INTO map_blind_spots("
                "id, kind, file_path, range, detail, source, status"
                ") VALUES (?, 'runtime_test', ?, '{}', '{}', 'runtime', 'open')",
                (state.mapping_seed_id, "src/child_exec.py"),
            )
            connection.commit()
    _install_provider_factory(client, monkeypatch, state, runner)

    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": f"dispatch and await one {target_role} child"},
        timeout=5.0,
    )

    assert response.status_code == 201, response.text
    assert response.json()["content"] == f"{target_role}-child-finished"
    assert state.dispatch_result is not None
    attempt_id = str(state.dispatch_result["attempt_id"])
    assert state.dispatch_result["generation"] == 1
    assert state.await_result is not None
    child_status = (
        state.await_result["result_status"]
        if "result_status" in state.await_result
        else state.await_result["status"]
    )
    assert child_status == "completed", state.run_command_result
    persisted_proposal = state.await_result["result"]["proposal"]
    assert persisted_proposal["role"] == target_role

    child_creates = [item for item in state.provider_creates if item[0] == target_role]
    child_generates = [item for item in state.provider_generates if item[0] == target_role]
    assert len(child_creates) == 1
    assert child_generates == child_creates
    assert child_creates[0][1:3] == (attempt_id, 1)
    assert len({item[3] for item in state.provider_creates}) == 2

    observation = state.child_observation
    assert observation is not None
    assert observation.role == target_role
    assert observation.attempt_id == attempt_id
    assert observation.provider_invocation_id == attempt_id
    assert observation.generation == 1
    assert observation.authorization_generation == 1
    assert observation.identity_role == _EXPECTED_AGENT_ROLES[target_role]
    assert observation.identity_agent_id == f"child-{attempt_id}"
    assert observation.project_id == project["id"]
    assert observation.session_id == session["id"]
    assert observation.parent_grant_hash
    expected_tools = _EXPECTED_CHILD_TOOLS[target_role]
    assert frozenset(RuntimeRolePolicy.allowed_tool_names(target_role)) == expected_tools
    assert observation.visible_tools == expected_tools
    assert observation.granted_tools == expected_tools
    assert expected_tools < frozenset(RuntimeRolePolicy.session_tool_names())
    assert not {
        "patch_plan_nodes",
        "dispatch_child_agent",
        "await_child_result",
    } & expected_tools
    assert observation.network_allowed is False

    assert set(state.parent_only_denials) == {
        "patch_plan_nodes",
        "dispatch_child_agent",
        "await_child_result",
    }
    assert {
        result["error_code"] for result in state.parent_only_denials.values()
    } == {"role_capability_denied"}
    assert set(state.forbidden_handler_calls.values()) == {0}
    project_attributes = (("project_id", project["id"]),)
    expected_scopes = {
        ("map_revision", frozenset({"read"}), project_attributes),
    }
    if target_role == "executing":
        assert state.execute_plan_node_result is not None
        assert state.execute_plan_node_result["node_id"] == state.node_id
        assert state.run_command_result is not None
        assert state.run_command_result["status"] == "completed"
        assert state.run_command_result["exit_code"] == 0
        assert len(runner.executions) == 1
        assert observation.candidate_id
        assert observation.boundary_fingerprint
        assert "src/child_exec.py" in observation.allowed_files
        expected_scopes.update(
            {
                (
                    "agent_run",
                    frozenset({"execute_command", "report"}),
                    project_attributes,
                ),
                ("plan_operation", frozenset({"execute"}), project_attributes),
                (
                    "candidate",
                    frozenset({"execute"}),
                    (("candidate_id", observation.candidate_id),),
                ),
                *(
                    (
                        "workspace_path",
                        (
                            frozenset({"read"})
                            if path in observation.readonly_files
                            else frozenset({"read", "write"})
                        ),
                        (("path", path),),
                    )
                    for path in observation.allowed_files
                ),
            }
        )
        assert persisted_proposal["tests_to_run"] == [_LOCAL_TEST_COMMAND]
        assert persisted_proposal["evidence_refs"] == [
            {"tool_call_id": "executing-green-test"}
        ]
        assert runner.executions[0]["command_ids"] == ["exploratory-command"]
        assert set(state.boundary_denials) == {"file", "candidate", "network"}
        assert {
            result["error_code"] for result in state.boundary_denials.values()
        } == {"candidate_authorization_boundary_mismatch"}
    else:
        expected_scopes.add(
            ("agent_run", frozenset({"report"}), project_attributes)
        )
        assert state.role_run_command_denial is not None
        assert state.role_run_command_denial["error_code"] == "role_capability_denied"
        assert runner.executions == []
        assert observation.candidate_id is None
        assert observation.boundary_fingerprint is None
        assert observation.allowed_files == ()
        assert observation.readonly_files == ()
        if target_role == "mapping":
            assert state.mapping_annotation_result is not None
            assert state.mapping_annotation_result["source_id"] == state.mapping_source_id
            assert state.mapping_annotation_result["status"] == "completed"
            assert state.mapping_annotation_result["result_status"] == "active"
            expected_scopes.add(
                ("map_revision", frozenset({"propose"}), project_attributes)
            )

    assert set(observation.resource_scopes) == expected_scopes
    assert "network" not in {scope[0] for scope in observation.resource_scopes}

    store = ProjectPlanStore(root, project_id=project["id"])
    attempt = store.get_child_attempt(attempt_id)
    assert attempt["target_role"] == target_role
    assert attempt["generation"] == 1
    assert attempt["status"] == "completed"
    assert attempt["provider_request_state"] == "finished"
    assert store.get_node(state.node_id)["status"] == "completed"
    await client.post(f"/api/v1/sessions/{session['id']}/close")
