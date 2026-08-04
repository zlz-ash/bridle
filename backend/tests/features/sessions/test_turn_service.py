"""Persistent Turn service contracts."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bridle.api.errors import ConflictError
from bridle.features.sessions.service import ProjectSessionService
from bridle.features.sessions.turn_service import ProjectTurnService
from bridle.logging.facade import LoggingFacade
from bridle.models.agent_runtime import RuntimeInputDeliveryRecord
from bridle.models.base import Base
from bridle.models.project import ProjectRecord
from bridle.models.project_message import ProjectMessageRecord
from bridle.models.project_session import ProjectSessionRecord
from bridle.utils.datetime_util import utc_now_naive


class CapturingSink:
    def __init__(self) -> None:
        self.events = []

    def emit(self, event) -> None:
        self.events.append(event)


async def _create_session(db, root: Path) -> ProjectSessionRecord:
    root.mkdir()
    project = ProjectRecord(
        path=str(root),
        name=root.name,
        last_opened_at=utc_now_naive(),
    )
    session = ProjectSessionRecord(
        project=project,
        project_path_snapshot=str(root),
        title="turns",
        role="planning",
        status="active",
    )
    db.add_all([project, session])
    await db.commit()
    await db.refresh(session)
    return session


def _snapshot(session: ProjectSessionRecord, content: str) -> dict:
    return ProjectTurnService.build_snapshot(
        project_id=session.project_id,
        session_id=session.id,
        role=session.role,
        node_id="node-1",
        candidate_id="candidate-1",
        map_revision="map-7",
        content=content,
    )


async def _create_turn(db, session: ProjectSessionRecord, *, facade=None):
    content = "private user content"
    return await ProjectTurnService.create_or_get(
        db,
        session_id=session.id,
        content=content,
        idempotency_key="private-idempotency-key",
        execution_snapshot=_snapshot(session, content),
        target_address=f"agent://{session.project_id}/session-{session.id}/1",
        target_agent_id=f"session-{session.id}",
        target_generation=1,
        trace_id="trace-turn-1",
        facade=facade,
    )


@pytest.mark.asyncio
async def test_create_or_get_is_atomic_and_rejects_a_second_active_key(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "turn-service-project")

    first, created = await _create_turn(db, session)
    repeated, repeated_created = await _create_turn(db, session)

    assert created is True
    assert repeated_created is False
    assert repeated.turn_id == first.turn_id
    assert first.status == "queued"
    assert first.version == 1
    assert first.attempt == 0
    record = await ProjectTurnService.get_record(db, first.turn_id)
    assert first.snapshot_hash == ProjectTurnService.snapshot_hash(record.execution_snapshot_json)
    assert await db.scalar(select(func.count()).select_from(ProjectMessageRecord)) == 1
    assert await db.scalar(select(func.count()).select_from(RuntimeInputDeliveryRecord)) == 1

    other_content = "second request"
    with pytest.raises(ConflictError) as exc_info:
        await ProjectTurnService.create_or_get(
            db,
            session_id=session.id,
            content=other_content,
            idempotency_key="different-key",
            execution_snapshot=_snapshot(session, other_content),
            target_address=f"agent://{session.project_id}/session-{session.id}/1",
            target_agent_id=f"session-{session.id}",
            target_generation=1,
        )

    assert exc_info.value.api_error.code == "session_turn_in_progress"
    assert await db.scalar(select(func.count()).select_from(ProjectMessageRecord)) == 1


@pytest.mark.asyncio
async def test_snapshot_freezes_context_boundary_and_excludes_later_messages(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "turn-context-boundary-project")
    prior = ProjectMessageRecord(session_id=session.id, role="user", content="prior")
    db.add(prior)
    await db.commit()
    turn, _ = await _create_turn(db, session)
    record = await ProjectTurnService.get_record(db, turn.turn_id)

    assert record.context_version == 2
    assert record.context_message_id == turn.user_message_id
    assert record.context_created_at is not None
    assert record.execution_snapshot_json["context_version"] == 2
    assert record.execution_snapshot_json["context_message_id"] == turn.user_message_id
    assert record.execution_snapshot_json["context_created_at"] == (
        record.context_created_at.isoformat()
    )
    assert record.execution_snapshot_json["context_message_ids"] == [
        prior.id,
        turn.user_message_id,
    ]
    assert turn.context_version == 2
    assert turn.context_message_id == turn.user_message_id
    assert turn.context_created_at == record.context_created_at
    ProjectTurnService.verify_snapshot(record)

    later = ProjectMessageRecord(session_id=session.id, role="user", content="later")
    db.add(later)
    await db.commit()
    bounded = await ProjectTurnService.list_context_messages(db, turn.turn_id)

    assert [message.id for message in bounded] == [prior.id, turn.user_message_id]
    assert later.id not in {message.id for message in bounded}

    record.execution_snapshot_json = {
        **record.execution_snapshot_json,
        "context_message_ids": [
            *record.execution_snapshot_json["context_message_ids"],
            "fabricated-message",
        ],
    }
    await db.commit()
    with pytest.raises(ConflictError) as exc_info:
        ProjectTurnService.verify_snapshot(record)
    assert exc_info.value.api_error.code == "turn_snapshot_mismatch"


@pytest.mark.asyncio
async def test_context_uses_frozen_ids_not_timestamp_or_uuid_comparison(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "turn-exact-context-project")
    prior = ProjectMessageRecord(
        id="zzzz-prior-message",
        session_id=session.id,
        role="user",
        content="prior with larger id",
    )
    db.add(prior)
    await db.commit()
    turn, _ = await _create_turn(db, session)
    record = await ProjectTurnService.get_record(db, turn.turn_id)
    input_message = await db.get(ProjectMessageRecord, turn.user_message_id)
    assert input_message is not None

    fixed_time = datetime(2030, 1, 1, 0, 0, 0)
    prior.created_at = fixed_time
    input_message.created_at = fixed_time
    record.context_created_at = fixed_time
    record.execution_snapshot_json = {
        **record.execution_snapshot_json,
        "context_created_at": fixed_time.isoformat(),
    }
    record.execution_snapshot_hash = ProjectTurnService.snapshot_hash(
        record.execution_snapshot_json
    )
    later = ProjectMessageRecord(
        id="0000-later-message",
        session_id=session.id,
        role="user",
        content="later with smaller id",
        created_at=fixed_time,
    )
    db.add(later)
    await db.commit()

    bounded = await ProjectTurnService.list_context_messages(db, turn.turn_id)

    assert [message.id for message in bounded] == [prior.id, turn.user_message_id]
    assert later.id not in {message.id for message in bounded}


@pytest.mark.asyncio
async def test_idempotent_replay_keeps_the_first_frozen_context_ids(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "turn-replay-context-project")
    first, _ = await _create_turn(db, session)
    first_record = await ProjectTurnService.get_record(db, first.turn_id)
    frozen_ids = list(first_record.execution_snapshot_json["context_message_ids"])
    later = ProjectMessageRecord(session_id=session.id, role="user", content="later")
    db.add(later)
    await db.commit()

    replay, created = await _create_turn(db, session)
    replay_record = await ProjectTurnService.get_record(db, replay.turn_id)

    assert created is False
    assert replay.turn_id == first.turn_id
    assert replay_record.execution_snapshot_json["context_message_ids"] == frozen_ids
    assert later.id not in frozen_ids


@pytest.mark.asyncio
async def test_idempotency_key_is_bound_to_client_request_fingerprint(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "turn-fingerprint-project")
    first, _ = await _create_turn(db, session)
    record = await ProjectTurnService.get_record(db, first.turn_id)
    assert len(record.client_request_fingerprint) == 64

    changed_content = "different content"
    with pytest.raises(ConflictError) as content_error:
        await ProjectTurnService.create_or_get(
            db,
            session_id=session.id,
            content=changed_content,
            idempotency_key="private-idempotency-key",
            execution_snapshot=_snapshot(session, changed_content),
            target_address=f"agent://{session.project_id}/session-{session.id}/1",
            target_agent_id=f"session-{session.id}",
            target_generation=1,
        )
    assert content_error.value.api_error.code == "turn_idempotency_conflict"

    changed_node_snapshot = ProjectTurnService.build_snapshot(
        project_id=session.project_id,
        session_id=session.id,
        role=session.role,
        node_id="node-2",
        candidate_id="candidate-1",
        map_revision="map-7",
        content="private user content",
    )
    with pytest.raises(ConflictError) as node_error:
        await ProjectTurnService.create_or_get(
            db,
            session_id=session.id,
            content="private user content",
            idempotency_key="private-idempotency-key",
            execution_snapshot=changed_node_snapshot,
            target_address=f"agent://{session.project_id}/session-{session.id}/1",
            target_agent_id=f"session-{session.id}",
            target_generation=1,
        )
    assert node_error.value.api_error.code == "turn_idempotency_conflict"
    assert await db.scalar(select(func.count()).select_from(ProjectMessageRecord)) == 1

    session.role = "executing"
    await db.commit()
    replay_snapshot = ProjectTurnService.build_snapshot(
        project_id=session.project_id,
        session_id=session.id,
        role="executing",
        node_id=" node-1 ",
        candidate_id="new-candidate",
        map_revision="map-8",
        content="private user content",
    )
    replay, created = await ProjectTurnService.create_or_get(
        db,
        session_id=session.id,
        content="private user content",
        idempotency_key="private-idempotency-key",
        execution_snapshot=replay_snapshot,
        target_address=f"agent://{session.project_id}/session-{session.id}/1",
        target_agent_id=f"session-{session.id}",
        target_generation=1,
    )

    assert created is False
    assert replay.turn_id == first.turn_id
    assert replay.role == "planning"
    assert await db.scalar(select(func.count()).select_from(ProjectMessageRecord)) == 1


@pytest.mark.asyncio
async def test_transition_increments_version_and_terminal_turn_cannot_regress(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "turn-transition-project")
    turn, _ = await _create_turn(db, session)

    running = await ProjectTurnService.transition(db, turn.turn_id, "running")
    waiting = await ProjectTurnService.transition(db, turn.turn_id, "waiting_child")
    resumed = await ProjectTurnService.transition(db, turn.turn_id, "running")
    completed = await ProjectTurnService.transition(db, turn.turn_id, "completed")

    assert [running.version, waiting.version, resumed.version, completed.version] == [2, 3, 4, 5]
    assert completed.finished_at is not None
    with pytest.raises(ConflictError) as exc_info:
        await ProjectTurnService.transition(db, turn.turn_id, "running")
    assert exc_info.value.api_error.code == "turn_invalid_transition"


@pytest.mark.asyncio
async def test_snapshot_tampering_fails_before_a_state_change(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "turn-snapshot-project")
    turn, _ = await _create_turn(db, session)
    record = await ProjectTurnService.get_record(db, turn.turn_id)
    record.execution_snapshot_json = {**record.execution_snapshot_json, "role": "executing"}
    await db.commit()

    with pytest.raises(ConflictError) as exc_info:
        await ProjectTurnService.transition(db, turn.turn_id, "running")

    assert exc_info.value.api_error.code == "turn_snapshot_mismatch"
    with pytest.raises(ConflictError) as read_error:
        await ProjectTurnService.get(db, turn.turn_id)
    assert read_error.value.api_error.code == "turn_snapshot_mismatch"
    persisted = await db.scalar(
        select(RuntimeInputDeliveryRecord).where(
            RuntimeInputDeliveryRecord.message_id == turn.turn_id
        )
    )
    assert persisted is not None
    assert persisted.turn_status == "queued"
    assert persisted.version == 1


@pytest.mark.asyncio
async def test_transition_commit_failure_logs_failure_without_persisting_success(
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await _create_session(db, test_workspace / "turn-transition-failure-project")
    captured = CapturingSink()
    facade = LoggingFacade(sinks=[captured])
    turn, _ = await _create_turn(db, session, facade=facade)
    original_commit = db.commit

    async def fail_commit() -> None:
        raise RuntimeError("transition storage failure")

    monkeypatch.setattr(db, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="transition storage failure"):
        await ProjectTurnService.transition(db, turn.turn_id, "running", facade=facade)
    monkeypatch.setattr(db, "commit", original_commit)

    persisted = await ProjectTurnService.get(db, turn.turn_id)
    lifecycle = [event for event in captured.events if event.action == "turn.lifecycle"]
    assert persisted.status == "queued"
    assert persisted.version == 1
    assert [(event.status, event.error_code) for event in lifecycle] == [
        ("failed", "RuntimeError")
    ]


@pytest.mark.asyncio
async def test_submission_failure_rolls_back_message_turn_and_success_log(
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await _create_session(db, test_workspace / "turn-rollback-project")
    captured = CapturingSink()
    facade = LoggingFacade(sinks=[captured])

    async def fail_commit() -> None:
        raise RuntimeError("database secret must not escape")

    monkeypatch.setattr(db, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="database secret"):
        await _create_turn(db, session, facade=facade)

    assert await db.scalar(select(func.count()).select_from(ProjectMessageRecord)) == 0
    assert await db.scalar(select(func.count()).select_from(RuntimeInputDeliveryRecord)) == 0
    assert not any(event.action == "turn.submitted" for event in captured.events)


@pytest.mark.asyncio
async def test_submission_cancellation_rolls_back_message_turn_and_success_log(
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await _create_session(db, test_workspace / "turn-cancelled-commit-project")
    captured = CapturingSink()
    facade = LoggingFacade(sinks=[captured])

    async def cancel_commit() -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(db, "commit", cancel_commit)
    with pytest.raises(asyncio.CancelledError):
        await _create_turn(db, session, facade=facade)

    assert await db.scalar(select(func.count()).select_from(ProjectMessageRecord)) == 0
    assert await db.scalar(select(func.count()).select_from(RuntimeInputDeliveryRecord)) == 0
    assert not any(event.action == "turn.submitted" for event in captured.events)


@pytest.mark.asyncio
async def test_lifecycle_logs_are_correlated_and_do_not_contain_input_or_key(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "turn-log-project")
    captured = CapturingSink()
    facade = LoggingFacade(sinks=[captured])
    turn, _ = await _create_turn(db, session, facade=facade)
    await ProjectTurnService.transition(db, turn.turn_id, "running", facade=facade)
    await ProjectTurnService.mark_provider_started(
        db,
        turn.turn_id,
        provider_request_id="provider-safe-id",
        facade=facade,
    )
    cancelled = await ProjectTurnService.cancel(db, turn.turn_id, facade=facade)

    assert cancelled.status == "cancelled"
    actions = [event.action for event in captured.events]
    assert actions == [
        "turn.submitted",
        "turn.lifecycle",
        "turn.provider_started",
        "turn.lifecycle",
        "turn.cancelled",
    ]
    payload = json.dumps([event.to_dict() for event in captured.events], ensure_ascii=False)
    assert "private user content" not in payload
    assert "private-idempotency-key" not in payload
    for event in captured.events:
        assert event.message_id == turn.turn_id
        assert event.session_id == session.id
        assert event.project_id == session.project_id
        assert event.trace_id == "trace-turn-1"


@pytest.mark.asyncio
async def test_list_is_newest_first_and_cancel_is_idempotent(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "turn-list-project")
    first, _ = await _create_turn(db, session)
    cancelled = await ProjectTurnService.cancel(db, first.turn_id)
    repeated = await ProjectTurnService.cancel(db, first.turn_id)
    assert repeated.turn_id == cancelled.turn_id
    assert repeated.version == cancelled.version

    content = "next turn"
    second, _ = await ProjectTurnService.create_or_get(
        db,
        session_id=session.id,
        content=content,
        idempotency_key="next-key",
        execution_snapshot=_snapshot(session, content),
        target_address=f"agent://{session.project_id}/session-{session.id}/1",
        target_agent_id=f"session-{session.id}",
        target_generation=1,
    )
    turns = await ProjectTurnService.list(db, session_id=session.id)

    assert [item.turn_id for item in turns] == [second.turn_id, first.turn_id]
    assert [item.status for item in await ProjectTurnService.list_nonterminal(db)] == ["queued"]


@pytest.mark.asyncio
async def test_request_cancel_is_idempotent_and_preserves_active_slot_until_finalized(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "turn-cancel-request-project")
    turn, _ = await _create_turn(db, session)

    requested = await ProjectTurnService.request_cancel(db, turn.turn_id)
    repeated = await ProjectTurnService.request_cancel(db, turn.turn_id)
    pending = await ProjectTurnService.get_record(db, turn.turn_id)

    assert requested.status == "queued"
    assert requested.version == 2
    assert requested.cancel_requested_at is not None
    assert repeated.version == requested.version
    assert pending.active_session_id == session.id
    assert pending.finished_at is None
    assert pending.provider_request_state == "not_started"

    cancelled = await ProjectTurnService.cancel(db, turn.turn_id)
    assert cancelled.status == "cancelled"
    assert cancelled.version == 3
    assert cancelled.finished_at is not None
    assert cancelled.provider_request_state == "cancelled"


@pytest.mark.asyncio
async def test_concurrent_same_key_converges_to_one_message_and_turn(
    test_workspace: Path,
) -> None:
    database_path = test_workspace / "turn-concurrency.sqlite3"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    project_root = test_workspace / "turn-concurrency-project"
    async with sessions() as setup_db:
        session = await _create_session(setup_db, project_root)
        session_id = session.id
        project_id = session.project_id

    async def submit():
        async with sessions() as turn_db:
            content = "one concurrent request"
            return await ProjectTurnService.create_or_get(
                turn_db,
                session_id=session_id,
                content=content,
                idempotency_key="shared-concurrent-key",
                execution_snapshot=ProjectTurnService.build_snapshot(
                    project_id=project_id,
                    session_id=session_id,
                    role="planning",
                    node_id=None,
                    candidate_id=None,
                    map_revision=None,
                    content=content,
                ),
                target_address=f"agent://{project_id}/session-{session_id}/1",
                target_agent_id=f"session-{session_id}",
                target_generation=1,
            )

    first, second = await asyncio.gather(submit(), submit())
    async with sessions() as verify_db:
        message_count = await verify_db.scalar(select(func.count()).select_from(ProjectMessageRecord))
        turn_count = await verify_db.scalar(
            select(func.count()).select_from(RuntimeInputDeliveryRecord)
        )
    await engine.dispose()

    assert first[0].turn_id == second[0].turn_id
    assert sorted([first[1], second[1]]) == [False, True]
    assert message_count == 1
    assert turn_count == 1


@pytest.mark.asyncio
async def test_database_cas_serializes_cancel_against_running(
    test_workspace: Path,
) -> None:
    database_path = test_workspace / "turn-cas-running.sqlite3"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as setup_db:
        session = await _create_session(setup_db, test_workspace / "turn-cas-running-project")
        first, _ = await _create_turn(setup_db, session)

    async with sessions() as running_db, sessions() as cancel_db:
        await ProjectTurnService.get_record(running_db, first.turn_id)
        await ProjectTurnService.get_record(cancel_db, first.turn_id)
        running_result, cancel_result = await asyncio.gather(
            ProjectTurnService.transition(running_db, first.turn_id, "running"),
            ProjectTurnService.cancel(cancel_db, first.turn_id),
            return_exceptions=True,
        )
    async with sessions() as verify_db:
        first_final = await ProjectTurnService.get_record(verify_db, first.turn_id)
    await engine.dispose()

    assert first_final.turn_status == "cancelled"
    assert first_final.active_session_id is None
    assert first_final.finished_at is not None
    assert first_final.provider_request_state == "cancelled"
    assert all(
        not isinstance(result, Exception) or isinstance(result, ConflictError)
        for result in (running_result, cancel_result)
    )
    if not isinstance(running_result, Exception) and not isinstance(cancel_result, Exception):
        assert first_final.version == 3


@pytest.mark.asyncio
async def test_database_cas_serializes_cancel_against_completed(
    test_workspace: Path,
) -> None:
    database_path = test_workspace / "turn-cas-completed.sqlite3"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path.as_posix()}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as setup_db:
        session = await _create_session(setup_db, test_workspace / "turn-cas-completed-project")
        current = await ProjectSessionService.get(setup_db, session.id)
        content = "completion race"
        second, _ = await ProjectTurnService.create_or_get(
            setup_db,
            session_id=session.id,
            content=content,
            idempotency_key="completion-race",
            execution_snapshot=ProjectTurnService.build_snapshot(
                project_id=current.project_id,
                session_id=current.id,
                role=current.role,
                node_id=None,
                candidate_id=None,
                map_revision=None,
                content=content,
            ),
            target_address=f"agent://{current.project_id}/session-{current.id}/1",
            target_agent_id=f"session-{current.id}",
            target_generation=1,
        )
        await ProjectTurnService.transition(setup_db, second.turn_id, "running")

    async with sessions() as complete_db, sessions() as second_cancel_db:
        await ProjectTurnService.get_record(complete_db, second.turn_id)
        await ProjectTurnService.get_record(second_cancel_db, second.turn_id)
        completed_result, cancelled_result = await asyncio.gather(
            ProjectTurnService.transition(complete_db, second.turn_id, "completed"),
            ProjectTurnService.cancel(second_cancel_db, second.turn_id),
            return_exceptions=True,
        )
    async with sessions() as verify_db:
        second_final = await ProjectTurnService.get_record(verify_db, second.turn_id)
    await engine.dispose()

    assert second_final.turn_status in {"completed", "cancelled"}
    assert second_final.active_session_id is None
    assert second_final.finished_at is not None
    assert second_final.provider_request_state in {"finished", "cancelled"}
    successful_statuses = {
        result.status
        for result in (completed_result, cancelled_result)
        if not isinstance(result, Exception)
    }
    assert len(successful_statuses) == 1
