"""RED contracts for a real Parent -> Child -> Parent provider loop."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from bridle.agent.runtime.host import RuntimeRole
from bridle.agent.runtime.schemas import (
    AgentProposalSchema,
    MappingProposalSchema,
    PlanningProposalSchema,
)
from bridle.agent.tools.registry import AgentToolRegistry
from bridle.features.project_map.store import ProjectPlanStore
from bridle.models.agent_runtime import (
    AgentRuntimeRecord,
    RuntimeChildAttemptReceiptRecord,
)
from tests.helpers.gateway import gateway_for_client, submit_turn_and_wait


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
    opened = await client.post("/api/v1/projects/open", json={"path": str(root)})
    assert opened.status_code == 200, opened.text
    project = opened.json()
    store = ProjectPlanStore(root, project_id=project["id"])
    store.rescan()
    store.run_semantic_scan()
    assert store.readiness()["scan_status"] == "ready"
    created = await client.post(
        "/api/v1/sessions",
        json={"project_id": project["id"], "title": "Same-turn child"},
    )
    assert created.status_code == 201, created.text
    return project, created.json()


@dataclass
class _FlowState:
    cancellation_race: bool = False
    events: list[str] = field(default_factory=list)
    child_started: asyncio.Event = field(default_factory=asyncio.Event)
    child_cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    release_child: asyncio.Event = field(default_factory=asyncio.Event)
    parent_await_started: asyncio.Event = field(default_factory=asyncio.Event)
    dispatch_result: dict[str, Any] | None = None
    first_await: dict[str, Any] | None = None
    second_await: dict[str, Any] | None = None
    child_read_result: dict[str, Any] | None = None
    child_denial: dict[str, Any] | None = None
    child_provider_calls: int = 0
    parent_provider_calls: int = 0

    @property
    def attempt_id(self) -> str:
        assert self.dispatch_result is not None
        attempt_id = self.dispatch_result.get("attempt_id")
        assert isinstance(attempt_id, str) and attempt_id
        return attempt_id


class _ParentSameTurnProvider:
    name = "scripted-parent-same-turn"

    def __init__(self, registry: AgentToolRegistry, state: _FlowState) -> None:
        self._registry = registry
        self._state = state

    async def generate(self, _context) -> AgentProposalSchema:
        self._state.parent_provider_calls += 1
        self._state.events.append("parent.provider.started")
        await _execute_completed(
            self._registry,
            "patch_plan_nodes",
            {
                "add_nodes": [
                    {
                        "id": "same-turn-child",
                        "title": "Same-turn child",
                        "goal": "Read the project map in a real child provider generation",
                        "node_type": "research",
                        "files": [],
                        "tests": [],
                    }
                ]
            },
            tool_call_id="parent-create-child-node",
        )
        self._state.events.append("parent.dispatch.started")
        self._state.dispatch_result = await _execute_completed(
            self._registry,
            "dispatch_child_agent",
            {"node_id": "same-turn-child", "target_role": "mapping"},
            tool_call_id="parent-dispatch-child",
        )
        self._state.events.append("parent.dispatch.returned")

        try:
            await asyncio.wait_for(self._state.child_started.wait(), timeout=0.75)
        except TimeoutError as exc:
            raise AssertionError(
                "child provider must start before the parent generate() call returns"
            ) from exc

        attempt_id = self._state.attempt_id
        assert self._state.dispatch_result is not None
        assert self._state.dispatch_result.get("generation") == 1
        assert "spawn_message_id" not in self._state.dispatch_result
        assert "result" not in self._state.dispatch_result

        self._state.parent_await_started.set()
        self._state.events.append("parent.await.started")
        self._state.first_await = await _execute_completed(
            self._registry,
            "await_child_result",
            {"attempt_id": attempt_id},
            tool_call_id="parent-await-child-first",
        )
        self._state.events.append("parent.await.completed")

        if not self._state.cancellation_race:
            self._state.second_await = await _execute_completed(
                self._registry,
                "await_child_result",
                {"attempt_id": attempt_id},
                tool_call_id="parent-await-child-repeat",
            )
            assert self._state.second_await == self._state.first_await
            assert attempt_id in json.dumps(self._state.first_await, sort_keys=True)
            assert "child-provider-completed" in json.dumps(
                self._state.first_await,
                sort_keys=True,
            )

        self._state.events.append("parent.provider.terminal")
        return PlanningProposalSchema(
            role="planning",
            terminal_status="completed",
            reason="",
            summary="parent-finished-after-child",
            orchestration_summary="child attempt awaited in the parent turn",
            child_attempt_ids=[attempt_id],
        )


class _MappingChildProvider:
    name = "scripted-mapping-child"

    def __init__(
        self,
        registry: AgentToolRegistry,
        state: _FlowState,
        *,
        role: str,
    ) -> None:
        self._registry = registry
        self._state = state
        self._role = role

    async def generate(self, _context) -> AgentProposalSchema:
        self._state.child_provider_calls += 1
        self._state.events.append("child.provider.started")
        assert self._role == "mapping"
        self._state.child_started.set()
        self._state.child_read_result = await _execute_completed(
            self._registry,
            "read_project_map",
            {"layer": "plan", "mode": "node", "node_id": "same-turn-child"},
            tool_call_id="child-read-own-node",
        )
        self._state.events.append("child.tool.completed")
        self._state.child_denial = await self._registry.execute(
            "patch_plan_nodes",
            {
                "add_nodes": [
                    {
                        "id": "child-must-not-create",
                        "title": "Forbidden child node",
                        "goal": "This parent-only mutation must be denied",
                        "node_type": "research",
                        "files": [],
                        "tests": [],
                    }
                ]
            },
            tool_call_id="child-parent-only-tool-denied",
        )
        assert self._state.child_denial["status"] == "failed"
        assert self._state.child_denial["error_code"] == "role_capability_denied"

        if self._state.cancellation_race:
            while not self._state.release_child.is_set():
                try:
                    await self._state.release_child.wait()
                except asyncio.CancelledError:
                    self._state.child_cancelled.set()

        self._state.events.append("child.provider.terminal")
        return MappingProposalSchema(
            role="mapping",
            terminal_status="completed",
            reason="",
            summary="child-provider-completed",
            annotations=[],
            evidence_refs=[],
        )


@dataclass
class _ChildSetupFailureState:
    dispatch_result: dict[str, Any] | None = None
    await_result: dict[str, Any] | None = None
    child_provider_calls: int = 0


class _ParentChildSetupFailureProvider:
    name = "scripted-parent-child-setup-failure"

    def __init__(
        self,
        registry: AgentToolRegistry,
        state: _ChildSetupFailureState,
    ) -> None:
        self._registry = registry
        self._state = state

    async def generate(self, _context) -> AgentProposalSchema:
        await _execute_completed(
            self._registry,
            "patch_plan_nodes",
            {
                "add_nodes": [
                    {
                        "id": "child-setup-failure",
                        "title": "Child setup failure",
                        "goal": "Finalize a child that cannot start",
                        "node_type": "research",
                        "files": [],
                        "tests": [],
                    }
                ]
            },
            tool_call_id="parent-create-setup-failure-node",
        )
        self._state.dispatch_result = await _execute_completed(
            self._registry,
            "dispatch_child_agent",
            {"node_id": "child-setup-failure", "target_role": "mapping"},
            tool_call_id="parent-dispatch-setup-failure-child",
        )
        attempt_id = str(self._state.dispatch_result["attempt_id"])
        self._state.await_result = await self._registry.execute(
            "await_child_result",
            {"attempt_id": attempt_id},
            tool_call_id="parent-await-setup-failure-child",
        )
        assert self._state.await_result.get("status") == "failed"
        return PlanningProposalSchema(
            role="planning",
            terminal_status="completed",
            reason="",
            summary="child-setup-failure-finalized",
            orchestration_summary="failed child attempt was durably finalized",
            child_attempt_ids=[attempt_id],
        )


class _UnexpectedChildProvider:
    name = "unexpected-child-provider"

    def __init__(self, state: _ChildSetupFailureState) -> None:
        self._state = state

    async def generate(self, _context) -> AgentProposalSchema:
        self._state.child_provider_calls += 1
        raise AssertionError("injected setup failures must not call the Child Provider")


def _install_scripted_provider_factory(client, monkeypatch, state: _FlowState) -> None:
    gateway = gateway_for_client(client)

    def create_provider(context=None, **kwargs):
        assert context is not None
        registry = kwargs.get("tool_registry")
        assert isinstance(registry, AgentToolRegistry)
        raw_role = getattr(context, "role", None)
        role = str(getattr(raw_role, "value", raw_role))
        if role == "mapping":
            return _MappingChildProvider(registry, state, role=role)
        return _ParentSameTurnProvider(registry, state)

    monkeypatch.setattr(gateway._provider_factory, "create", create_provider)


def _install_setup_failure_provider_factory(
    client,
    monkeypatch,
    state: _ChildSetupFailureState,
) -> None:
    gateway = gateway_for_client(client)

    def create_provider(context=None, **kwargs):
        assert context is not None
        registry = kwargs.get("tool_registry")
        assert isinstance(registry, AgentToolRegistry)
        if context.role == "planning":
            return _ParentChildSetupFailureProvider(registry, state)
        return _UnexpectedChildProvider(state)

    monkeypatch.setattr(gateway._provider_factory, "create", create_provider)


def _assert_durable_attempt(root: Path, state: _FlowState) -> None:
    with closing(sqlite3.connect(root / ".bridle" / "plan.db")) as connection:
        attempt = connection.execute(
            "SELECT attempt_id, generation, status, provider_request_state "
            "FROM child_attempts WHERE attempt_id = ?",
            (state.attempt_id,),
        ).fetchone()
        result = connection.execute(
            "SELECT attempt_id, result_json, node_resolution "
            "FROM child_attempt_results WHERE attempt_id = ?",
            (state.attempt_id,),
        ).fetchone()
    assert attempt == (state.attempt_id, 1, "completed", "finished")
    assert result is not None
    assert result[0] == state.attempt_id
    assert "child-provider-completed" in result[1]
    assert result[2] == "applied"


@pytest.mark.asyncio
async def test_parent_awaits_real_child_provider_in_the_same_generate_loop(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = test_workspace / "parent-child-same-turn"
    root.mkdir()
    _project, session = await _open_ready_session(client, root)
    state = _FlowState()
    _install_scripted_provider_factory(client, monkeypatch, state)

    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "dispatch and await a real child in this turn"},
        timeout=3.0,
    )

    assert state.child_started.is_set(), (
        "the production child task is still gated on parent generate() completion"
    )
    assert response.status_code == 201, response.text
    assert response.json()["content"] == "parent-finished-after-child"
    assert state.parent_provider_calls == 1
    assert state.child_provider_calls == 1
    assert state.child_read_result is not None
    assert state.child_read_result["id"] == "same-turn-child"
    assert state.child_denial is not None
    assert state.child_denial["error_code"] == "role_capability_denied"
    assert state.first_await == state.second_await
    assert state.events.index("parent.dispatch.started") < state.events.index(
        "child.provider.started"
    )
    assert state.events.index("child.tool.completed") < state.events.index(
        "parent.await.completed"
    )
    assert state.events.index("parent.await.completed") < state.events.index(
        "parent.provider.terminal"
    )
    _assert_durable_attempt(root, state)
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["create_runtime", "child_task"])
async def test_child_setup_failure_is_durably_finalized_without_leaks(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    root = test_workspace / f"child-setup-failure-{failure_mode}"
    root.mkdir()
    project, session = await _open_ready_session(client, root)
    state = _ChildSetupFailureState()
    _install_setup_failure_provider_factory(client, monkeypatch, state)
    gateway = gateway_for_client(client)
    host, _coordinator = await gateway._components_for(db)
    original_create_runtime = host.create_runtime

    async def fail_child_setup(**kwargs):
        if kwargs["role"] is RuntimeRole.CHILD:
            if failure_mode == "create_runtime":
                raise RuntimeError("injected_child_ready_failure")

            async def fail_child_task(_handle) -> None:
                raise RuntimeError("injected_child_task_failure")

            kwargs["task_factory"] = fail_child_task
        return await original_create_runtime(**kwargs)

    monkeypatch.setattr(host, "create_runtime", fail_child_setup)
    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": f"finalize {failure_mode} child failure"},
        timeout=3.0,
    )

    assert response.status_code == 201, response.text
    assert response.json()["content"] == "child-setup-failure-finalized"
    assert state.child_provider_calls == 0
    assert state.dispatch_result is not None
    assert state.await_result is not None
    attempt_id = str(state.dispatch_result["attempt_id"])
    assert state.await_result["status"] == "failed"
    result = ProjectPlanStore(
        root,
        project_id=project["id"],
    ).get_child_attempt_result(attempt_id)
    assert result["result_status"] == "failed"
    assert result["node_resolution"] == "applied"
    assert result["result"]["error_code"] == "RuntimeError"
    assert result["result"]["message"] == (
        "injected_child_ready_failure"
        if failure_mode == "create_runtime"
        else "injected_child_task_failure"
    )
    db.expire_all()
    receipt = (
        await db.execute(
            select(RuntimeChildAttemptReceiptRecord).where(
                RuntimeChildAttemptReceiptRecord.attempt_id == attempt_id
            )
        )
    ).scalar_one()
    assert receipt.result_message_id == f"child-result-{attempt_id}"
    assert all(
        handle.spec.role is not RuntimeRole.CHILD
        for _, active_host, _ in gateway._runtime_components.values()
        for handle in active_host.active_handles()
        if handle.spec.session_id == session["id"]
    )
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_parent_cancel_wins_against_a_late_child_result(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = test_workspace / "parent-child-cancel-race"
    root.mkdir()
    project, session = await _open_ready_session(client, root)
    state = _FlowState(cancellation_race=True)
    _install_scripted_provider_factory(client, monkeypatch, state)

    submitted = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={
            "content": "cancel after the child provider starts",
            "idempotency_key": "parent-child-cancel-race",
        },
    )
    assert submitted.status_code == 202, submitted.text
    turn_id = submitted.json()["turn_id"]
    try:
        await asyncio.wait_for(state.child_started.wait(), timeout=1.5)
    except TimeoutError as exc:
        raise AssertionError(
            "child provider did not start while the parent provider was still awaiting it"
        ) from exc
    await asyncio.wait_for(state.parent_await_started.wait(), timeout=1.0)

    cancel_task = asyncio.create_task(client.post(f"/api/v1/turns/{turn_id}/cancel"))
    cancel_requested = False
    for _ in range(100):
        current = await client.get(f"/api/v1/turns/{turn_id}")
        payload = current.json()
        if payload.get("cancel_requested_at") is not None or payload["status"] == "cancelled":
            cancel_requested = True
            break
        await asyncio.sleep(0.01)
    assert cancel_requested, "the parent cancellation CAS was not persisted"

    state.release_child.set()
    cancelled = await asyncio.wait_for(cancel_task, timeout=3.0)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["result_message_id"] is None
    assert state.child_provider_calls == 1

    with closing(sqlite3.connect(root / ".bridle" / "plan.db")) as connection:
        resolution = connection.execute(
            "SELECT node_resolution FROM child_attempt_results WHERE attempt_id = ?",
            (state.attempt_id,),
        ).fetchone()
    assert resolution == ("skipped_cancelled",)
    assert ProjectPlanStore(
        root,
        project_id=project["id"],
    ).get_node("same-turn-child")["status"] != "completed"

    db.expire_all()
    child_runtimes = (
        await db.execute(
            select(AgentRuntimeRecord).where(
                AgentRuntimeRecord.session_id == session["id"],
                AgentRuntimeRecord.runtime_type == "child",
            )
        )
    ).scalars().all()
    assert child_runtimes
    assert {record.status for record in child_runtimes} == {"DESTROYED"}
    assert all(
        handle.spec.role is not RuntimeRole.CHILD
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
    )
    parent_handles = [
        handle
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
        and handle.spec.role is RuntimeRole.PARENT
    ]
    assert len(parent_handles) == 1
    assert parent_handles[0].task is not None
    assert not parent_handles[0].task.done()
    await client.post(f"/api/v1/sessions/{session['id']}/close")
