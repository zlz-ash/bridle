from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from backend.tests.agent.runtime.test_agent_runtime_host import (
    _claimed_mailbox,
    _database,
    _grant,
)


@pytest.mark.asyncio
async def test_runtime_capability_view_freezes_candidates_but_requires_turn_context(
) -> None:
    from datetime import UTC, datetime, timedelta

    from bridle.agent.runtime.agent_runtime import CapabilityView
    from bridle.agent.runtime.authorization import (
        AgentAuthorizationService,
        AgentIdentity,
        AgentRole,
        BudgetGrant,
        RuntimeAuthorizationContext,
        ToolGrant,
    )

    now = datetime(2026, 7, 31, 8, 0, tzinfo=UTC)
    decision_events: list[dict[str, object]] = []
    service = AgentAuthorizationService(
        clock=lambda: now,
        decision_logger=lambda event: decision_events.append(dict(event)),
    )
    parent = service.resolve(
        identity=AgentIdentity(
            principal_id="parent",
            role=AgentRole.COORDINATOR,
            project_id="project-capability",
            session_id="session-1",
            agent_id="parent",
        ),
        policy_version="v1",
        tool_grants=(
            ToolGrant("read_project_map"),
            ToolGrant("patch_plan_nodes"),
        ),
    )
    turn = service.derive(
        parent,
        identity=parent.identity,
        resource_scopes=(),
        tool_grants=(ToolGrant("read_project_map"),),
        skill_grants=(),
        budget_grant=BudgetGrant(),
        expires_at=now + timedelta(minutes=1),
    )
    turn_context = RuntimeAuthorizationContext(
        authorization_service=service,
        grant=turn,
        project_id="project-capability",
        session_id="session-1",
        agent_id="parent",
        generation=1,
        candidate_tool_ids=frozenset({"read_project_map"}),
        turn_id="turn-1",
    )
    root_context = RuntimeAuthorizationContext(
        authorization_service=service,
        grant=parent,
        project_id="project-capability",
        session_id="session-1",
        agent_id="parent",
        generation=1,
        candidate_tool_ids=frozenset(
            {"read_project_map", "patch_plan_nodes"}
        ),
        turn_id="turn-1",
    )
    calls: list[tuple[str, dict[str, object]]] = []

    async def allowed(arguments):
        calls.append(("allowed", arguments))
        return {"status": "completed", "content": arguments}

    async def hidden(arguments):
        calls.append(("hidden", arguments))
        return {"status": "completed", "content": arguments}

    source_tools = {
        "read_project_map": allowed,
        "patch_plan_nodes": hidden,
    }
    view = CapabilityView(
        grant=parent,
        tools=source_tools,
        authorization_context=root_context,
    )

    assert view.list_tools() == ()
    assert view.tool_manifest() == ()
    missing_context = await view.execute_tool("read_project_map", {"value": 0})
    assert missing_context["error_code"] == "runtime_turn_authorization_required"
    assert decision_events[-1]["reason"] == "runtime_turn_authorization_required"

    assert view.list_tools(turn_context) == ("read_project_map",)
    assert view.tool_manifest(turn_context) == ({"id": "read_project_map"},)
    result = await view.execute_tool(
        "read_project_map",
        {"value": 7},
        authorization_context=turn_context,
    )
    assert result["content"]["value"] == 7
    wrong_turn_context = replace(turn_context, turn_id="turn-2")
    assert view.list_tools(wrong_turn_context) == ()
    wrong_turn = await view.execute_tool(
        "read_project_map",
        {"value": 99},
        authorization_context=wrong_turn_context,
    )
    assert wrong_turn["error_code"] == "runtime_authorization_context_mismatch"
    denied = await view.execute_tool(
        "patch_plan_nodes",
        {},
        authorization_context=turn_context,
    )
    assert denied["error_code"] == "tool_not_granted"
    assert calls == [("allowed", {"value": 7})]

    source_tools["read_project_map"] = hidden
    root_bypass = await view.execute_tool(
        "patch_plan_nodes",
        {},
        authorization_context=root_context,
    )
    assert root_bypass["error_code"] == "runtime_turn_authorization_invalid"

    delayed = view.execute_tool(
        "read_project_map",
        {"value": 8},
        authorization_context=turn_context,
    )
    parent.revocation.revoke()
    revoked = await delayed
    assert revoked["error_code"] == "grant_revoked"
    assert calls == [("allowed", {"value": 7})]
    assert view.list_tools(turn_context) == ()
    assert view.tool_manifest(turn_context) == ()


