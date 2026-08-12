from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import bridle.agent.container.backend as container_backend_module
import bridle.agent.runtime.gateway as gateway_module
import bridle.logging.facade as logging_facade_module
from bridle.agent.container.backend import AgentContainerBackend
from bridle.agent.container.boundary import compute_boundary_fingerprint
from bridle.agent.container.candidate_service import CandidateExecutionService
from bridle.agent.container.container_service import ContainerBackendRegistry
from bridle.agent.container.image_identity import require_immutable_image_reference
from bridle.agent.runtime.agent_runtime import RuntimeRole, RuntimeState
from bridle.agent.runtime.change_outbox import (
    AtomicPatchCommitter,
    ChangeCorrelation,
    ChangeOutbox,
)
from bridle.agent.runtime.gateway import AgentGateway, _ParentRuntimeWorker
from bridle.agent.runtime.host import AgentRuntimeHost
from bridle.agent.runtime.mailbox import AgentAddress, MailboxResult, MailEnvelope
from bridle.agent.runtime.modification_workflow import (
    ModificationEvent,
    ModificationState,
    ModificationWorkflow,
)
from bridle.agent.runtime.parent_child_runtime import ParentChildRuntimeCoordinator
from bridle.agent.runtime.persistent_mailbox import PersistentMailbox
from bridle.agent.runtime.project_map_agent import ProjectRuntimeShutdownError
from bridle.agent.runtime.project_registry import ProjectRuntimeRegistry
from bridle.agent.runtime.session_runtime_lifecycle import RuntimeSessionLifecycle
from bridle.database import configure_sqlite_engine
from bridle.features.project_map.patch_schemas import PlanPatchSchema
from bridle.features.project_map.store import ProjectPlanStore
from bridle.features.projects.service import ProjectService
from bridle.logging.facade import LoggingFacade
from bridle.logging.schema import LogEvent
from bridle.models.agent_runtime import AgentRuntimeRecord, RuntimeInputResultRecord
from bridle.models.project import ProjectRecord
from bridle.models.project_message import ProjectMessageRecord
from bridle.models.project_runtime_recovery import ProjectRuntimeRecoveryRecord
from bridle.models.project_session import ProjectSessionRecord
from tests.agent.runtime.test_agent_runtime_host import _database, _grant
from tests.helpers.app_factory import (
    TEST_AGENT_IMAGE_DIGEST,
    create_test_app,
    create_test_container_backend_registry,
)
from tests.helpers.providers import TestAgentProviderFactory
from tests.helpers.turns import create_queued_turn
from tests.helpers.verification_fixtures import (
    PassingStructuredRunner,
    advance_to_implementing,
    freeze_contract_for_candidate_identity,
)


@pytest_asyncio.fixture
async def runtime_db(tmp_path: Path):
    engine, sessions = await _database(tmp_path)
    try:
        yield engine, sessions
    finally:
        await engine.dispose()


class _CaptureSink:
    def __init__(self) -> None:
        self.events: list[LogEvent] = []
        self.forced = asyncio.Event()

    def emit(self, event: LogEvent) -> None:
        self.events.append(event)
        if event.action == "app.runtime_shutdown_forced":
            self.forced.set()


def _assert_runtime_log_contract(
    event: LogEvent,
    *,
    action: str,
    sensitive_value: str,
) -> None:
    assert event.action == action
    assert event.trace_id
    assert event.message_id
    assert event.project_id
    assert event.agent_id
    assert event.generation is not None
    assert event.duration_ms is not None and event.duration_ms >= 0
    assert event.detail.get("attempt") is not None
    assert sensitive_value not in json.dumps(asdict(event), ensure_ascii=False, default=str)


def _prepare_implementing_candidate(
    store: ProjectPlanStore,
    node_id: str,
):
    safe_name = hashlib.sha256(node_id.encode("utf-8")).hexdigest()[:6]
    source_path = f"src/{safe_name}.py"
    test_path = f"tests/test_{safe_name}.py"
    source = store.project_root / source_path
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("VALUE = 1\n", encoding="utf-8")
    test_file = store.project_root / test_path
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text(
        f"def test_{safe_name}():\n    assert True\n",
        encoding="utf-8",
    )
    store.rescan()
    store.run_semantic_scan()
    command = f"python -m pytest {test_path} -q"
    store.patch(
        PlanPatchSchema.model_validate(
            {
                "add_nodes": [
                    {
                        "id": node_id,
                        "title": f"Verification {node_id}",
                        "goal": "Exercise persisted verification recovery",
                        "node_type": "code_change",
                        "module_id": f"m-{safe_name}",
                        "files": [source_path],
                        "tests": [command],
                    }
                ]
            }
        )
    )
    snapshot = store.module_execution_snapshot(node_id)
    workflow = ModificationWorkflow(store)
    contract = freeze_contract_for_candidate_identity(
        workflow,
        node_id,
        project_root=store.project_root,
        test_commands=[command],
        test_paths=[test_path],
        map_seq=store.latest_change_seq(),
        boundary_fingerprint=compute_boundary_fingerprint(
            module_id=str(snapshot["module_id"]),
            implementation_entities=list(snapshot["implementation_entities"]),
            test_entities=list(snapshot["test_entities"]),
            interfaces=list(snapshot.get("interfaces") or []),
            readonly_files=[],
            test_dir=snapshot.get("test_dir"),
        ),
        image_version=TEST_AGENT_IMAGE_DIGEST,
    )
    advance_to_implementing(workflow, node_id, contract)
    setup = CandidateExecutionService(
        store.project_root,
        image_ref=TEST_AGENT_IMAGE_DIGEST,
    ).load_execution_spec(
        store.get_node(node_id)["execution_spec"],
        expected_node_id=node_id,
        run_id=f"setup-{node_id}",
    )
    return setup, contract, workflow


def _persist_final_run(
    store: ProjectPlanStore,
    workflow: ModificationWorkflow,
    *,
    node_id: str,
    candidate_id: str,
    contract_version: str,
    run_id: str,
) -> dict:
    submitted = workflow.apply(
        node_id,
        event=ModificationEvent.SUBMITTED,
        event_id=f"setup:{node_id}:submitted",
        payload={"candidate_id": candidate_id},
    )
    run = store.enqueue_verification_run(
        run_id=run_id,
        node_id=node_id,
        phase="final",
        source_revision=int(submitted["revision"]),
        contract_version=contract_version,
        candidate_id=candidate_id,
    )
    workflow.apply(
        node_id,
        event=ModificationEvent.FINAL_VERIFICATION_STARTED,
        event_id=f"verification:{run_id}:started",
        payload={"verification_run_id": run_id, "phase": "final"},
    )
    return run


