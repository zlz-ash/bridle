"""Contracts for durable asynchronous Gateway Turn execution."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bridle.agent.runtime.schemas import (
    AgentContext,
    AgentProposalSchema,
    ExecutingProposalSchema,
    MappingProposalSchema,
    PlanningProposalSchema,
    SidecarProposalSchema,
)
from bridle.database import configure_sqlite_engine
from bridle.features.project_map.store import ProjectPlanStore
from bridle.features.sessions.turn_service import ProjectTurnService
from bridle.models.base import Base
from bridle.models.project_message import ProjectMessageRecord
from tests.helpers.app_factory import create_test_app
from tests.helpers.gateway import gateway_for_client
from tests.helpers.providers import FakeAgentProvider


@pytest_asyncio.fixture
async def async_turn_client(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[AsyncClient, None]:
    runtime_dir = test_workspace / ".ai-dev-runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    database_path = runtime_dir / "async-turn.sqlite3"
    engine = configure_sqlite_engine(
        create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    )
    sessions = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    app = await create_test_app(
        monkeypatch,
        test_workspace,
        session_factory=sessions,
    )
    transport = ASGITransport(app=app)
    try:
        async with app.router.lifespan_context(app), AsyncClient(
            transport=transport,
            base_url="http://test",
        ) as client:
            yield client
    finally:
        await engine.dispose()


async def _open_ready_session(client: Any, root: Path) -> dict[str, Any]:
    root.mkdir(parents=True)
    opened = await client.post("/api/v1/projects/open", json={"path": str(root)})
    assert opened.status_code == 200, opened.text
    project = opened.json()
    store = ProjectPlanStore(root, project_id=project["id"])
    store.rescan()
    store.run_semantic_scan()
    created = await client.post(
        "/api/v1/sessions",
        json={"project_id": project["id"], "title": "Async Turn"},
    )
    assert created.status_code == 201, created.text
    return created.json()


async def _wait_turn(
    client: Any,
    turn_id: str,
    *,
    statuses: set[str],
    timeout: float = 3.0,
) -> dict[str, Any]:
    async def poll() -> dict[str, Any]:
        while True:
            response = await client.get(f"/api/v1/turns/{turn_id}")
            assert response.status_code == 200, response.text
            turn = response.json()
            if turn["status"] in statuses:
                return turn
            await asyncio.sleep(0.01)

    return await asyncio.wait_for(poll(), timeout=timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "proposal_type"),
    [
        ("planning", PlanningProposalSchema),
        ("mapping", MappingProposalSchema),
        ("executing", ExecutingProposalSchema),
        ("sidecar", SidecarProposalSchema),
    ],
)
async def test_fake_provider_returns_schema_for_context_role(
    role: str,
    proposal_type: type[AgentProposalSchema],
) -> None:
    proposal = await FakeAgentProvider().generate(
        AgentContext(
            role=role,
            instruction="Return the role-specific test proposal.",
            node={"id": "role-node"},
            allowed_files=["src/example.py"],
            tests=["echo ok"],
        )
    )

    assert type(proposal) is proposal_type
    assert proposal.role == role
    assert proposal.terminal_status == (
        "blocked" if role == "executing" else "completed"
    )


@pytest.mark.asyncio
async def test_submit_returns_before_provider_and_reuses_one_snapshot_task(
    async_turn_client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = async_turn_client
    session = await _open_ready_session(client, test_workspace / "async-barrier")
    provider_entered = asyncio.Event()
    release_provider = asyncio.Event()
    captured_roles: list[str] = []
    provider_calls = 0

    class _BarrierProvider:
        name = "barrier"

        async def generate(self, context: Any) -> AgentProposalSchema:
            nonlocal provider_calls
            provider_calls += 1
            provider_entered.set()
            await release_provider.wait()
            captured_roles.append(context.accessible_context["session_role"])
            assert context.role == "planning"
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="async reply",
                orchestration_summary="async reply",
            )

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        lambda *_args, **_kwargs: _BarrierProvider(),
    )

    submitted = await asyncio.wait_for(
        client.post(
            f"/api/v1/sessions/{session['id']}/turns",
            json={"content": "freeze this role", "idempotency_key": "same-key"},
        ),
        timeout=1,
    )
    assert submitted.status_code == 202, submitted.text
    turn_id = submitted.json()["turn_id"]
    await asyncio.wait_for(provider_entered.wait(), timeout=2)
    assert not release_provider.is_set()

    changed = await client.post(
        f"/api/v1/sessions/{session['id']}/role",
        json={"role": "mapping", "actor": "user"},
    )
    assert changed.status_code == 200, changed.text

    async def forbidden_reenqueue(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("idempotent replay must not enqueue runtime input")

    monkeypatch.setattr(
        gateway_for_client(client),
        "_enqueue_turn_mail",
        forbidden_reenqueue,
    )
    duplicate = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "freeze this role", "idempotency_key": "same-key"},
    )
    assert duplicate.status_code == 202, duplicate.text
    assert duplicate.json()["turn_id"] == turn_id
    assert provider_calls == 1
    mismatch = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "different content", "idempotency_key": "same-key"},
    )
    assert mismatch.status_code == 409, mismatch.text
    assert mismatch.json()["code"] == "turn_idempotency_conflict"

    running = await _wait_turn(client, turn_id, statuses={"running"})
    assert running["provider_request_state"] == "started"
    release_provider.set()
    completed = await _wait_turn(client, turn_id, statuses={"completed"})
    assert completed["result_message_id"] is not None
    assert captured_roles == ["planning"]
    assert provider_calls == 1


@pytest.mark.asyncio
async def test_idempotent_replay_reschedules_queued_turn_after_post_commit_failure(
    async_turn_client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = async_turn_client
    session = await _open_ready_session(client, test_workspace / "async-replay-recovery")
    gateway = gateway_for_client(client)
    original_enqueue = gateway._enqueue_turn_mail
    enqueue_calls = 0
    provider_calls = 0

    async def fail_first_enqueue(*args: Any, **kwargs: Any) -> int | None:
        nonlocal enqueue_calls
        enqueue_calls += 1
        if enqueue_calls == 1:
            raise RuntimeError("post_commit_enqueue_failure")
        return await original_enqueue(*args, **kwargs)

    class _CountingProvider:
        name = "idempotent-recovery"

        async def generate(self, context: Any) -> AgentProposalSchema:
            nonlocal provider_calls
            provider_calls += 1
            assert context.role == "planning"
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="recovered exactly once",
                orchestration_summary="recovered exactly once",
            )

    monkeypatch.setattr(gateway, "_enqueue_turn_mail", fail_first_enqueue)
    monkeypatch.setattr(
        gateway._provider_factory,
        "create",
        lambda *_args, **_kwargs: _CountingProvider(),
    )
    request = {"content": "recover committed turn", "idempotency_key": "recover-key"}

    with pytest.raises(RuntimeError, match="post_commit_enqueue_failure"):
        await client.post(
            f"/api/v1/sessions/{session['id']}/turns",
            json=request,
        )
    persisted = await client.get(f"/api/v1/sessions/{session['id']}/turns")
    assert persisted.status_code == 200, persisted.text
    assert len(persisted.json()) == 1
    turn_id = persisted.json()[0]["turn_id"]
    assert persisted.json()[0]["status"] == "queued"
    assert turn_id not in gateway._turn_tasks

    replay = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json=request,
    )

    assert replay.status_code == 202, replay.text
    assert replay.json()["turn_id"] == turn_id
    completed = await _wait_turn(client, turn_id, statuses={"completed"})
    assert completed["result_message_id"] is not None
    assert enqueue_calls >= 2
    assert provider_calls == 1


@pytest.mark.asyncio
async def test_cancel_turn_is_idempotent_and_joins_provider_task(
    async_turn_client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = async_turn_client
    session = await _open_ready_session(client, test_workspace / "async-cancel")
    provider_entered = asyncio.Event()
    provider_cancelled = asyncio.Event()

    class _CancelledProvider:
        name = "cancelled"

        async def generate(self, _context: Any) -> AgentProposalSchema:
            provider_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                provider_cancelled.set()
                raise

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        lambda *_args, **_kwargs: _CancelledProvider(),
    )
    submitted = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "cancel me", "idempotency_key": "cancel-key"},
    )
    assert submitted.status_code == 202, submitted.text
    turn_id = submitted.json()["turn_id"]
    await asyncio.wait_for(provider_entered.wait(), timeout=2)

    first = await client.post(f"/api/v1/turns/{turn_id}/cancel")
    second = await client.post(f"/api/v1/turns/{turn_id}/cancel")

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["status"] == "cancelled"
    assert second.json()["status"] == "cancelled"
    await asyncio.wait_for(provider_cancelled.wait(), timeout=2)
    await asyncio.sleep(0)
    assert turn_id not in gateway_for_client(client)._turn_tasks


@pytest.mark.asyncio
async def test_cancel_fence_rejects_provider_success_after_cancellation(
    async_turn_client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = async_turn_client
    session = await _open_ready_session(client, test_workspace / "async-cancel-fence")
    provider_entered = asyncio.Event()
    cancellation_observed = asyncio.Event()

    class _CancellationResistantProvider:
        name = "cancellation-resistant"

        async def generate(self, context: Any) -> AgentProposalSchema:
            assert context.role == "planning"
            provider_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancellation_observed.set()
                return PlanningProposalSchema(
                    role="planning",
                    terminal_status="completed",
                    reason="",
                    summary="must not persist",
                    orchestration_summary="must not persist",
                )

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        lambda *_args, **_kwargs: _CancellationResistantProvider(),
    )
    submitted = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "cancel at barrier", "idempotency_key": "cancel-fence"},
    )
    assert submitted.status_code == 202, submitted.text
    turn_id = submitted.json()["turn_id"]
    await asyncio.wait_for(provider_entered.wait(), timeout=2)

    cancelled = await client.post(f"/api/v1/turns/{turn_id}/cancel")

    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    await asyncio.wait_for(cancellation_observed.wait(), timeout=2)
    persisted = await client.get(f"/api/v1/turns/{turn_id}")
    assert persisted.status_code == 200, persisted.text
    assert persisted.json()["status"] == "cancelled"
    assert persisted.json()["result_message_id"] is None
    messages = await client.get(f"/api/v1/sessions/{session['id']}/messages")
    assert messages.status_code == 200, messages.text
    assert [message["role"] for message in messages.json()] == ["user"]


@pytest.mark.asyncio
async def test_cancel_commit_fences_result_before_gateway_cancels_task(
    async_turn_client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = async_turn_client
    session = await _open_ready_session(client, test_workspace / "async-cancel-db-fence")
    gateway = gateway_for_client(client)
    result_ready = asyncio.Event()
    release_result = asyncio.Event()
    cancel_committed = asyncio.Event()
    release_cancel_response = asyncio.Event()
    original_persist = ProjectTurnService.persist_terminal_result
    original_cancel = ProjectTurnService.cancel
    cancel_calls = 0

    async def pause_result(*args: Any, **kwargs: Any):
        result_ready.set()
        await release_result.wait()
        return await original_persist(*args, **kwargs)

    async def pause_after_cancel_commit(*args: Any, **kwargs: Any):
        nonlocal cancel_calls
        cancel_calls += 1
        result = await original_cancel(*args, **kwargs)
        if cancel_calls == 1:
            cancel_committed.set()
            await release_cancel_response.wait()
        return result

    class _ImmediateProvider:
        name = "cancel-db-fence"

        async def generate(self, context: Any) -> AgentProposalSchema:
            assert context.role == "planning"
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="must remain in memory only",
                orchestration_summary="must remain in memory only",
            )

    monkeypatch.setattr(
        ProjectTurnService,
        "persist_terminal_result",
        staticmethod(pause_result),
    )
    monkeypatch.setattr(
        ProjectTurnService,
        "cancel",
        staticmethod(pause_after_cancel_commit),
    )
    monkeypatch.setattr(
        gateway._provider_factory,
        "create",
        lambda *_args, **_kwargs: _ImmediateProvider(),
    )
    submitted = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "cancel at db fence", "idempotency_key": "cancel-db-fence"},
    )
    assert submitted.status_code == 202, submitted.text
    turn_id = submitted.json()["turn_id"]
    await asyncio.wait_for(result_ready.wait(), timeout=2)
    turn_task = gateway._turn_tasks[turn_id]

    cancel_task = asyncio.create_task(client.post(f"/api/v1/turns/{turn_id}/cancel"))
    await asyncio.wait_for(cancel_committed.wait(), timeout=2)
    release_result.set()
    await asyncio.wait_for(asyncio.shield(turn_task), timeout=2)
    release_cancel_response.set()
    cancelled = await asyncio.wait_for(cancel_task, timeout=2)

    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    persisted = await client.get(f"/api/v1/turns/{turn_id}")
    assert persisted.json()["status"] == "cancelled"
    assert persisted.json()["result_message_id"] is None
    messages = await client.get(f"/api/v1/sessions/{session['id']}/messages")
    assert [message["role"] for message in messages.json()] == ["user"]


class _SimulatedTurnCrash(BaseException):
    pass


@pytest.mark.asyncio
async def test_crash_before_atomic_result_commit_recovers_interrupted_without_result(
    async_turn_client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = async_turn_client
    session = await _open_ready_session(client, test_workspace / "async-crash-before-result")
    gateway = gateway_for_client(client)
    result_ready = asyncio.Event()
    release_crash = asyncio.Event()

    async def crash_before_commit(*_args: Any, **_kwargs: Any):
        result_ready.set()
        await release_crash.wait()
        raise _SimulatedTurnCrash("before_atomic_result_commit")

    class _ImmediateProvider:
        name = "crash-before-result"

        async def generate(self, context: Any) -> AgentProposalSchema:
            assert context.role == "planning"
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="must never persist",
                orchestration_summary="must never persist",
            )

    monkeypatch.setattr(
        ProjectTurnService,
        "persist_terminal_result",
        staticmethod(crash_before_commit),
    )
    monkeypatch.setattr(
        gateway._provider_factory,
        "create",
        lambda *_args, **_kwargs: _ImmediateProvider(),
    )
    submitted = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "crash before result", "idempotency_key": "crash-before"},
    )
    turn_id = submitted.json()["turn_id"]
    await asyncio.wait_for(result_ready.wait(), timeout=2)
    turn_task = gateway._turn_tasks[turn_id]
    release_crash.set()
    with pytest.raises(_SimulatedTurnCrash, match="before_atomic_result_commit"):
        await asyncio.wait_for(asyncio.shield(turn_task), timeout=2)

    await gateway.recover_turns(client._transport.app.state.session_factory)
    interrupted = await client.get(f"/api/v1/turns/{turn_id}")
    assert interrupted.json()["status"] == "interrupted"
    assert interrupted.json()["result_message_id"] is None
    messages = await client.get(f"/api/v1/sessions/{session['id']}/messages")
    assert [message["role"] for message in messages.json()] == ["user"]


@pytest.mark.asyncio
async def test_crash_after_atomic_result_commit_keeps_completed_result(
    async_turn_client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = async_turn_client
    session = await _open_ready_session(client, test_workspace / "async-crash-after-result")
    gateway = gateway_for_client(client)
    original_persist = ProjectTurnService.persist_terminal_result
    result_committed = asyncio.Event()
    release_crash = asyncio.Event()

    async def crash_after_commit(*args: Any, **kwargs: Any):
        await original_persist(*args, **kwargs)
        result_committed.set()
        await release_crash.wait()
        raise _SimulatedTurnCrash("after_atomic_result_commit")

    class _ImmediateProvider:
        name = "crash-after-result"

        async def generate(self, context: Any) -> AgentProposalSchema:
            assert context.role == "planning"
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="durable exactly once",
                orchestration_summary="durable exactly once",
            )

    monkeypatch.setattr(
        ProjectTurnService,
        "persist_terminal_result",
        staticmethod(crash_after_commit),
    )
    monkeypatch.setattr(
        gateway._provider_factory,
        "create",
        lambda *_args, **_kwargs: _ImmediateProvider(),
    )
    submitted = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "crash after result", "idempotency_key": "crash-after"},
    )
    turn_id = submitted.json()["turn_id"]
    await asyncio.wait_for(result_committed.wait(), timeout=2)
    turn_task = gateway._turn_tasks[turn_id]
    visible = await client.get(f"/api/v1/turns/{turn_id}")
    assert visible.json()["status"] == "completed"
    assert visible.json()["result_message_id"] is not None
    release_crash.set()
    with pytest.raises(_SimulatedTurnCrash, match="after_atomic_result_commit"):
        await asyncio.wait_for(asyncio.shield(turn_task), timeout=2)

    assert await gateway.recover_turns(client._transport.app.state.session_factory) == 0
    completed = await client.get(f"/api/v1/turns/{turn_id}")
    assert completed.json()["status"] == "completed"
    assert completed.json()["result_message_id"] == visible.json()["result_message_id"]
    messages = await client.get(f"/api/v1/sessions/{session['id']}/messages")
    assert [message["role"] for message in messages.json()] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_turn_context_excludes_messages_after_submission_boundary(
    async_turn_client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = async_turn_client
    session = await _open_ready_session(client, test_workspace / "async-boundary")
    gateway = gateway_for_client(client)
    execution_paused = asyncio.Event()
    resume_execution = asyncio.Event()
    captured_memory: list[list[dict[str, Any]]] = []
    original_execute = gateway._execute_persisted_turn

    async def delayed_execute(db: Any, delivery: Any, *, sequence_no: int):
        execution_paused.set()
        await resume_execution.wait()
        return await original_execute(db, delivery, sequence_no=sequence_no)

    class _CaptureProvider:
        name = "boundary-capture"

        async def generate(self, context: Any) -> AgentProposalSchema:
            captured_memory.append(context.short_term_memory)
            assert context.role == "planning"
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="bounded reply",
                orchestration_summary="bounded reply",
            )

    monkeypatch.setattr(gateway, "_execute_persisted_turn", delayed_execute)
    monkeypatch.setattr(
        gateway._provider_factory,
        "create",
        lambda *_args, **_kwargs: _CaptureProvider(),
    )
    submitted = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "bounded input", "idempotency_key": "boundary-key"},
    )
    assert submitted.status_code == 202, submitted.text
    turn = submitted.json()
    assert turn["context_version"] == 1
    assert turn["context_message_id"] == turn["user_message_id"]
    await asyncio.wait_for(execution_paused.wait(), timeout=2)

    boundary = datetime.fromisoformat(turn["context_created_at"])
    sessions = client._transport.app.state.session_factory
    async with sessions() as db:
        db.add(
            ProjectMessageRecord(
                session_id=session["id"],
                role="assistant",
                content="future message must stay outside context",
                created_at=boundary + timedelta(seconds=1),
            )
        )
        await db.commit()
    resume_execution.set()
    task = gateway._turn_tasks[turn["turn_id"]]
    await asyncio.wait_for(asyncio.shield(task), timeout=3)

    completed = await client.get(f"/api/v1/turns/{turn['turn_id']}")
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "completed"
    assert len(captured_memory) == 1
    rendered = str(captured_memory[0])
    assert "future message must stay outside context" not in rendered


@pytest.mark.asyncio
async def test_recovery_replays_only_turns_before_provider_start(
    async_turn_client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = async_turn_client
    first_session = await _open_ready_session(client, test_workspace / "turn-recovery")
    sessions = [first_session]
    for index in range(3):
        created = await client.post(
            "/api/v1/sessions",
            json={
                "project_id": first_session["project_id"],
                "title": f"Recovery {index}",
            },
        )
        assert created.status_code == 201, created.text
        sessions.append(created.json())

    session_factory = client._transport.app.state.session_factory
    turn_ids: list[str] = []
    async with session_factory() as db:
        for index, session in enumerate(sessions):
            content = f"recover-{index}"
            turn, created = await ProjectTurnService.create_or_get(
                db,
                session_id=session["id"],
                content=content,
                idempotency_key=f"recovery-{index}",
                execution_snapshot=ProjectTurnService.build_snapshot(
                    project_id=session["project_id"],
                    session_id=session["id"],
                    role="planning",
                    node_id=None,
                    candidate_id=None,
                    map_revision="0",
                    content=content,
                ),
                target_address=(
                    f"agent://{session['project_id']}/session-{session['id']}/1"
                ),
                target_agent_id=f"session-{session['id']}",
                target_generation=1,
            )
            assert created is True
            turn_ids.append(turn.turn_id)
        await ProjectTurnService.transition(db, turn_ids[1], "running")
        await ProjectTurnService.transition(db, turn_ids[2], "running")
        await ProjectTurnService.mark_provider_started(db, turn_ids[2])
        await ProjectTurnService.transition(db, turn_ids[3], "running")
        await ProjectTurnService.mark_provider_started(db, turn_ids[3])
        await ProjectTurnService.transition(db, turn_ids[3], "waiting_child")

    scheduled: list[str] = []
    gateway = gateway_for_client(client)
    monkeypatch.setattr(
        gateway,
        "_schedule_turn",
        lambda _sessions, turn_id: scheduled.append(turn_id),
    )

    recovered = await gateway.recover_turns(session_factory)

    assert recovered == 4
    assert scheduled == turn_ids[:2]
    statuses = []
    provider_states = []
    for turn_id in turn_ids:
        response = await client.get(f"/api/v1/turns/{turn_id}")
        assert response.status_code == 200, response.text
        statuses.append(response.json()["status"])
        provider_states.append(response.json()["provider_request_state"])
    assert statuses == ["queued", "retrying", "interrupted", "interrupted"]
    assert provider_states == [
        "not_started",
        "not_started",
        "interrupted",
        "interrupted",
    ]