@pytest.mark.asyncio
async def test_raw_capability_view_rechecks_turn_expiry_before_await() -> None:
    from datetime import UTC, datetime, timedelta

    from bridle.agent.runtime.agent_runtime import CapabilityView
    from bridle.agent.runtime.authorization import (
        AgentAuthorizationService,
        AgentIdentity,
        AgentRole,
        BudgetGrant,
        RuntimeAuthorizationContext,
        ToolGrant,
    )

    now = [datetime(2026, 7, 31, 8, 0, tzinfo=UTC)]
    deadline = now[0] + timedelta(minutes=1)
    decisions: list[dict[str, object]] = []
    service = AgentAuthorizationService(
        clock=lambda: now[0],
        decision_logger=lambda event: decisions.append(dict(event)),
    )
    parent = service.resolve(
        identity=AgentIdentity(
            principal_id="parent-expiry",
            role=AgentRole.COORDINATOR,
            project_id="project-capability-expiry",
            session_id="session-expiry",
            run_id="run-expiry",
            agent_id="parent-expiry",
        ),
        policy_version="v1",
        tool_grants=(ToolGrant("read_project_map"),),
    )
    turn = service.derive(
        parent,
        identity=parent.identity,
        resource_scopes=(),
        tool_grants=(ToolGrant("read_project_map"),),
        skill_grants=(),
        budget_grant=BudgetGrant(),
        expires_at=deadline,
    )
    root_context = RuntimeAuthorizationContext(
        authorization_service=service,
        grant=parent,
        project_id="project-capability-expiry",
        session_id="session-expiry",
        agent_id="parent-expiry",
        generation=1,
        candidate_tool_ids=frozenset({"read_project_map"}),
        trace_id="trace-expiry",
        turn_id="turn-expiry",
        node_id="node-expiry",
    )
    turn_context = replace(root_context, grant=turn)
    calls: list[dict[str, object]] = []

    async def handler(arguments):
        calls.append(arguments)
        return {"status": "completed"}

    view = CapabilityView(
        grant=parent,
        tools={"read_project_map": handler},
        authorization_context=root_context,
    )
    delayed = view.execute_tool(
        "read_project_map",
        {"value": 1},
        authorization_context=turn_context,
    )

    now[0] = deadline
    result = await delayed

    assert result["error_code"] == "grant_expired"
    assert calls == []
    assert len(decisions) == 1
    assert decisions[0]["reason"] == "grant_expired"
    assert decisions[0]["trace_id"] == "trace-expiry"
    assert decisions[0]["turn_id"] == "turn-expiry"
    assert decisions[0]["run_id"] == "run-expiry"