async def _wait_for_modification_state(
    workflow: ModificationWorkflow,
    node_id: str,
    state: ModificationState,
    *,
    timeout: float = 2.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while workflow.get(node_id)["state"] != state.value:
        if loop.time() >= deadline:
            pytest.fail(
                f"modification state did not reach {state.value}: "
                f"{workflow.get(node_id)['state']}"
            )
        await asyncio.sleep(0.01)


def _receipt_exists(root: Path, message_id: str) -> bool:
    with closing(sqlite3.connect(root / ".bridle" / "plan.db")) as connection:
        return connection.execute(
            "SELECT 1 FROM map_applied_messages WHERE message_id = ?",
            (message_id,),
        ).fetchone() is not None


async def _enqueue(
    root: Path,
    project_id: str,
    message_id: str,
    *,
    payload: dict[str, object] | None = None,
) -> None:
    mailbox = PersistentMailbox(
        root / ".bridle" / "mail.db",
        project_id=project_id,
        consumer_id="ar07-producer",
    )
    result = mailbox.enqueue(
        MailEnvelope(
            message_id=message_id,
            message_type="CodeChanged",
            source=AgentAddress(project_id, "change-outbox", 1),
            target=AgentAddress(project_id, "map-runtime", 1),
            payload=payload or {"path": "a.py"},
        )
    )
    assert result.status == "inserted"
    await mailbox.close()


async def _runtime_input_mail(
    root: Path,
    sessions,
    *,
    project_id: str,
    session_id: str,
    target: AgentAddress,
    message_id: str,
    clock,
    facade: LoggingFacade,
) -> tuple[PersistentMailbox, ProjectMessageRecord, ProjectPlanStore]:
    root.mkdir(parents=True, exist_ok=True)
    async with sessions() as db:
        db.add(ProjectRecord(id=project_id, path=str(root), name=project_id))
        db.add(
            ProjectSessionRecord(
                id=session_id,
                project_id=project_id,
                project_path_snapshot=str(root),
                title="mailbox-runtime",
                role="planning",
                status="active",
            )
        )
        await db.commit()
        message = await create_queued_turn(
            db,
            session_id,
            content=message_id,
            target=target,
        )
    mailbox = PersistentMailbox(
        root / ".bridle" / "mail.db",
        project_id=project_id,
        consumer_id="runtime-test",
        lease_seconds=0.1,
        retry_base_seconds=0.05,
        retry_max_seconds=0.05,
        clock=clock,
        facade=facade,
        default_target=target,
    )
    inserted = mailbox.enqueue(
        MailEnvelope(
            message_id=message.id,
            message_type="runtime-input",
            source=AgentAddress(project_id, "user", 1),
            target=target,
            payload={"message_id": message_id},
        )
    )
    assert inserted.status == "inserted"
    store = ProjectPlanStore(root, project_id=project_id, facade=facade)
    store.initialize(scan_if_created=False)
    return mailbox, message, store


@pytest.mark.asyncio
async def test_restarted_consumer_acks_committed_result_without_provider_replay(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, sessions = runtime_db
    now = [datetime(2030, 1, 1, tzinfo=UTC)]

    def clock() -> datetime:
        return now[0]

    sink = _CaptureSink()
    facade = LoggingFacade(sinks=[sink])
    monkeypatch.setattr(gateway_module, "get_logging_facade", lambda: facade)
    target = AgentAddress("ack-reconcile", "parent", 1)
    mailbox, message, store = await _runtime_input_mail(
        tmp_path / "ack-reconcile",
        sessions,
        project_id="ack-reconcile",
        session_id="ack-reconcile-session",
        target=target,
        message_id="ack-reconcile-message",
        clock=clock,
        facade=facade,
    )
    mail_path = tmp_path / "ack-reconcile" / ".bridle" / "mail.db"
    with closing(sqlite3.connect(mail_path)) as connection:
        sequence_no = int(
            connection.execute(
                "SELECT sequence_no FROM mail_messages WHERE message_id=?",
                (message.id,),
            ).fetchone()[0]
        )

    first_coordinator = ParentChildRuntimeCoordinator(sessions, facade=facade)
    first_worker = _ParentRuntimeWorker(
        first_coordinator,
        mailbox,
        target,
        "ack-reconcile-session",
        store,
    )
    provider_calls = 0
    ack_calls = 0
    ack_failed = asyncio.Event()

    async def initial_provider(_content: str) -> str:
        nonlocal provider_calls
        provider_calls += 1
        return "saved"

    def fail_ack(
        message_id: str,
        _lease_token: str,
        *,
        target: AgentAddress,
    ) -> MailboxResult:
        nonlocal ack_calls
        ack_calls += 1
        if ack_calls == 3:
            ack_failed.set()
        return MailboxResult(
            status="busy_exhausted",
            message_id=message_id,
            attempt=ack_calls,
            envelope=None,
        )

    monkeypatch.setattr(mailbox, "ack", fail_ack)
    first_runner = asyncio.create_task(first_worker.run(None))
    first_submit = asyncio.create_task(
        first_worker.submit(
            sequence_no=sequence_no,
            message_id=message.id,
            provider=initial_provider,
            trace_id="trace-ack-first-consumer",
        )
    )
    try:
        await asyncio.wait_for(ack_failed.wait(), timeout=2)
        for _ in range(50):
            with closing(sqlite3.connect(mail_path)) as connection:
                status = connection.execute(
                    "SELECT status FROM mail_messages WHERE message_id=?",
                    (message.id,),
                ).fetchone()[0]
            if status == "retry_wait":
                break
            await asyncio.sleep(0.01)
        assert status == "retry_wait"
    finally:
        first_submit.cancel()
        first_runner.cancel()
        await asyncio.gather(first_submit, first_runner, return_exceptions=True)
        await mailbox.close()

    assert provider_calls == 1
    assert ack_calls == 3
    now[0] += timedelta(seconds=1)
    restarted_mailbox = PersistentMailbox(
        mail_path,
        project_id="ack-reconcile",
        consumer_id="runtime-test-restarted",
        lease_seconds=0.1,
        retry_base_seconds=0.05,
        retry_max_seconds=0.05,
        clock=clock,
        facade=facade,
        default_target=target,
    )
    restarted_coordinator = ParentChildRuntimeCoordinator(sessions, facade=facade)
    restarted_worker = _ParentRuntimeWorker(
        restarted_coordinator,
        restarted_mailbox,
        target,
        "ack-reconcile-session",
        store,
    )
    replay_calls = 0

    async def replay_provider(_content: str) -> str:
        nonlocal replay_calls
        replay_calls += 1
        raise AssertionError("provider_replayed_committed_result")

    runner = asyncio.create_task(restarted_worker.run(None))
    try:
        reply = await asyncio.wait_for(
            restarted_worker.submit(
                sequence_no=sequence_no,
                message_id=message.id,
                provider=replay_provider,
                trace_id="trace-ack-reconcile",
            ),
            timeout=2,
        )
        assert reply.content == "saved"
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await restarted_mailbox.close()

    assert replay_calls == 0
    assert provider_calls == 1
    with closing(sqlite3.connect(mail_path)) as connection:
        status, lease_token = connection.execute(
            "SELECT status, lease_token FROM mail_messages WHERE message_id=?",
            (message.id,),
        ).fetchone()
        claim_plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM mail_messages "
            "WHERE target_address = ? "
            "AND status IN ('pending', 'retry_wait', 'leased') "
            "AND (status = 'pending' "
            "OR (status = 'retry_wait' AND next_retry_at <= ?) "
            "OR (status = 'leased' AND lease_expires_at <= ?)) "
            "ORDER BY sequence_no LIMIT 1",
            (target.to_uri(), "2030-01-01T00:00:01Z", "2030-01-01T00:00:01Z"),
        ).fetchall()
    assert (status, lease_token) == ("delivered", None)
    claim_details = [str(row[3]) for row in claim_plan]
    assert all("SCAN mail_messages" not in item for item in claim_details)
    assert all("USE TEMP B-TREE" not in item for item in claim_details)
    ack_event = next(
        event for event in sink.events
        if event.action == "runtime_input.ack_reconciled"
    )
    _assert_runtime_log_contract(
        ack_event,
        action="runtime_input.ack_reconciled",
        sensitive_value="saved",
    )


@pytest.mark.asyncio
async def test_mailbox_claim_uses_partial_active_index_after_large_delivered_history(
    tmp_path: Path,
) -> None:
    project_id = "mailbox-active-index"
    target = AgentAddress(project_id, "worker", 1)
    source = AgentAddress(project_id, "source", 1)
    database_path = tmp_path / "mailbox-active-index.db"
    mailbox = PersistentMailbox(
        database_path,
        project_id=project_id,
        consumer_id="consumer-active-index",
        capacity=6000,
    )
    timestamp = "2030-01-01T00:00:00.000000Z"
    try:
        with closing(sqlite3.connect(database_path)) as connection:
            connection.execute(
                "WITH RECURSIVE history(sequence_no) AS ("
                "SELECT 1 UNION ALL SELECT sequence_no + 1 FROM history "
                "WHERE sequence_no < 5000) "
                "INSERT INTO mail_messages("
                "message_id, source_address, target_address, message_type, "
                "payload_json, sequence_no, status, attempt, created_at, updated_at"
                ") SELECT 'delivered-' || sequence_no, ?, ?, 'runtime-input', '{}', "
                "sequence_no, 'delivered', 1, ?, ? FROM history",
                (source.to_uri(), target.to_uri(), timestamp, timestamp),
            )
            connection.execute(
                "INSERT INTO mail_messages("
                "message_id, source_address, target_address, message_type, "
                "payload_json, sequence_no, status, attempt, created_at, updated_at"
                ") VALUES ('pending-tail', ?, ?, 'runtime-input', '{}', 5001, "
                "'pending', 0, ?, ?)",
                (source.to_uri(), target.to_uri(), timestamp, timestamp),
            )
            connection.commit()
            index_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND name='mail_messages_active_target_sequence_idx'"
            ).fetchone()
            plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM mail_messages "
                "WHERE target_address = ? "
                "AND status IN ('pending', 'retry_wait', 'leased') AND ("
                "status = 'pending' OR (status = 'retry_wait' AND next_retry_at <= ?) "
                "OR (status = 'leased' AND lease_expires_at <= ?)) "
                "ORDER BY sequence_no LIMIT 1",
                (target.to_uri(), timestamp, timestamp),
            ).fetchall()

        assert index_sql is not None
        normalized_sql = " ".join(str(index_sql[0]).lower().split())
        assert "where status in ('pending', 'retry_wait', 'leased')" in normalized_sql
        details = [str(row[3]) for row in plan]
        assert any("mail_messages_active_target_sequence_idx" in item for item in details)
        assert all("SCAN mail_messages" not in item for item in details)
        assert all("USE TEMP B-TREE" not in item for item in details)
        claimed = mailbox.claim(target)
        assert claimed.status == "claimed"
        assert claimed.message_id == "pending-tail"
    finally:
        await mailbox.close()


