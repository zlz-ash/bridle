from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bridle.agent.runtime.mailbox import AgentAddress
from bridle.agent.runtime.parent_child_runtime import ParentChildRuntimeCoordinator
from bridle.agent.runtime.persistent_mailbox import PersistentMailbox
from bridle.api.errors import ConflictError
from bridle.database import configure_sqlite_engine


class ReceiptCommitFailingSession(AsyncSession):
    fail_next_receipt_commit = False

    async def commit(self) -> None:
        from bridle.models.agent_runtime import RuntimeChildAttemptReceiptRecord

        if type(self).fail_next_receipt_commit and any(
            isinstance(record, RuntimeChildAttemptReceiptRecord) for record in self.new
        ):
            type(self).fail_next_receipt_commit = False
            raise RuntimeError("receipt_commit_failed")
        await super().commit()


async def _database(
    root: Path,
    *,
    session_class: type[AsyncSession] = AsyncSession,
) -> tuple[Any, async_sessionmaker[AsyncSession]]:
    import bridle.models  # noqa: F401
    from bridle.models.base import Base

    engine = configure_sqlite_engine(
        create_async_engine(f"sqlite+aiosqlite:///{(root / 'application.db').as_posix()}")
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, class_=session_class, expire_on_commit=False)
    return engine, sessions


async def _receipt_count(
    sessions: async_sessionmaker[AsyncSession],
    attempt_id: str,
) -> int:
    from bridle.models.agent_runtime import RuntimeChildAttemptReceiptRecord

    async with sessions() as session:
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(RuntimeChildAttemptReceiptRecord)
                    .where(RuntimeChildAttemptReceiptRecord.attempt_id == attempt_id)
                )
            ).scalar_one()
        )


def _mail_status(mailbox: PersistentMailbox, result_message_id: str) -> str | None:
    with closing(sqlite3.connect(mailbox.database_path)) as connection:
        row = connection.execute(
            "SELECT status FROM mail_messages WHERE message_id=?",
            (result_message_id,),
        ).fetchone()
    return None if row is None else str(row[0])