@pytest.mark.asyncio
async def test_host_refreshes_parent_capabilities_without_reusing_old_turn_handlers(
    test_workspace: Path,
) -> None:
    from bridle.agent.runtime.agent_runtime import RuntimeRole
    from bridle.agent.runtime.authorization import (
        AgentAuthorizationService,
        AgentIdentity,
        AgentRole,
        BudgetGrant,
        RuntimeAuthorizationContext,
        ToolGrant,
    )
    from bridle.agent.runtime.host import AgentRuntimeHost

    service = AgentAuthorizationService()
    parent_grant = service.resolve(
        identity=AgentIdentity(
            principal_id="parent",
            role=AgentRole.COORDINATOR,
            project_id="project-refresh",
            session_id="session-1",
            agent_id="parent",
        ),
        policy_version="v1",
        tool_grants=(ToolGrant("visible"),),
    )
    parent_context = RuntimeAuthorizationContext(
        authorization_service=service,
        grant=parent_grant,
        project_id="project-refresh",
        session_id="session-1",
        agent_id="parent",
        generation=1,
        candidate_tool_ids=frozenset({"visible"}),
        turn_id="turn-1",
    )
    calls: list[str] = []

    async def first_handler(_arguments):
        calls.append("first")
        return {"status": "completed", "handler": "first"}

    async def second_handler(_arguments):
        calls.append("second")
        return {"status": "completed", "handler": "second"}

    assert hasattr(AgentRuntimeHost, "refresh_capabilities")
    engine, sessions = await _database(test_workspace)
    host = AgentRuntimeHost(sessions)
    handle = await host.create_runtime(
        role=RuntimeRole.PARENT,
        project_id="project-refresh",
        session_id="session-1",
        agent_id="parent",
        generation=1,
        grant=parent_grant,
        tools={"visible": first_handler},
        authorization_context=parent_context,
    )
    old_view = handle.capabilities
    first_turn_grant = service.derive(
        parent_grant,
        identity=parent_grant.identity,
        resource_scopes=(),
        tool_grants=(ToolGrant("visible"),),
        skill_grants=(),
        budget_grant=BudgetGrant(),
    )
    first_turn_context = replace(parent_context, grant=first_turn_grant)
    assert (
        await old_view.execute_tool(
            "visible",
            {},
            authorization_context=first_turn_context,
        )
    )["handler"] == "first"

    second_parent_context = replace(parent_context, turn_id="turn-2")
    host.refresh_capabilities(
        handle,
        tools={"visible": second_handler},
        authorization_context=second_parent_context,
    )
    second_turn_grant = service.derive(
        parent_grant,
        identity=parent_grant.identity,
        resource_scopes=(),
        tool_grants=(ToolGrant("visible"),),
        skill_grants=(),
        budget_grant=BudgetGrant(),
    )
    second_turn_context = replace(
        second_parent_context,
        grant=second_turn_grant,
    )
    first_turn_grant.revocation.revoke()

    stale_old_turn = await old_view.execute_tool(
        "visible",
        {},
        authorization_context=first_turn_context,
    )
    stale_new_turn = await old_view.execute_tool(
        "visible",
        {},
        authorization_context=second_turn_context,
    )
    current = await handle.capabilities.execute_tool(
        "visible",
        {},
        authorization_context=second_turn_context,
    )

    assert stale_old_turn["error_code"] == "grant_revoked"
    assert stale_new_turn["error_code"] == "runtime_authorization_context_mismatch"
    assert current["handler"] == "second"
    assert calls == ["first", "second"]

    await host.destroy(handle)
    await engine.dispose()