@pytest.mark.asyncio
async def test_uncommitted_result_nacks_with_backoff_and_provider_failed_log(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, sessions = runtime_db
    now = [datetime(2031, 1, 1, tzinfo=UTC)]

    def clock() -> datetime:
        return now[0]

    sink = _CaptureSink()
    facade = LoggingFacade(sinks=[sink])
    monkeypatch.setattr(gateway_module, "get_logging_facade", lambda: facade)
    target = AgentAddress("provider-retry", "parent", 1)
    mailbox, message, store = await _runtime_input_mail(
        tmp_path / "provider-retry",
        sessions,
        project_id="provider-retry",
        session_id="provider-retry-session",
        target=target,
        message_id="provider-retry-message",
        clock=clock,
        facade=facade,
    )
    worker = _ParentRuntimeWorker(
        ParentChildRuntimeCoordinator(sessions, facade=facade),
        mailbox,
        target,
        "provider-retry-session",
        store,
    )
    failed_once = asyncio.Event()
    calls = 0

    async def provider(_content: str) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            failed_once.set()
            raise RuntimeError("provider_probe_failed")
        return "recovered"

    runner = asyncio.create_task(worker.run(None))
    submitted = asyncio.create_task(
        worker.submit(
            sequence_no=1,
            message_id=message.id,
            provider=provider,
            trace_id="trace-provider-retry",
        )
    )
    try:
        await asyncio.wait_for(failed_once.wait(), timeout=1)
        for _ in range(100):
            if any(
                event.action == "runtime_input.provider_failed"
                for event in sink.events
            ):
                break
            await asyncio.sleep(0.01)
        with closing(sqlite3.connect(tmp_path / "provider-retry" / ".bridle" / "mail.db")) as connection:
            status, retry_count, next_retry_at = connection.execute(
                "SELECT status, attempt, next_retry_at FROM mail_messages "
                "WHERE message_id=?",
                (message.id,),
            ).fetchone()
        assert status == "retry_wait"
        assert retry_count == 1
        assert next_retry_at is not None
        with pytest.raises(RuntimeError, match="provider_probe_failed"):
            await asyncio.wait_for(submitted, timeout=1)
        now[0] += timedelta(seconds=1)
        result = None
        for _ in range(200):
            async with sessions() as db:
                result = (
                    await db.execute(
                        select(RuntimeInputResultRecord).where(
                            RuntimeInputResultRecord.message_id == message.id
                        )
                    )
                ).scalar_one_or_none()
            if calls == 2 and result is not None:
                break
            await asyncio.sleep(0.01)
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await mailbox.close()

    assert calls == 2
    provider_failed = next(
        event for event in sink.events
        if event.action == "runtime_input.provider_failed"
    )
    _assert_runtime_log_contract(
        provider_failed,
        action="runtime_input.provider_failed",
        sensitive_value="provider_probe_failed",
    )
    assert result is not None and result.status == "handled"


@pytest.mark.asyncio
async def test_lost_lease_does_not_deliver_and_logs_lease_lost(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, sessions = runtime_db
    now = [datetime(2032, 1, 1, tzinfo=UTC)]
    sink = _CaptureSink()
    facade = LoggingFacade(sinks=[sink])
    monkeypatch.setattr(gateway_module, "get_logging_facade", lambda: facade)
    target = AgentAddress("lost-lease", "parent", 1)
    mailbox, message, store = await _runtime_input_mail(
        tmp_path / "lost-lease",
        sessions,
        project_id="lost-lease",
        session_id="lost-lease-session",
        target=target,
        message_id="lost-lease-message",
        clock=lambda: now[0],
        facade=facade,
    )
    claimed = mailbox.claim(target)
    assert claimed.status == "claimed" and claimed.lease_token is not None
    with closing(sqlite3.connect(tmp_path / "lost-lease" / ".bridle" / "mail.db")) as connection:
        connection.execute(
            "UPDATE mail_messages SET lease_owner='replacement-consumer', "
            "lease_token='replacement-token' "
            "WHERE message_id=?",
            (message.id,),
        )
        connection.commit()
    worker = _ParentRuntimeWorker(
        ParentChildRuntimeCoordinator(sessions, facade=facade),
        mailbox,
        target,
        "lost-lease-session",
        store,
    )
    try:
        result = await worker._ack_with_retry(
            message_id=message.id,
            lease_token=claimed.lease_token,
            target=target,
            trace_id="trace-lost-lease",
        )
    finally:
        await mailbox.close()

    assert result == "lost_lease"
    with closing(sqlite3.connect(tmp_path / "lost-lease" / ".bridle" / "mail.db")) as connection:
        assert connection.execute(
            "SELECT status FROM mail_messages WHERE message_id=?",
            (message.id,),
        ).fetchone()[0] == "leased"
    lease_lost = next(
        event for event in sink.events
        if event.action == "runtime_mail.lease_lost"
    )
    _assert_runtime_log_contract(
        lease_lost,
        action="runtime_mail.lease_lost",
        sensitive_value=str(claimed.lease_token),
    )


@pytest.mark.asyncio
async def test_lifespan_interrupts_every_legacy_role_state_without_parent_restart(
    tmp_path: Path,
    runtime_db,
) -> None:
    project_id = "legacy-matrix-project"
    session_id = "legacy-matrix-session"
    _engine, sessions = runtime_db
    async with sessions() as db:
        db.add(ProjectRecord(id=project_id, path=str(tmp_path), name="legacy-matrix"))
        db.add(
            ProjectSessionRecord(
                id=session_id,
                project_id=project_id,
                project_path_snapshot=str(tmp_path),
                title="legacy matrix",
                role="planning",
                status="active",
            )
        )
        for role in ("parent", "child", "map"):
            for index, state in enumerate(("CREATING", "READY", "RUNNING", "STOPPING"), 1):
                db.add(
                    AgentRuntimeRecord(
                        id=f"{role}-{state.lower()}",
                        runtime_type=role,
                        owner_type="session" if role != "map" else "project",
                        owner_id=session_id if role != "map" else project_id,
                        project_id=project_id,
                        session_id=session_id if role != "map" else None,
                        agent_id=f"{role}-{state.lower()}",
                        generation=index,
                        status=state,
                    )
                )
        await db.commit()
    host = AgentRuntimeHost(sessions)
    lifecycle = RuntimeSessionLifecycle(sessions, host=host)

    assert await lifecycle.recover_before_requests() == 12

    async with sessions() as db:
        rows = (await db.execute(select(AgentRuntimeRecord))).scalars().all()
    assert len(rows) == 12
    assert {row.status for row in rows} == {"INTERRUPTED"}
    assert {row.status_reason for row in rows} == {"process_restart"}
    assert host.active_handles() == ()


@pytest.mark.asyncio
async def test_recovery_status_table_upgrades_legacy_database_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import bridle.models  # noqa: F401
    from bridle.models.base import Base

    engine = configure_sqlite_engine(
        create_async_engine(
            f"sqlite+aiosqlite:///{(tmp_path / 'application.db').as_posix()}",
            echo=False,
        )
    )
    legacy_tables = [
        table
        for table in Base.metadata.sorted_tables
        if table.name != "project_runtime_recovery"
    ]
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda sync: Base.metadata.create_all(sync, tables=legacy_tables)
        )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        db.add(ProjectRecord(id="legacy-project", path=str(tmp_path), name="legacy"))
        db.add(
            ProjectSessionRecord(
                id="legacy-session",
                project_id="legacy-project",
                project_path_snapshot=str(tmp_path),
                title="legacy session",
                role="planning",
                status="closed",
            )
        )
        db.add(
            AgentRuntimeRecord(
                id="legacy-runtime",
                runtime_type="parent",
                owner_type="session",
                owner_id="legacy-session",
                project_id="legacy-project",
                session_id="legacy-session",
                agent_id="legacy-parent",
                generation=1,
                status="INTERRUPTED",
            )
        )
        await db.commit()

    async def legacy_snapshot() -> dict[str, list[dict]]:
        snapshot: dict[str, list[dict]] = {}
        async with sessions() as db:
            for model in (ProjectRecord, ProjectSessionRecord, AgentRuntimeRecord):
                rows = (
                    await db.execute(select(model.__table__).order_by(model.__table__.c.id))
                ).mappings().all()
                snapshot[model.__tablename__] = [dict(row) for row in rows]
        return snapshot

    before = await legacy_snapshot()
    registry = ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions))
    app = await create_test_app(
        monkeypatch,
        tmp_path,
        session_factory=sessions,
        runtime_lifecycle=RuntimeSessionLifecycle(sessions),
        project_runtime_registry=registry,
    )

    try:
        async with engine.begin() as connection:
            tables = await connection.run_sync(
                lambda sync: set(inspect(sync).get_table_names())
            )
        assert "project_runtime_recovery" not in tables

        for _attempt in range(2):
            async with app.router.lifespan_context(app):
                pass
            assert await legacy_snapshot() == before

        async with engine.begin() as connection:
            tables = await connection.run_sync(
                lambda sync: set(inspect(sync).get_table_names())
            )
        assert "project_runtime_recovery" in tables
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lifespan_recovers_pending_map_mail_before_requests(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = "project-recovery"
    (tmp_path / "a.py").write_text("A = 1\n", encoding="utf-8")
    ProjectPlanStore(tmp_path, project_id=project_id).initialize(scan_if_created=False)
    await _enqueue(tmp_path, project_id, "recovery-message")
    _engine, sessions = runtime_db
    async with sessions() as db:
        db.add(ProjectRecord(id=project_id, path=str(tmp_path), name="recovery"))
        await db.commit()
    registry = ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions))
    app = await create_test_app(
        monkeypatch,
        tmp_path,
        session_factory=sessions,
        runtime_lifecycle=RuntimeSessionLifecycle(sessions),
        project_runtime_registry=registry,
    )

    async with app.router.lifespan_context(app):
        assert _receipt_exists(tmp_path, "recovery-message")
        assert registry.generation(project_id) == 1

    assert registry.active_count == 0


