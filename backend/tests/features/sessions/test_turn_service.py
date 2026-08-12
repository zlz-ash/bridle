"""Persistent Turn service contracts."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bridle.api.errors import ConflictError
from bridle.database import configure_sqlite_engine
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
async def test_session_messages_preserve_agent_attempt_sequence_and_tool_payloads(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "agent-message-history")
    fixed_time = datetime(2030, 1, 1, 0, 0, 0)
    records = [
        ProjectMessageRecord(
            session_id=session.id,
            agent_id="main",
            agent_generation=1,
            role="user",
            content="request",
            created_at=fixed_time,
        ),
        ProjectMessageRecord(
            session_id=session.id,
            agent_id="executing-1",
            agent_generation=2,
            attempt_id="attempt-exec-2",
            role="assistant",
            content="",
            tool_calls=[{"id": "call-1", "name": "read_project_map"}],
            created_at=fixed_time,
        ),
        ProjectMessageRecord(
            session_id=session.id,
            agent_id="mapping-1",
            agent_generation=1,
            attempt_id="attempt-map-1",
            role="tool",
            content="",
            tool_result={"call_id": "call-1", "status": "completed"},
            created_at=fixed_time,
        ),
        ProjectMessageRecord(
            session_id=session.id,
            agent_id="sidecar-1",
            agent_generation=3,
            attempt_id="attempt-sidecar-3",
            role="assistant",
            content="reviewed",
            created_at=fixed_time,
        ),
    ]
    db.add_all(records)
    await db.commit()

    all_messages = await ProjectSessionService.list_messages(db, session.id)
    executing = await ProjectSessionService.list_messages(
        db,
        session.id,
        agent_id="executing-1",
    )
    mapping_attempt = await ProjectSessionService.list_messages(
        db,
        session.id,
        attempt_id="attempt-map-1",
    )

    assert [message.sequence_no for message in all_messages] == [1, 2, 3, 4]
    assert [message.agent_id for message in all_messages] == [
        "main",
        "executing-1",
        "mapping-1",
        "sidecar-1",
    ]
    assert executing[0].tool_calls == [
        {"id": "call-1", "name": "read_project_map"}
    ]
    assert mapping_attempt[0].tool_result == {
        "call_id": "call-1",
        "status": "completed",
    }


@pytest.mark.asyncio
async def test_legacy_message_migration_is_idempotent_and_index_backed(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "legacy-messages.db"
    with closing(sqlite3.connect(database_path)) as connection:
        connection.executescript(
            """
            CREATE TABLE project_messages (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                tool_calls JSON,
                tool_result JSON,
                created_at DATETIME NOT NULL
            );
            INSERT INTO project_messages(
                id, session_id, role, content, created_at
            ) VALUES
                ('message-b', 'session-legacy', 'assistant', 'b', '2030-01-01 00:00:00'),
                ('message-a', 'session-legacy', 'user', 'a', '2030-01-01 00:00:00');
            """
        )

    async def migrate_and_read() -> tuple[list[tuple], list[str]]:
        engine = configure_sqlite_engine(
            create_async_engine(f"sqlite+aiosqlite:///{database_path}")
        )
        try:
            async with engine.connect() as connection:
                rows = (
                    await connection.execute(
                        text(
                            "SELECT id, agent_id, agent_generation, attempt_id, "
                            "sequence_no FROM project_messages "
                            "ORDER BY sequence_no"
                        )
                    )
                ).all()
                plans = []
                for statement, parameters in (
                    (
                        "EXPLAIN QUERY PLAN SELECT id FROM project_messages "
                        "WHERE session_id=? ORDER BY sequence_no",
                        ("session-legacy",),
                    ),
                    (
                        "EXPLAIN QUERY PLAN SELECT id FROM project_messages "
                        "WHERE session_id=? AND agent_id=? ORDER BY sequence_no",
                        ("session-legacy", "main"),
                    ),
                    (
                        "EXPLAIN QUERY PLAN SELECT id FROM project_messages "
                        "WHERE attempt_id=? ORDER BY sequence_no",
                        ("attempt-none",),
                    ),
                ):
                    plan = await connection.exec_driver_sql(statement, parameters)
                    plans.extend(str(row[3]) for row in plan.fetchall())
                return [tuple(row) for row in rows], plans
        finally:
            await engine.dispose()

    first_rows, plans = await migrate_and_read()
    second_rows, _second_plans = await migrate_and_read()

    assert first_rows == second_rows == [
        ("message-a", "main", None, None, 1),
        ("message-b", "main", None, None, 2),
    ]
    assert any("uq_project_messages_session_sequence" in plan for plan in plans)
    assert any("ix_project_messages_session_agent_sequence" in plan for plan in plans)
    assert any("ix_project_messages_attempt_sequence" in plan for plan in plans)
    assert all("SCAN project_messages" not in plan for plan in plans)
    assert all("USE TEMP B-TREE" not in plan for plan in plans)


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


@pytest.mark.asyncio
async def test_terminal_result_persists_tool_events_atomically_and_idempotently(
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    tool_result = {
        "status": "completed",
        "success": True,
        "path": "src/a.py",
        "content": "x = 1",
    }
    events = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call-1",
                "type": "function",
                "function": {
                    "name": "read_file",
                    "arguments": json.dumps({"path": "src/a.py"}),
                },
            }],
        },
        {
            "role": "tool",
            "content": json.dumps(tool_result),
            "tool_result": {
                "tool_call_id": "call-1",
                "tool_name": "read_file",
                "result": tool_result,
            },
        },
    ]

    async def prepare_turn(root: Path) -> tuple[str, str]:
        async with sessions() as setup_db:
            session = await _create_session(setup_db, root)
            turn, _ = await _create_turn(setup_db, session)
            await ProjectTurnService.transition(setup_db, turn.turn_id, "running")
            await ProjectTurnService.mark_provider_started(
                setup_db,
                turn.turn_id,
                provider_request_id=f"provider-{turn.turn_id}",
            )
            return session.id, turn.turn_id

    completed_session_id, completed_turn_id = await prepare_turn(
        test_workspace / "completed-tool-events-project"
    )
    async with sessions() as failing_db:
        original_flush = failing_db.flush

        async def fail_commit() -> None:
            await original_flush()
            staged_count = await failing_db.scalar(
                select(func.count())
                .select_from(ProjectMessageRecord)
                .where(ProjectMessageRecord.session_id == completed_session_id)
            )
            assert staged_count == 4
            raise RuntimeError("injected commit failure")

        monkeypatch.setattr(failing_db, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="injected commit failure"):
            await ProjectTurnService.persist_terminal_result(
                failing_db,
                completed_turn_id,
                content="completed after tools",
                target_status="completed",
                conversation_events=events,
            )

    async with sessions() as verify_rollback_db:
        rolled_back_messages = list((await verify_rollback_db.scalars(
            select(ProjectMessageRecord)
            .where(ProjectMessageRecord.session_id == completed_session_id)
            .order_by(ProjectMessageRecord.created_at)
        )).all())
        rolled_back_turn = await ProjectTurnService.get_record(
            verify_rollback_db,
            completed_turn_id,
        )
        assert [message.role for message in rolled_back_messages] == ["user"]
        assert rolled_back_turn.turn_status == "running"
        assert rolled_back_turn.provider_request_state == "started"

    async with sessions() as completed_db:
        await ProjectTurnService.persist_terminal_result(
            completed_db,
            completed_turn_id,
            content="completed after tools",
            target_status="completed",
            conversation_events=events,
        )
        await ProjectTurnService.persist_terminal_result(
            completed_db,
            completed_turn_id,
            content="completed after tools",
            target_status="completed",
            conversation_events=events,
        )

    blocked_session_id, blocked_turn_id = await prepare_turn(
        test_workspace / "blocked-tool-events-project"
    )
    async with sessions() as blocked_db:
        await ProjectTurnService.persist_terminal_result(
            blocked_db,
            blocked_turn_id,
            content="blocked after tools",
            target_status="blocked",
            conversation_events=events,
        )

    async with sessions() as verify_db:
        for session_id, final_content in (
            (completed_session_id, "completed after tools"),
            (blocked_session_id, "blocked after tools"),
        ):
            messages = list((await verify_db.scalars(
                select(ProjectMessageRecord)
                .where(ProjectMessageRecord.session_id == session_id)
                .order_by(ProjectMessageRecord.created_at)
            )).all())
            assert [message.role for message in messages] == [
                "user", "assistant", "tool", "assistant",
            ]
            assert messages[1].tool_calls == events[0]["tool_calls"]
            assert messages[2].tool_result == events[1]["tool_result"]
            assert messages[2].content == events[1]["content"]
            assert messages[3].content == final_content


@pytest.mark.asyncio
async def test_child_conversation_concurrent_replay_is_exactly_once_and_conflict_detected(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "concurrent-child-transcript")
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    events = [
        {
            "role": "tool",
            "content": "tool-result",
            "tool_result": {"tool_call_id": "call-1", "result": {"status": "ok"}},
        }
    ]

    async def persist(database) -> int:
        return await ProjectTurnService.persist_agent_conversation_events(
            database,
            session_id=session.id,
            agent_id="child-attempt-1",
            agent_generation=1,
            attempt_id="attempt-1",
            final_content="done",
            conversation_events=events,
        )

    async with sessions() as first_db, sessions() as second_db:
        first, second = await asyncio.gather(
            persist(first_db),
            persist(second_db),
        )

    assert (first, second) == (2, 2)
    async with sessions() as verify_db:
        rows = list((await verify_db.scalars(
            select(ProjectMessageRecord)
            .where(ProjectMessageRecord.attempt_id == "attempt-1")
            .order_by(ProjectMessageRecord.sequence_no)
        )).all())
        assert [row.role for row in rows] == ["tool", "assistant"]
        with pytest.raises(ConflictError) as exc_info:
            await ProjectTurnService.persist_agent_conversation_events(
                verify_db,
                session_id=session.id,
                agent_id="child-attempt-1",
                agent_generation=1,
                attempt_id="attempt-1",
                final_content="changed",
                conversation_events=events,
            )
    assert exc_info.value.api_error.code == "agent_conversation_identity_conflict"


@pytest.mark.asyncio
async def test_child_conversation_replay_and_conflict_emit_complete_redacted_logs(
    db,
    test_workspace: Path,
) -> None:
    session = await _create_session(db, test_workspace / "child-transcript-logs")
    captured = CapturingSink()
    facade = LoggingFacade(sinks=[captured])
    secret = "SECRET_TOOL_BODY"
    events = [{
        "role": "tool",
        "content": secret,
        "tool_result": {"tool_call_id": "call-1", "result": {"content": secret}},
    }]
    common = {
        "session_id": session.id,
        "agent_id": "child-attempt-log",
        "agent_generation": 2,
        "attempt_id": "attempt-log",
        "conversation_events": events,
        "trace_id": "trace-log",
        "message_id": "message-log",
        "facade": facade,
    }

    await ProjectTurnService.persist_agent_conversation_events(
        db, final_content="done", **common
    )
    await ProjectTurnService.persist_agent_conversation_events(
        db, final_content="done", **common
    )
    with pytest.raises(ConflictError) as exc_info:
        await ProjectTurnService.persist_agent_conversation_events(
            db, final_content="changed", **common
        )

    assert exc_info.value.api_error.code == "agent_conversation_identity_conflict"
    terminal = [
        event for event in captured.events
        if event.action == "agent_conversation.commit" and event.status != "started"
    ]
    assert [(event.status, event.error_code) for event in terminal] == [
        ("completed", None),
        ("completed", None),
        ("failed", "agent_conversation_identity_conflict"),
    ]
    assert terminal[1].detail["idempotent_replay"] is True
    assert all(event.duration_ms is not None for event in terminal)
    serialized = json.dumps(
        [event.to_dict() for event in captured.events],
        ensure_ascii=False,
    )
    assert secret not in serialized
    assert "changed" not in serialized