@pytest.mark.asyncio
async def test_registry_backed_direct_call_uses_turn_resource_grant_once(
    test_workspace: Path,
) -> None:
    from bridle.agent.runtime.agent_runtime import CapabilityView
    from bridle.agent.runtime.authorization import (
        AgentAuthorizationService,
        AgentIdentity,
        AgentRole,
        BudgetGrant,
        ResourceScope,
        RuntimeAuthorizationContext,
        ToolGrant,
    )
    from bridle.agent.safety.sandbox_policy import SandboxPolicy
    from bridle.agent.tools.registry import AgentToolRegistry
    from bridle.agent.tools.sandboxed_executor import SandboxedToolExecutor

    decisions: list[dict[str, object]] = []
    service = AgentAuthorizationService(
        decision_logger=lambda event: decisions.append(dict(event))
    )
    parent = service.resolve(
        identity=AgentIdentity(
            principal_id="parent",
            role=AgentRole.COORDINATOR,
            project_id="project-capability",
            session_id="session-1",
            agent_id="parent",
        ),
        policy_version="v1",
        resource_scopes=(
            ResourceScope(
                "map_revision",
                frozenset({"read"}),
                (("project_id", "project-capability"),),
            ),
        ),
        tool_grants=(ToolGrant("read_project_map"),),
    )
    turn = service.derive(
        parent,
        identity=parent.identity,
        resource_scopes=(),
        tool_grants=(ToolGrant("read_project_map"),),
        skill_grants=(),
        budget_grant=BudgetGrant(),
    )
    parent_context = RuntimeAuthorizationContext(
        authorization_service=service,
        grant=parent,
        project_id="project-capability",
        session_id="session-1",
        agent_id="parent",
        generation=1,
        candidate_tool_ids=frozenset({"read_project_map"}),
    )
    turn_context = RuntimeAuthorizationContext(
        authorization_service=service,
        grant=turn,
        project_id="project-capability",
        session_id="session-1",
        agent_id="parent",
        generation=1,
        candidate_tool_ids=frozenset({"read_project_map"}),
    )
    handler_calls: list[dict[str, object]] = []

    async def read_project_map(arguments):
        handler_calls.append(arguments)
        return {"status": "completed", "content": arguments}

    policy = SandboxPolicy.for_run(
        run_id="runtime-capability",
        node_id="node-1",
        workspace_root=test_workspace,
        allowed_files=[],
        node_tests=[],
    )
    registry = AgentToolRegistry(
        SandboxedToolExecutor(policy),
        runtime_handlers={"read_project_map": read_project_map},
        role_capabilities={"read_project_map": {"allowed": True}},
        authorization_context=parent_context,
    )
    view = CapabilityView(
        grant=parent,
        tool_registry=registry,
        authorization_context=parent_context,
    )

    assert view.list_tools(turn_context) == ("read_project_map",)
    result = await view.execute_tool(
        "read_project_map",
        {},
        authorization_context=turn_context,
    )

    assert result["error_code"] == "default_deny"
    assert handler_calls == []
    assert len(decisions) == 1
    assert decisions[0]["allowed"] is False
    assert decisions[0]["resource_type"] == "map_revision"