@pytest.mark.asyncio
async def test_lifespan_recovers_verification_without_new_request(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        container_backend_module,
        "resolve_image_identity",
        require_immutable_image_reference,
    )
    project_id = "project-verification-recovery"
    store = ProjectPlanStore(tmp_path, project_id=project_id)
    store.initialize(scan_if_created=False)
    fixtures = {}
    for label in ("queued", "deferred", "expired-running"):
        node_id = f"node-verification-{label}"
        setup, contract, workflow = _prepare_implementing_candidate(
            store,
            node_id,
        )
        candidate_id = setup.candidate_id
        run = _persist_final_run(
            store,
            workflow,
            node_id=node_id,
            candidate_id=candidate_id,
            contract_version=contract.contract_version,
            run_id=f"verify-{label}",
        )
        fixtures[label] = {
            "node_id": node_id,
            "candidate_id": candidate_id,
            "candidate_root": setup.workspace.root,
            "run_id": run["run_id"],
        }

    now = time.time()
    deferred_claim = store.claim_verification_run(
        str(fixtures["deferred"]["run_id"]),
        now_timestamp=now,
        lease_seconds=60,
    )
    assert deferred_claim is not None
    deferred = store.defer_verification_run(
        str(fixtures["deferred"]["run_id"]),
        lease_token=str(deferred_claim["lease_token"]),
        error_code="container_temporarily_unavailable",
        now_timestamp=now,
    )
    future_deadline = float(deferred["next_retry_at"])
    assert future_deadline > time.time()
    expired = store.claim_verification_run(
        str(fixtures["expired-running"]["run_id"]),
        now_timestamp=now - 120,
        lease_seconds=1,
    )
    assert expired is not None
    assert float(expired["lease_expires_at"]) < time.time()

    runner = PassingStructuredRunner(tmp_path)
    container_backend_registry = ContainerBackendRegistry(
        owner_namespace="verification-recovery",
        backend_factory=lambda project_root, owner_namespace: AgentContainerBackend(
            project_root,
            owner_namespace=owner_namespace,
            runner=runner,
        )
    )
    del workflow, store, setup, contract, run
    _engine, sessions = runtime_db
    async with sessions() as db:
        db.add(ProjectRecord(id=project_id, path=str(tmp_path), name="verification"))
        await db.commit()
    registry = ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions))
    app = await create_test_app(
        monkeypatch,
        tmp_path,
        session_factory=sessions,
        runtime_lifecycle=RuntimeSessionLifecycle(sessions),
        project_runtime_registry=registry,
        container_backend_registry=container_backend_registry,
    )

    async with app.router.lifespan_context(app):
        reopened = ProjectPlanStore.open_existing(tmp_path)
        reopened_workflow = ModificationWorkflow(reopened)
        for fixture in fixtures.values():
            await _wait_for_modification_state(
                reopened_workflow,
                str(fixture["node_id"]),
                ModificationState.READY_TO_PUBLISH,
                timeout=4.0,
            )
            result_path = Path(fixture["candidate_root"]) / "result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            assert result["candidate_id"] == fixture["candidate_id"]
            assert result["status"] == "ready"
        assert {item["candidate_id"] for item in runner.executions} == {
            fixture["candidate_id"] for fixture in fixtures.values()
        }
        deferred_execution = next(
            item
            for item in runner.executions
            if item["candidate_id"] == fixtures["deferred"]["candidate_id"]
        )
        assert float(deferred_execution["executed_at"]) >= future_deadline

    assert app.state.agent_gateway._verification_loops == {}
    assert not any(
        task.get_name().startswith("verification-loop:") and not task.done()
        for task in asyncio.all_tasks()
    )