@asynccontextmanager
async def _runtime_environment(
    root: Path,
    *,
    session_class: type[AsyncSession] = AsyncSession,
):
    engine, sessions = await _database(root, session_class=session_class)
    target = AgentAddress("project-1", "parent", 1)
    mailbox = PersistentMailbox(
        root / "mail.db",
        project_id="project-1",
        consumer_id="child-result",
        default_target=target,
    )
    try:
        yield sessions, target, mailbox
    finally:
        await mailbox.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_application_schema_replaces_legacy_receipt_with_attempt_receipt(
    tmp_path: Path,
) -> None:
    from bridle.models.agent_runtime import RuntimeChildAttemptReceiptRecord
    from bridle.models.schema import ensure_application_schema

    engine = configure_sqlite_engine(
        create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'schema.db').as_posix()}")
    )
    async with engine.begin() as connection:
        await connection.exec_driver_sql(
            "CREATE TABLE runtime_child_result_receipts (message_id TEXT UNIQUE)"
        )

    await ensure_application_schema(engine)

    async with engine.connect() as connection:
        names = set(
            await connection.run_sync(
                lambda sync_connection: __import__("sqlalchemy").inspect(
                    sync_connection
                ).get_table_names()
            )
        )
    assert "runtime_child_result_receipts" not in names
    assert "runtime_child_attempt_receipts" in names

    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    now = datetime.now(UTC).replace(tzinfo=None)
    async with sessions() as session:
        session.add_all(
            [
                RuntimeChildAttemptReceiptRecord(
                    attempt_id="attempt-1",
                    result_message_id="shared-result-message",
                    project_id="project-1",
                    agent_id="child",
                    generation=1,
                    finalized_at=now,
                ),
                RuntimeChildAttemptReceiptRecord(
                    attempt_id="attempt-2",
                    result_message_id="shared-result-message",
                    project_id="project-1",
                    agent_id="child",
                    generation=2,
                    finalized_at=now,
                ),
            ]
        )
        await session.commit()
        session.add(
            RuntimeChildAttemptReceiptRecord(
                attempt_id="attempt-1",
                result_message_id="different-result-message",
                project_id="project-1",
                agent_id="child",
                generation=3,
                finalized_at=now,
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()
    await engine.dispose()


@pytest.mark.asyncio
async def test_attempt_delivery_orders_ack_apply_destroy_receipt_and_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _runtime_environment(tmp_path) as (sessions, target, mailbox):
        source = AgentAddress("project-1", "child", 3)
        facade = MagicMock()
        coordinator = ParentChildRuntimeCoordinator(
            sessions,
            mailbox_for_project=lambda _project_id: mailbox,
            facade=facade,
        )
        events: list[str] = []
        original_ack = mailbox.ack

        def apply_result(attempt_id: str, payload: dict) -> None:
            assert attempt_id == "attempt-1"
            assert payload == {"status": "completed"}
            events.append("apply")

        def ack(*args: Any, **kwargs: Any):
            events.append("ack")
            return original_ack(*args, **kwargs)

        async def destroy() -> None:
            events.append("destroy")
            assert await _receipt_count(sessions, "attempt-1") == 0

        monkeypatch.setattr(mailbox, "ack", ack)
        assert await coordinator.deliver_child_result(
            attempt_id="attempt-1",
            result_message_id="result-message-1",
            source=source,
            target=target,
            payload={"status": "completed"},
            apply_result=apply_result,
            destroy=destroy,
        )
        assert events == ["ack", "apply", "destroy"]
        assert _mail_status(mailbox, "result-message-1") == "delivered"
        assert await _receipt_count(sessions, "attempt-1") == 1

        assert await coordinator.deliver_child_result(
            attempt_id="attempt-1",
            result_message_id="result-message-1",
            source=source,
            target=target,
            payload={"status": "completed"},
            apply_result=apply_result,
            destroy=destroy,
        )
        assert events == ["ack", "apply", "destroy"]
        logged = [call.args[:2] for call in facade.info_event.call_args_list]
        assert logged[:5] == [
            ("runtime_child.result_delivery", "started"),
            ("runtime_child.result_acked", "completed"),
            ("runtime_child.result_applied", "completed"),
            ("runtime_child.destroyed", "completed"),
            ("runtime_child.result_delivered", "completed"),
        ]


@pytest.mark.asyncio
async def test_ack_failure_does_not_apply_destroy_or_record_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _runtime_environment(tmp_path) as (sessions, target, mailbox):
        source = AgentAddress("project-1", "child", 3)
        coordinator = ParentChildRuntimeCoordinator(
            sessions,
            mailbox_for_project=lambda _project_id: mailbox,
        )
        events: list[str] = []

        def rejected_ack(*_args: Any, **_kwargs: Any) -> MagicMock:
            events.append("ack")
            return MagicMock(status="lost_lease")

        def apply_result(_attempt_id: str, _payload: dict) -> None:
            events.append("apply")

        async def destroy() -> None:
            events.append("destroy")

        monkeypatch.setattr(mailbox, "ack", rejected_ack)
        assert not await coordinator.deliver_child_result(
            attempt_id="attempt-ack-failed",
            result_message_id="result-ack-failed",
            source=source,
            target=target,
            payload={"status": "completed"},
            apply_result=apply_result,
            destroy=destroy,
        )

        assert events == ["ack"]
        assert _mail_status(mailbox, "result-ack-failed") == "leased"
        assert await _receipt_count(sessions, "attempt-ack-failed") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result_message_id", "source", "mismatched_field"),
    [
        (
            "different-result-message",
            AgentAddress("project-1", "child", 3),
            "result_message_id",
        ),
        (
            "result-message-canonical",
            AgentAddress("different-project", "child", 3),
            "project_id",
        ),
        (
            "result-message-canonical",
            AgentAddress("project-1", "different-child", 3),
            "agent_id",
        ),
        (
            "result-message-canonical",
            AgentAddress("project-1", "child", 4),
            "generation",
        ),
    ],
)
async def test_existing_receipt_rejects_conflicting_canonical_identity(
    tmp_path: Path,
    result_message_id: str,
    source: AgentAddress,
    mismatched_field: str,
) -> None:
    async with _runtime_environment(tmp_path) as (sessions, target, mailbox):
        canonical_source = AgentAddress("project-1", "child", 3)
        coordinator = ParentChildRuntimeCoordinator(
            sessions,
            mailbox_for_project=lambda _project_id: mailbox,
        )

        assert await coordinator.deliver_child_result(
            attempt_id="attempt-canonical",
            result_message_id="result-message-canonical",
            source=canonical_source,
            target=target,
            payload={"status": "completed"},
            destroy=lambda: _completed_destroy(),
        )

        with pytest.raises(ConflictError) as caught:
            await coordinator.deliver_child_result(
                attempt_id="attempt-canonical",
                result_message_id=result_message_id,
                source=source,
                target=target,
                payload={"status": "completed"},
                destroy=lambda: _completed_destroy(),
            )

        assert caught.value.api_error.code == "runtime_child_attempt_receipt_conflict"
        assert caught.value.api_error.details == {
            "attempt_id": "attempt-canonical",
            "mismatched_fields": [mismatched_field],
        }


async def _completed_destroy() -> None:
    return None


@pytest.mark.asyncio
async def test_destroy_failure_leaves_no_receipt_and_restart_resumes_after_mail_ack(
    tmp_path: Path,
) -> None:
    async with _runtime_environment(tmp_path) as (sessions, target, mailbox):
        source = AgentAddress("project-1", "child", 1)
        apply_calls = 0
        destroy_calls = 0

        def apply_result(_attempt_id: str, _payload: dict) -> None:
            nonlocal apply_calls
            apply_calls += 1

        async def failing_destroy() -> None:
            nonlocal destroy_calls
            destroy_calls += 1
            raise RuntimeError("destroy_failed")

        first = ParentChildRuntimeCoordinator(
            sessions,
            mailbox_for_project=lambda _project_id: mailbox,
        )
        with pytest.raises(RuntimeError, match="destroy_failed"):
            await first.deliver_child_result(
                attempt_id="attempt-recovery",
                result_message_id="result-recovery",
                source=source,
                target=target,
                payload={"status": "completed"},
                apply_result=apply_result,
                destroy=failing_destroy,
            )
        assert _mail_status(mailbox, "result-recovery") == "delivered"
        assert await _receipt_count(sessions, "attempt-recovery") == 0

        async def successful_destroy() -> None:
            nonlocal destroy_calls
            destroy_calls += 1

        restarted = ParentChildRuntimeCoordinator(
            sessions,
            mailbox_for_project=lambda _project_id: mailbox,
        )
        assert await restarted.deliver_child_result(
            attempt_id="attempt-recovery",
            result_message_id="result-recovery",
            source=source,
            target=target,
            payload={"status": "completed"},
            apply_result=apply_result,
            destroy=successful_destroy,
        )
        assert apply_calls == 1
        assert destroy_calls == 2
        assert await _receipt_count(sessions, "attempt-recovery") == 1


@pytest.mark.asyncio
async def test_receipt_commit_crash_only_backfills_receipt_after_destroy(
    tmp_path: Path,
) -> None:
    async with _runtime_environment(
        tmp_path,
        session_class=ReceiptCommitFailingSession,
    ) as (sessions, target, mailbox):
        source = AgentAddress("project-1", "child", 2)
        apply_calls = 0
        destroy_calls = 0

        def apply_result(_attempt_id: str, _payload: dict) -> None:
            nonlocal apply_calls
            apply_calls += 1

        async def destroy() -> None:
            nonlocal destroy_calls
            destroy_calls += 1

        coordinator = ParentChildRuntimeCoordinator(
            sessions,
            mailbox_for_project=lambda _project_id: mailbox,
        )
        ReceiptCommitFailingSession.fail_next_receipt_commit = True
        with pytest.raises(RuntimeError, match="receipt_commit_failed"):
            await coordinator.deliver_child_result(
                attempt_id="attempt-backfill",
                result_message_id="result-backfill",
                source=source,
                target=target,
                payload={"status": "completed"},
                apply_result=apply_result,
                destroy=destroy,
            )
        assert await _receipt_count(sessions, "attempt-backfill") == 0

        assert await coordinator.deliver_child_result(
            attempt_id="attempt-backfill",
            result_message_id="result-backfill",
            source=source,
            target=target,
            payload={"status": "completed"},
            apply_result=apply_result,
            destroy=destroy,
        )
        assert apply_calls == 1
        assert destroy_calls == 1
        assert await _receipt_count(sessions, "attempt-backfill") == 1