@pytest.mark.asyncio
async def test_child_view_is_parent_subset_and_revocation_replaces_generation(
    test_workspace: Path,
) -> None:
    from bridle.agent.runtime.agent_runtime import RuntimeRole, RuntimeState
    from bridle.agent.runtime.authorization import (
        AgentAuthorizationService,
        AgentIdentity,
        AgentRole,
        BudgetGrant,
        ToolGrant,
    )
    from bridle.agent.runtime.host import AgentRuntimeHost
    from bridle.agent.runtime.persistence import get_runtime_record
    from bridle.agent.runtime.persistent_mailbox import PersistentMailbox

    engine, sessions = await _database(test_workspace)
    service = AgentAuthorizationService()
    parent_grant = _grant(
        "project-revoke",
        tools=("one", "two"),
        agent_id="parent",
    )
    child_grant = service.derive(
        parent_grant,
        identity=AgentIdentity(
            principal_id="child",
            role=AgentRole.IMPLEMENTER,
            project_id="project-revoke",
            session_id="session-1",
            agent_id="child",
        ),
        resource_scopes=(),
        tool_grants=(ToolGrant("one"),),
        skill_grants=(),
        budget_grant=BudgetGrant(),
    )
    tools = {"one": lambda arguments: arguments, "two": lambda arguments: arguments}
    host = AgentRuntimeHost(sessions)
    parent_mailbox, parent_target = _claimed_mailbox(
        test_workspace,
        project_id="project-revoke",
        agent_id="parent",
        consumer_id="revoke-parent-owner",
    )
    child_mailbox, child_target = _claimed_mailbox(
        test_workspace,
        project_id="project-revoke",
        agent_id="child",
        consumer_id="revoke-child-owner",
    )
    parent_task_finished = asyncio.Event()
    child_task_finished = asyncio.Event()

    async def parent_runtime_task(_handle) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            parent_task_finished.set()

    async def child_runtime_task(_handle) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            child_task_finished.set()

    parent = await host.create_runtime(
        role=RuntimeRole.PARENT,
        project_id="project-revoke",
        session_id="session-1",
        agent_id="parent",
        generation=1,
        grant=parent_grant,
        tools=tools,
        task_factory=parent_runtime_task,
        mailbox=parent_mailbox,
    )
    child = await host.create_runtime(
        role=RuntimeRole.CHILD,
        project_id="project-revoke",
        session_id="session-1",
        agent_id="child",
        generation=1,
        parent=parent,
        grant=child_grant,
        tools=tools,
        task_factory=child_runtime_task,
        mailbox=child_mailbox,
    )
    child_turn_grant = service.derive(
        child_grant,
        identity=child_grant.identity,
        resource_scopes=(),
        tool_grants=(ToolGrant("one"),),
        skill_grants=(),
        budget_grant=BudgetGrant(),
    )
    from bridle.agent.runtime.authorization import RuntimeAuthorizationContext

    child_turn_context = RuntimeAuthorizationContext(
        authorization_service=service,
        grant=child_turn_grant,
        project_id="project-revoke",
        session_id="session-1",
        agent_id="child",
        generation=1,
        candidate_tool_ids=frozenset({"one"}),
    )
    assert child.capabilities.list_tools(child_turn_context) == ("one",)
    with pytest.raises(Exception, match="scope_escalation"):
        await host.create_runtime(
            role=RuntimeRole.CHILD,
            project_id="project-revoke",
            session_id="session-1",
            agent_id="bad-child",
            generation=1,
            parent=child,
            grant=parent_grant,
            tools=tools,
        )

    await host.revoke(parent)
    await asyncio.wait_for(parent_task_finished.wait(), timeout=1)
    await asyncio.wait_for(child_task_finished.wait(), timeout=1)
    assert parent.state == child.state == RuntimeState.DESTROYED
    assert child.capabilities.list_tools(child_turn_context) == ()
    assert parent.task is not None and parent.task.cancelled()
    assert child.task is not None and child.task.cancelled()
    assert parent not in host.active_handles()
    assert child not in host.active_handles()
    async with sessions() as session:
        parent_record = await get_runtime_record(session, parent.spec.runtime_id)
        child_record = await get_runtime_record(session, child.spec.runtime_id)
        assert parent_record.status == RuntimeState.DESTROYED
        assert child_record.status == RuntimeState.DESTROYED
    parent_replacement = PersistentMailbox(
        parent_mailbox.database_path,
        project_id="project-revoke",
        consumer_id="revoke-parent-replacement",
        default_target=parent_target,
    )
    child_replacement = PersistentMailbox(
        child_mailbox.database_path,
        project_id="project-revoke",
        consumer_id="revoke-child-replacement",
        default_target=child_target,
    )
    assert parent_replacement.claim(parent_target).status == "claimed"
    assert child_replacement.claim(child_target).status == "claimed"
    await parent_replacement.close()
    await child_replacement.close()
    replacement = await host.create_runtime(
        role=RuntimeRole.PARENT,
        project_id="project-revoke",
        session_id="session-1",
        agent_id="parent",
        generation=2,
        grant=_grant("project-revoke", tools=("two",), agent_id="parent"),
        tools=tools,
    )
    assert replacement.spec.generation == 2
    replacement_turn = service.derive(
        replacement.grant,
        identity=replacement.grant.identity,
        resource_scopes=(),
        tool_grants=(ToolGrant("two"),),
        skill_grants=(),
        budget_grant=BudgetGrant(),
    )
    replacement_context = RuntimeAuthorizationContext(
        authorization_service=service,
        grant=replacement_turn,
        project_id="project-revoke",
        session_id="session-1",
        agent_id="parent",
        generation=2,
        candidate_tool_ids=frozenset({"two"}),
    )
    assert replacement.capabilities.list_tools(replacement_context) == ("two",)
    await engine.dispose()