@pytest.mark.asyncio
async def test_running_verification_loop_discovers_persisted_trigger_without_new_request(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        container_backend_module,
        "resolve_image_identity",
        require_immutable_image_reference,
    )
    project_id = "project-verification-running-loop"
    store = ProjectPlanStore(tmp_path, project_id=project_id)
    store.initialize(scan_if_created=False)
    node_id = "node-verification-running-loop"
    setup, _contract, workflow = _prepare_implementing_candidate(
        store,
        node_id,
    )
    candidate_id = setup.candidate_id
    runner = PassingStructuredRunner(tmp_path)
    container_backend_registry = ContainerBackendRegistry(
        owner_namespace="verification-running-loop",
        backend_factory=lambda project_root, owner_namespace: AgentContainerBackend(
            project_root,
            owner_namespace=owner_namespace,
            runner=runner,
        )
    )
    candidate_root = setup.workspace.root
    del workflow, store, setup
    _engine, sessions = runtime_db
    async with sessions() as db:
        db.add(ProjectRecord(id=project_id, path=str(tmp_path), name="verification-loop"))
        await db.commit()
    registry = ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions))
    app = await create_test_app(
        monkeypatch,
        tmp_path,
        session_factory=sessions,
        runtime_lifecycle=RuntimeSessionLifecycle(sessions),
        project_runtime_registry=registry,
        container_backend_registry=container_backend_registry,
    )

    async with app.router.lifespan_context(app):
        independent_store = ProjectPlanStore.open_existing(tmp_path)
        independent_workflow = ModificationWorkflow(independent_store)
        independent_workflow.apply(
            node_id,
            event=ModificationEvent.SUBMITTED,
            event_id=f"independent:{node_id}:submitted",
            payload={"candidate_id": candidate_id},
        )
        await _wait_for_modification_state(
            independent_workflow,
            node_id,
            ModificationState.READY_TO_PUBLISH,
        )
        result = json.loads((candidate_root / "result.json").read_text(encoding="utf-8"))
        assert result["candidate_id"] == candidate_id
        assert result["status"] == "ready"
        assert len(runner.executions) == 1


@pytest.mark.asyncio
async def test_lifespan_recovers_ready_outbox_pending_mail_and_skips_empty_projects(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready_root = tmp_path / "ready"
    pending_root = tmp_path / "pending"
    empty_root = tmp_path / "empty"
    ready_root.mkdir()
    pending_root.mkdir()
    empty_root.mkdir()
    ProjectPlanStore(ready_root, project_id="ready-project").initialize(
        scan_if_created=False
    )
    ProjectPlanStore(empty_root, project_id="empty-project").initialize(
        scan_if_created=False
    )
    ProjectPlanStore(pending_root, project_id="pending-project").initialize(
        scan_if_created=False
    )
    await _enqueue(pending_root, "pending-project", "pending-message")
    intent = AtomicPatchCommitter(
        ChangeOutbox(ready_root, project_id="ready-project")
    ).commit(
        "a.py",
        change_type="add",
        new_text="A = 1\n",
        correlation=ChangeCorrelation("trace-ready", "ready-project", "parent", 1),
    ).intent
    assert intent is not None
    empty_mailbox = PersistentMailbox(
        empty_root / ".bridle" / "mail.db",
        project_id="empty-project",
        consumer_id="empty-init",
    )
    await empty_mailbox.close()
    _engine, sessions = runtime_db
    async with sessions() as db:
        db.add_all(
            [
                ProjectRecord(id="ready-project", path=str(ready_root), name="ready"),
                ProjectRecord(
                    id="pending-project", path=str(pending_root), name="pending"
                ),
                ProjectRecord(id="empty-project", path=str(empty_root), name="empty"),
            ]
        )
        await db.commit()
    registry = ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions))
    app = await create_test_app(
        monkeypatch,
        tmp_path,
        session_factory=sessions,
        runtime_lifecycle=RuntimeSessionLifecycle(sessions),
        project_runtime_registry=registry,
    )

    async with app.router.lifespan_context(app):
        assert _receipt_exists(ready_root, intent.message_id)
        assert _receipt_exists(pending_root, "pending-message")
        assert registry.generation("ready-project") == 1
        assert registry.generation("pending-project") == 1
        assert registry.generation("empty-project") == 0


@pytest.mark.asyncio
async def test_lifespan_persists_and_exposes_each_project_recovery_failure(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy_root = tmp_path / "healthy"
    corrupt_plan_root = tmp_path / "corrupt-plan"
    corrupt_mail_root = tmp_path / "corrupt-mail"
    corrupt_outbox_root = tmp_path / "corrupt-outbox"
    unavailable_root = tmp_path / "unavailable"
    healthy_root.mkdir()
    corrupt_plan_root.mkdir()
    corrupt_mail_root.mkdir()
    corrupt_outbox_root.mkdir()
    (healthy_root / "a.py").write_text("A = 1\n", encoding="utf-8")
    ProjectPlanStore(healthy_root, project_id="healthy-project").initialize(
        scan_if_created=False
    )
    await _enqueue(healthy_root, "healthy-project", "healthy-message")
    ProjectPlanStore(corrupt_plan_root, project_id="corrupt-plan-project").initialize(
        scan_if_created=False
    )
    (corrupt_plan_root / ".bridle" / "plan.db").write_bytes(b"not-sqlite")
    for root, project_id in (
        (corrupt_mail_root, "corrupt-mail-project"),
        (corrupt_outbox_root, "corrupt-outbox-project"),
    ):
        ProjectPlanStore(root, project_id=project_id).initialize(scan_if_created=False)
        ChangeOutbox(root, project_id=project_id)
        mailbox = PersistentMailbox(
            root / ".bridle" / "mail.db",
            project_id=project_id,
            consumer_id="corrupt-init",
        )
        await mailbox.close()
    (corrupt_mail_root / ".bridle" / "mail.db").write_bytes(b"not-sqlite")
    (corrupt_outbox_root / ".bridle" / "change_outbox.db").write_bytes(b"not-sqlite")
    _engine, sessions = runtime_db
    async with sessions() as db:
        db.add_all(
            [
                ProjectRecord(
                    id="healthy-project", path=str(healthy_root), name="healthy"
                ),
                ProjectRecord(id="corrupt-plan-project", path=str(corrupt_plan_root), name="plan"),
                ProjectRecord(id="corrupt-mail-project", path=str(corrupt_mail_root), name="mail"),
                ProjectRecord(id="corrupt-outbox-project", path=str(corrupt_outbox_root), name="outbox"),
                ProjectRecord(
                    id="unavailable-project",
                    path=str(unavailable_root),
                    name="unavailable",
                ),
            ]
        )
        await db.commit()
    sink = _CaptureSink()
    monkeypatch.setattr(
        logging_facade_module,
        "_global_facade",
        LoggingFacade(sinks=[sink]),
    )
    app = await create_test_app(
        monkeypatch,
        tmp_path,
        session_factory=sessions,
    )

    async with app.router.lifespan_context(app):
        assert not unavailable_root.exists()
        assert _receipt_exists(healthy_root, "healthy-message")
        async with sessions() as db:
            degraded = (
                await db.execute(select(ProjectRuntimeRecoveryRecord))
            ).scalars().all()
            assert {row.project_id for row in degraded} == {
                "corrupt-plan-project",
                "corrupt-mail-project",
                "corrupt-outbox-project",
                "unavailable-project",
            }
            projects = await ProjectService.list_projects(db)
        by_id = {project.id: project for project in projects}
        assert by_id["healthy-project"].scan_status != "stale"
        assert by_id["corrupt-plan-project"].scan_status == "stale"
        assert by_id["corrupt-mail-project"].scan_status == "stale"
        assert by_id["corrupt-outbox-project"].scan_status == "stale"
        assert by_id["unavailable-project"].scan_status == "stale"
        assert not by_id["corrupt-plan-project"].can_chat
        degraded_events = [
            event for event in sink.events if event.action == "app.runtime_project_degraded"
        ]
        assert {event.project_id for event in degraded_events} == {
            "corrupt-plan-project",
            "corrupt-mail-project",
            "corrupt-outbox-project",
            "unavailable-project",
        }
        for event in degraded_events:
            assert event.detail == {"reason": "project_recovery_failed"}


@pytest.mark.asyncio
async def test_shutdown_latch_remains_closed_after_repeated_stop(
    tmp_path: Path,
    runtime_db,
) -> None:
    _engine, sessions = runtime_db
    registry = ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions))

    await registry.begin_shutdown()
    await registry.stop_all()
    await registry.stop_all()

    with pytest.raises(ProjectRuntimeShutdownError) as error:
        await registry.wake("late-project", tmp_path)
    assert error.value.error_code == "project_runtime_registry_shutting_down"


@pytest.mark.asyncio
async def test_gateway_shutdown_stops_admission_and_joins_background_turns(
    runtime_db,
) -> None:
    _engine, sessions = runtime_db
    gateway = AgentGateway(
        ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions)),
        container_backend_registry=create_test_container_backend_registry(),
        provider_factory=TestAgentProviderFactory(),
    )
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def pending_turn() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(pending_turn(), name="test-background-turn")
    gateway._turn_tasks["turn-pending"] = task
    await entered.wait()
    try:
        result = await gateway.shutdown()

        assert result.failures == ()
        assert gateway._accepting_turns is False
        assert gateway._turn_tasks == {}
        assert task.done()
        assert cancelled.is_set()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_continues_after_one_gateway_destroy_fails(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _engine, sessions = runtime_db
    registry = ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions))
    gateway = AgentGateway(
        registry,
        container_backend_registry=create_test_container_backend_registry(),
        provider_factory=TestAgentProviderFactory(),
    )
    async with sessions() as db:
        host, _coordinator = await gateway._components_for(db)
    parent = await host.create_runtime(
        role=RuntimeRole.PARENT,
        project_id="shutdown-failure-project",
        session_id="shutdown-failure-session",
        agent_id="shutdown-parent",
        generation=1,
        grant=_grant("shutdown-failure-project"),
    )
    child = await host.create_runtime(
        role=RuntimeRole.CHILD,
        project_id="shutdown-failure-project",
        session_id="shutdown-failure-session",
        agent_id="shutdown-child",
        generation=1,
        grant=_grant("shutdown-failure-project"),
        parent=parent,
    )
    await host.transition(parent, RuntimeState.RUNNING, reason="test_started")
    await host.transition(child, RuntimeState.RUNNING, reason="test_started")
    original_destroy = host.destroy
    failed_once = False

    async def fail_first_destroy(handle):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise RuntimeError("first_destroy_failed")
        return await original_destroy(handle)

    monkeypatch.setattr(host, "destroy", fail_first_destroy)
    result = await gateway.shutdown()

    assert len(result.failures) == 1
    assert {handle.state for handle in (parent, child)} == {RuntimeState.DESTROYED}
    assert host.active_handles() == ()
    assert registry.active_count == 0


@pytest.mark.asyncio
async def test_agent_gateway_instances_isolate_identical_project_and_session_keys(
    runtime_db,
) -> None:
    _engine, sessions = runtime_db
    first = AgentGateway(
        ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions)),
        container_backend_registry=create_test_container_backend_registry(),
        provider_factory=TestAgentProviderFactory(),
    )
    second = AgentGateway(
        ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions)),
        container_backend_registry=create_test_container_backend_registry(),
        provider_factory=TestAgentProviderFactory(),
    )
    first._session_memory_manager = gateway_module.SessionMemoryWindowManager()
    second._session_memory_manager = gateway_module.SessionMemoryWindowManager()
    first_turn_lock = first._session_memory_manager.turn_lock("shared-session")
    second_turn_lock = second._session_memory_manager.turn_lock("shared-session")

    async with sessions() as db:
        first_host, _ = await first._components_for(db)
        second_host, _ = await second._components_for(db)
    first_parent = await first_host.create_runtime(
        role=RuntimeRole.PARENT,
        project_id="shared-project",
        session_id="shared-session",
        agent_id="first-parent",
        generation=1,
        grant=_grant("shared-project"),
    )
    second_parent = await second_host.create_runtime(
        role=RuntimeRole.PARENT,
        project_id="shared-project",
        session_id="shared-session",
        agent_id="second-parent",
        generation=1,
        grant=_grant("shared-project"),
    )
    await first_host.transition(first_parent, RuntimeState.RUNNING, reason="test_started")
    await second_host.transition(second_parent, RuntimeState.RUNNING, reason="test_started")

    try:
        result = await first.shutdown()

        assert result.failures == ()
        assert first_parent.state is RuntimeState.DESTROYED
        assert first_host.active_handles() == ()
        assert first._runtime_components == {}
        assert second_parent.state is RuntimeState.RUNNING
        assert second_host.active_handles() == (second_parent,)
        assert len(second._runtime_components) == 1
        assert second._session_memory_manager.turn_lock("shared-session") is second_turn_lock
        assert first_turn_lock is not second_turn_lock
    finally:
        await second.shutdown()


def test_gateway_runtime_state_has_no_module_level_mutable_singletons() -> None:
    forbidden = {
        "_session_memory_manager",
        "_runtime_components",
        "_runtime_components_lock",
        "_parent_workers",
        "_parent_runtime_lock",
        "_outbox_forwarders",
        "_outbox_forwarder_lock",
        "_verification_loops",
        "_verification_loop_lock",
    }

    assert forbidden.isdisjoint(vars(gateway_module))


@pytest.mark.asyncio
async def test_shutdown_retries_failed_map_destroy_on_registry_host(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ProjectPlanStore(tmp_path, project_id="map-destroy-retry").initialize(
        scan_if_created=False
    )
    _engine, sessions = runtime_db
    host = AgentRuntimeHost(sessions)
    registry = ProjectRuntimeRegistry(runtime_host=host)
    original_destroy = host.destroy
    failed_once = False

    async def fail_first_destroy(handle):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise RuntimeError("first_map_destroy_failed")
        return await original_destroy(handle)

    monkeypatch.setattr(host, "destroy", fail_first_destroy)
    await registry.wake("map-destroy-retry", tmp_path)

    result = await registry.stop_all()

    assert failed_once
    assert len(result.failures) == 1
    assert result.failures[0].error_code == "project_runtime_stop_failed"
    assert registry.active_count == 0
    assert host.active_handles() == ()


@pytest.mark.asyncio
async def test_shutdown_reports_completed_map_finalizer_failure_and_preserves_non_map(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = "map-finalizer-retry"
    ProjectPlanStore(tmp_path, project_id=project_id).initialize(scan_if_created=False)
    _engine, sessions = runtime_db
    sink = _CaptureSink()
    facade = LoggingFacade(sinks=[sink])
    host = AgentRuntimeHost(sessions, facade=facade)
    parent = await host.create_runtime(
        role=RuntimeRole.PARENT,
        project_id=project_id,
        session_id="map-finalizer-session",
        agent_id="map-finalizer-parent",
        generation=1,
        grant=_grant(project_id),
    )
    await host.transition(parent, RuntimeState.RUNNING, reason="test_started")
    registry = ProjectRuntimeRegistry(runtime_host=host, logging_facade=facade)
    original_destroy = host.destroy
    failed = asyncio.Event()

    async def fail_first_map_destroy(handle):
        if handle.spec.role is RuntimeRole.MAP and not failed.is_set():
            failed.set()
            raise RuntimeError("retired_map_destroy_failed")
        return await original_destroy(handle)

    monkeypatch.setattr(host, "destroy", fail_first_map_destroy)
    await registry.wake(project_id, tmp_path)
    await asyncio.wait_for(failed.wait(), timeout=1)
    await asyncio.sleep(0)

    result = await registry.stop_all()

    assert len(result.failures) == 1
    assert result.failures[0].project_id == project_id
    assert result.failures[0].error_code == "project_runtime_finalizer_failed"
    assert result.failures[0].error_type == "RuntimeError"
    assert registry.active_count == 0
    assert host.active_handles() == (parent,)
    assert parent.state is RuntimeState.RUNNING
    assert any(event.action == "map.runtime_destroy_failed" for event in sink.events)
    await original_destroy(parent)


@pytest.mark.asyncio
async def test_shutdown_latches_before_forwarder_join_and_awaits_all_runtime_finalizers(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = "project-finalizer"
    (tmp_path / "a.py").write_text("A = 1\n", encoding="utf-8")
    ProjectPlanStore(tmp_path, project_id=project_id).initialize(scan_if_created=False)
    await _enqueue(tmp_path, project_id, "finalizer-message")
    _engine, sessions = runtime_db
    removed = asyncio.Event()

    async def retire_hook(_project_id: str, stage: str) -> None:
        if stage == "after_removal":
            removed.set()

    map_host = AgentRuntimeHost(sessions)
    registry = ProjectRuntimeRegistry(
        runtime_host=map_host,
        retire_hook=retire_hook,
    )
    gateway = AgentGateway(
        registry,
        container_backend_registry=create_test_container_backend_registry(),
        provider_factory=TestAgentProviderFactory(),
    )
    async with sessions() as db:
        gateway_host, _coordinator = await gateway._components_for(db)
    parent = await gateway_host.create_runtime(
        role=RuntimeRole.PARENT,
        project_id=project_id,
        session_id="finalizer-session",
        agent_id="finalizer-parent",
        generation=1,
        grant=_grant(project_id),
    )
    child = await gateway_host.create_runtime(
        role=RuntimeRole.CHILD,
        project_id=project_id,
        session_id="finalizer-session",
        agent_id="finalizer-child",
        generation=1,
        grant=_grant(project_id),
        parent=parent,
    )
    await gateway_host.transition(parent, RuntimeState.RUNNING, reason="test_started")
    await gateway_host.transition(child, RuntimeState.RUNNING, reason="test_started")
    forwarder = await gateway._ensure_change_outbox_forwarder(
        project_path=str(tmp_path),
        project_id=project_id,
        facade=LoggingFacade(sinks=[]),
        trace_id="finalizer-trace",
    )
    destroy_started = asyncio.Event()
    destroy_release = asyncio.Event()
    original_destroy = map_host.destroy

    async def blocked_destroy(handle):
        destroy_started.set()
        await destroy_release.wait()
        return await original_destroy(handle)

    map_host.destroy = blocked_destroy  # type: ignore[method-assign]

    agent = await registry.wake(project_id, tmp_path)
    try:
        await asyncio.wait_for(removed.wait(), timeout=1)
        await asyncio.wait_for(destroy_started.wait(), timeout=1)
        app = await create_test_app(
            monkeypatch,
            tmp_path,
            session_factory=sessions,
            runtime_lifecycle=RuntimeSessionLifecycle(sessions),
            project_runtime_registry=registry,
            agent_gateway=gateway,
        )

        async def run_lifespan() -> None:
            async with app.router.lifespan_context(app):
                pass

        shutdown = asyncio.create_task(run_lifespan())
        await asyncio.sleep(0)
        assert not shutdown.done()
        destroy_release.set()
        await asyncio.wait_for(shutdown, timeout=1)
        assert agent.runtime_handle is not None
        assert agent.runtime_handle.state.value == "DESTROYED"
        assert registry.active_count == 0
        assert map_host.active_handles() == ()
        assert gateway_host.active_handles() == ()
        assert parent.state is RuntimeState.DESTROYED
        assert child.state is RuntimeState.DESTROYED
        assert forwarder.task.done()
        with pytest.raises(ProjectRuntimeShutdownError):
            await registry.wake("late-project", tmp_path)
    finally:
        destroy_release.set()
        await registry.stop_all()


@pytest.mark.asyncio
async def test_shutdown_timeout_finishes_real_runtime_cleanup_and_logs_forced(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = "project-forced-shutdown"
    (tmp_path / "a.py").write_text("A = 1\n", encoding="utf-8")
    ProjectPlanStore(tmp_path, project_id=project_id).initialize(scan_if_created=False)
    await _enqueue(tmp_path, project_id, "forced-message")
    _engine, sessions = runtime_db
    map_host = AgentRuntimeHost(sessions)
    registry = ProjectRuntimeRegistry(runtime_host=map_host)
    gateway = AgentGateway(
        registry,
        container_backend_registry=create_test_container_backend_registry(),
        provider_factory=TestAgentProviderFactory(),
    )
    async with sessions() as db:
        gateway_host, _coordinator = await gateway._components_for(db)
    parent = await gateway_host.create_runtime(
        role=RuntimeRole.PARENT,
        project_id=project_id,
        session_id="forced-session",
        agent_id="forced-parent",
        generation=1,
        grant=_grant(project_id),
    )
    child = await gateway_host.create_runtime(
        role=RuntimeRole.CHILD,
        project_id=project_id,
        session_id="forced-session",
        agent_id="forced-child",
        generation=1,
        grant=_grant(project_id),
        parent=parent,
    )
    await gateway_host.transition(parent, RuntimeState.RUNNING, reason="test_started")
    await gateway_host.transition(child, RuntimeState.RUNNING, reason="test_started")
    forwarder = await gateway._ensure_change_outbox_forwarder(
        project_path=str(tmp_path),
        project_id=project_id,
        facade=LoggingFacade(sinks=[]),
        trace_id="forced-trace",
    )
    destroy_started = asyncio.Event()
    destroy_release = asyncio.Event()
    original_destroy = map_host.destroy

    async def blocked_destroy(handle):
        destroy_started.set()
        await destroy_release.wait()
        return await original_destroy(handle)

    map_host.destroy = blocked_destroy  # type: ignore[method-assign]
    agent = await registry.wake(project_id, tmp_path)
    await asyncio.wait_for(destroy_started.wait(), timeout=1)
    sink = _CaptureSink()
    monkeypatch.setattr(
        logging_facade_module,
        "_global_facade",
        LoggingFacade(sinks=[sink]),
    )
    app = await create_test_app(
        monkeypatch,
        tmp_path,
        session_factory=sessions,
        runtime_lifecycle=RuntimeSessionLifecycle(sessions),
        project_runtime_registry=registry,
        agent_gateway=gateway,
        runtime_shutdown_timeout=0.01,
    )

    async def run_lifespan() -> None:
        async with app.router.lifespan_context(app):
            pass

    shutdown = asyncio.create_task(run_lifespan())
    try:
        await asyncio.wait_for(sink.forced.wait(), timeout=1)
        assert not shutdown.done()
        destroy_release.set()
        await asyncio.wait_for(shutdown, timeout=1)
    finally:
        destroy_release.set()
        if not shutdown.done():
            await shutdown

    assert agent.runtime_handle is not None
    assert agent.runtime_handle.state.value == "DESTROYED"
    assert registry.active_count == 0
    assert map_host.active_handles() == ()
    assert gateway_host.active_handles() == ()
    assert parent.state is RuntimeState.DESTROYED
    assert child.state is RuntimeState.DESTROYED
    assert forwarder.task.done()
    assert [
        event.action
        for event in sink.events
        if event.action.startswith("app.runtime_shutdown_")
    ] == [
        "app.runtime_shutdown_started",
        "app.runtime_shutdown_forced",
        "app.runtime_shutdown_completed",
    ]
    with pytest.raises(ProjectRuntimeShutdownError):
        await registry.wake("late-project", tmp_path)
    with closing(sqlite3.connect(tmp_path / ".bridle" / "mail.db")) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM mail_messages WHERE status = 'leased'"
        ).fetchone()[0] == 0


@pytest.mark.asyncio
async def test_shutdown_is_idempotent_and_preserves_persisted_history(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = "project-history"
    store = ProjectPlanStore(tmp_path, project_id=project_id)
    store.initialize(scan_if_created=False)
    outbox = ChangeOutbox(tmp_path, project_id=project_id)
    intent = AtomicPatchCommitter(outbox).commit(
        "history.py",
        change_type="add",
        new_text="history = True\n",
        correlation=ChangeCorrelation("history-trace", project_id, "history-parent", 1),
    ).intent
    assert intent is not None
    with closing(sqlite3.connect(store.database_path)) as connection:
        connection.execute(
            "INSERT INTO map_applied_messages(message_id) VALUES (?)",
            (intent.message_id,),
        )
        connection.commit()
    mailbox = PersistentMailbox(
        tmp_path / ".bridle" / "mail.db",
        project_id=project_id,
        consumer_id="history",
    )
    assert outbox.publish_ready(mailbox)[0].status == "delivered"
    target = AgentAddress(project_id, "map-runtime", 1)
    claimed = mailbox.claim(target)
    assert claimed.status == "claimed"
    assert mailbox.ack(
        intent.message_id,
        claimed.lease_token,
        target=target,
    ).status == "acked"
    await mailbox.close()
    _engine, sessions = runtime_db
    async with sessions() as db:
        db.add(ProjectRecord(id=project_id, path=str(tmp_path), name="history"))
        db.add(
            ProjectSessionRecord(
                id="history-session",
                project_id=project_id,
                project_path_snapshot=str(tmp_path),
                title="history-title",
                role="planning",
                status="closed",
            )
        )
        db.add(
            ProjectMessageRecord(
                id="history-message",
                session_id="history-session",
                role="user",
                content="memory-sentinel",
                tool_calls=[{"name": "remember", "arguments": {"key": "value"}}],
                tool_result={"remembered": True},
            )
        )
        db.add(
            AgentRuntimeRecord(
                id="history-runtime",
                runtime_type="parent",
                owner_type="project",
                owner_id=project_id,
                project_id=project_id,
                agent_id="history-parent",
                generation=1,
                status="INTERRUPTED",
            )
        )
        await db.commit()

    async def application_snapshot() -> dict[str, list[dict]]:
        snapshot: dict[str, list[dict]] = {}
        async with sessions() as db:
            for model in (
                ProjectSessionRecord,
                ProjectMessageRecord,
                AgentRuntimeRecord,
            ):
                rows = (
                    await db.execute(select(model.__table__).order_by(model.__table__.c.id))
                ).mappings().all()
                snapshot[model.__tablename__] = [dict(row) for row in rows]
        return snapshot

    def project_snapshot() -> dict[str, list[tuple]]:
        snapshot: dict[str, list[tuple]] = {}
        for database_name, table_name in (
            ("plan.db", "map_applied_messages"),
            ("change_outbox.db", "change_intents"),
            ("mail.db", "mail_messages"),
        ):
            with closing(
                sqlite3.connect(tmp_path / ".bridle" / database_name)
            ) as connection:
                snapshot[table_name] = connection.execute(
                    f"SELECT * FROM {table_name} ORDER BY 1"
                ).fetchall()
        return snapshot

    original_application = await application_snapshot()
    original_project = project_snapshot()
    first_registry = ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions))
    first_app = await create_test_app(
        monkeypatch,
        tmp_path,
        session_factory=sessions,
        runtime_lifecycle=RuntimeSessionLifecycle(sessions),
        project_runtime_registry=first_registry,
    )
    async with first_app.router.lifespan_context(first_app):
        pass
    await first_registry.stop_all()
    first_application = await application_snapshot()
    first_project = project_snapshot()
    assert first_application == original_application
    assert first_project == original_project

    second_registry = ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions))
    second_app = await create_test_app(
        monkeypatch,
        tmp_path,
        session_factory=sessions,
        runtime_lifecycle=RuntimeSessionLifecycle(sessions),
        project_runtime_registry=second_registry,
    )
    async with second_app.router.lifespan_context(second_app):
        pass
    await second_registry.stop_all()
    await second_registry.stop_all()

    assert await application_snapshot() == first_application
    assert project_snapshot() == first_project
    assert first_application["project_messages"][0]["content"] == "memory-sentinel"
    assert first_project["change_intents"]
    assert first_project["mail_messages"]
    assert first_project["map_applied_messages"]


@pytest.mark.asyncio
async def test_runtime_lifecycle_logs_are_correlated_and_redacted(
    tmp_path: Path,
    runtime_db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy_root = tmp_path / "log-healthy"
    corrupt_root = tmp_path / "log-corrupt-secret-sentinel"
    healthy_root.mkdir()
    corrupt_root.mkdir()
    ProjectPlanStore(healthy_root, project_id="log-healthy").initialize(
        scan_if_created=False
    )
    (healthy_root / "a.py").write_text("A = 1\n", encoding="utf-8")
    await _enqueue(
        healthy_root,
        "log-healthy",
        "log-correlation-message",
        payload={
            "path": "a.py",
            "metadata": {
                "source": "nested-source-sentinel",
                "diff": "nested-diff-sentinel",
                "prompt": "nested-prompt-sentinel",
            },
        },
    )
    ProjectPlanStore(corrupt_root, project_id="log-corrupt").initialize(
        scan_if_created=False
    )
    ChangeOutbox(healthy_root, project_id="log-healthy")
    healthy_mail = PersistentMailbox(
        healthy_root / ".bridle" / "mail.db",
        project_id="log-healthy",
        consumer_id="log-init",
    )
    await healthy_mail.close()
    (corrupt_root / ".bridle" / "plan.db").write_bytes(b"not-sqlite")
    _engine, sessions = runtime_db
    async with sessions() as db:
        db.add_all(
            [
                ProjectRecord(id="log-healthy", path=str(healthy_root), name="healthy"),
                ProjectRecord(id="log-corrupt", path=str(corrupt_root), name="corrupt"),
            ]
        )
        await db.commit()
    sink = _CaptureSink()
    monkeypatch.setattr(
        logging_facade_module,
        "_global_facade",
        LoggingFacade(sinks=[sink]),
    )
    registry = ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions))
    app = await create_test_app(
        monkeypatch,
        tmp_path,
        session_factory=sessions,
        runtime_lifecycle=RuntimeSessionLifecycle(sessions),
        project_runtime_registry=registry,
        runtime_shutdown_timeout=0,
    )

    with pytest.raises(ProjectRuntimeShutdownError) as captured:
        async with app.router.lifespan_context(app):
            pass

    assert any(
        failure.project_id == "map-scan-jobs"
        and failure.error_code == "map_scan_job_shutdown_timeout"
        and failure.error_type == "TimeoutError"
        for failure in captured.value.failures
    )

    actions = {event.action for event in sink.events}
    assert {
        "app.runtime_recovery_started",
        "app.runtime_recovery_completed",
        "app.runtime_project_recovered",
        "app.runtime_project_degraded",
        "app.runtime_shutdown_started",
        "app.runtime_shutdown_forced",
        "app.runtime_shutdown_completed",
    } <= actions
    project_events = [
        event
        for event in sink.events
        if event.action in {
            "app.runtime_project_recovered",
            "app.runtime_project_degraded",
        }
    ]
    assert {event.project_id for event in project_events} == {
        "log-healthy",
        "log-corrupt",
    }
    forbidden = {"path", "payload", "source", "diff", "prompt"}

    def assert_detail_redacted(value: object) -> None:
        if isinstance(value, dict):
            assert forbidden.isdisjoint(value)
            for nested in value.values():
                assert_detail_redacted(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                assert_detail_redacted(nested)
        elif isinstance(value, str):
            assert "nested-source-sentinel" not in value
            assert "nested-diff-sentinel" not in value
            assert "nested-prompt-sentinel" not in value

    for event in sink.events:
        assert_detail_redacted(event.detail)
    serialized = json.dumps(
        [asdict(event) for event in sink.events],
        ensure_ascii=False,
        sort_keys=True,
    )
    assert "log-corrupt-secret-sentinel" not in serialized
    assert "nested-source-sentinel" not in serialized
    assert "nested-diff-sentinel" not in serialized
    assert "nested-prompt-sentinel" not in serialized
    for forbidden_value in ("source =", "diff --git", "full prompt"):
        assert forbidden_value not in serialized
    boundary_events = [event for event in sink.events if event.message_id is not None]
    assert boundary_events
    for event in boundary_events:
        assert event.trace_id
        assert event.project_id
        assert event.agent_id
        assert event.generation is not None
