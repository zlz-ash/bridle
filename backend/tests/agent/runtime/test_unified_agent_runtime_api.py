import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
from collections.abc import AsyncGenerator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import bridle.agent.container.backend as container_backend_module
import bridle.agent.container.candidate_service as candidate_service_module
import bridle.agent.runtime.gateway as gateway_module
import bridle.features.project_map.store as project_map_store_module
import bridle.logging.facade as logging_facade_module
import bridle.observability.facade as observability_facade_module
from bridle.agent.container.boundary import compute_boundary_fingerprint
from bridle.agent.container.candidate_path_guard import existing_candidate_root
from bridle.agent.container.candidate_service import CandidateExecutionService
from bridle.agent.container.image_identity import require_immutable_image_reference
from bridle.agent.context.template import ContextTemplateBuilder
from bridle.agent.providers.agent_provider import AgentProviderFactory
from bridle.agent.providers.deepseek_agent_provider import (
    DeepSeekAgentProvider,
)
from bridle.agent.runtime.host import AgentRuntimeHost
from bridle.agent.runtime.mailbox import MailboxResult
from bridle.agent.runtime.modification_workflow import (
    ModificationEvent,
    ModificationState,
    ModificationWorkflow,
)
from bridle.agent.runtime.schemas import (
    AgentProposalSchema,
    ExecutingProposalSchema,
    MappingProposalSchema,
    PlanningProposalSchema,
    SidecarProposalSchema,
)
from bridle.agent.tools.registry import AgentToolRegistry
from bridle.api.errors import ConflictError
from bridle.database import configure_sqlite_engine
from bridle.features.project_map.patch_schemas import PlanPatchSchema
from bridle.features.project_map.store import ProjectPlanStore
from bridle.features.sessions.service import ProjectSessionService
from bridle.logging.facade import LoggingFacade
from bridle.logging.schema import LogEvent
from bridle.models.agent_runtime import (
    AgentRuntimeRecord,
    RuntimeChildAttemptReceiptRecord,
    RuntimeInputDeliveryRecord,
    RuntimeInputResultRecord,
)
from bridle.models.base import Base
from tests.helpers.app_factory import TEST_AGENT_IMAGE_DIGEST, create_test_app
from tests.helpers.gateway import (
    gateway_for_client,
    install_container_runner_for_client,
    restart_gateway_for_client,
    submit_turn_and_wait,
)
from tests.helpers.verification_fixtures import (
    PassingStructuredRunner,
    advance_to_implementing,
    freeze_contract_for_candidate_identity,
)


@pytest.fixture(autouse=True)
def _use_test_container_image_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        container_backend_module,
        "resolve_image_identity",
        require_immutable_image_reference,
    )


def _hash_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _child_attempt_bundle(store: ProjectPlanStore, node_id: str) -> dict:
    matches = [
        item
        for item in store.list_child_attempts_for_recovery()
        if item["attempt"]["node_id"] == node_id
    ]
    assert len(matches) == 1, matches
    return matches[0]


async def _finalized_attempt_receipts(
    db,
    *attempt_ids: str,
) -> dict[str, RuntimeChildAttemptReceiptRecord]:
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    async with sessions() as read_db:
        records = (
            await read_db.execute(
                select(RuntimeChildAttemptReceiptRecord).where(
                    RuntimeChildAttemptReceiptRecord.attempt_id.in_(attempt_ids)
                )
            )
        ).scalars().all()
    return {record.attempt_id: record for record in records}


@pytest_asyncio.fixture
async def recovery_client(
    recovery_db_path: Path,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[
    tuple[
        AsyncClient,
        AsyncSession,
        async_sessionmaker[AsyncSession],
    ],
    None,
]:
    """Use one D-drive SQLite database across real gateway restarts."""
    engine = configure_sqlite_engine(
        create_async_engine(
            f"sqlite+aiosqlite:///{recovery_db_path.as_posix()}",
            echo=False,
        )
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    app = await create_test_app(
        monkeypatch,
        test_workspace,
        session_factory=sessions,
    )
    transport = ASGITransport(app=app)
    try:
        async with (
            sessions() as db,
            app.router.lifespan_context(app),
            AsyncClient(transport=transport, base_url="http://test") as client,
        ):
            yield client, db, sessions
    finally:
        await engine.dispose()


async def _execute_tool(
    registry: AgentToolRegistry,
    tool_name: str,
    arguments: dict,
    *,
    tool_call_id: str,
) -> dict:
    result = await registry.execute(
        tool_name,
        arguments,
        tool_call_id=tool_call_id,
    )
    if result.get("status") != "completed":
        raise AssertionError(result)
    return result


async def _open_ready_project(client, root: Path) -> dict:
    response = await client.post("/api/v1/projects/open", json={"path": str(root)})
    assert response.status_code == 200, response.text
    project = response.json()
    store = ProjectPlanStore(root, project_id=project["id"])
    store.rescan()
    store.run_semantic_scan()
    assert store.readiness()["scan_status"] == "ready"
    return project


def _materialize_execution_node(
    store: ProjectPlanStore,
    node_id: str,
) -> dict:
    snapshot = store.module_execution_snapshot(node_id)
    workflow = ModificationWorkflow(store)
    contract = freeze_contract_for_candidate_identity(
        workflow,
        node_id,
        project_root=store.project_root,
        test_commands=list(snapshot["test_commands"]),
        test_paths=[item["path"] for item in snapshot["test_entities"]],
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
    execution_spec = store.get_node(node_id)["execution_spec"]
    assert execution_spec is not None
    return execution_spec


async def _open_execution_ready_session(
    client,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    before_freeze=None,
) -> tuple[dict, dict, ProjectPlanStore]:
    source = root / "src" / "atomic.py"
    source.parent.mkdir(parents=True)
    source.write_text("VALUE = 1\n", encoding="utf-8")
    test_file = root / "tests" / "test_atomic.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_atomic():\n    assert True\n", encoding="utf-8")
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Execution boundary"},
        )
    ).json()

    class _PlanningProvider:
        name = "execution-boundary-planner"

        def __init__(self, registry: AgentToolRegistry) -> None:
            self._registry = registry

        async def generate(self, context):
            assert context.role == "planning"
            await _execute_tool(
                self._registry,
                "patch_plan_nodes",
                {
                    "add_nodes": [
                        {
                            "id": "atomic-node",
                            "title": "Atomic node",
                            "goal": "Exercise the frozen candidate boundary",
                            "node_type": "code_change",
                            "module_id": "atomic-module",
                            "files": ["src/atomic.py"],
                            "tests": ["pytest tests/test_atomic.py -q"],
                        }
                    ]
                },
                tool_call_id="execution-boundary-plan",
            )
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="execution boundary planned",
                orchestration_summary="execution boundary planned",
            )

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        lambda _context=None, **kwargs: _PlanningProvider(kwargs["tool_registry"]),
    )
    planned = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "plan execution boundary"},
    )
    assert planned.status_code == 201, planned.text
    store = ProjectPlanStore(root, project_id=project["id"])
    assert store.get_node("atomic-node").get("execution_spec") is None
    planning_map_seq = store.latest_change_seq()
    store.patch(
        PlanPatchSchema.model_validate(
            {
                "add_nodes": [
                    {
                        "id": "unrelated-node",
                        "title": "Unrelated",
                        "goal": "Advance the map after planning",
                        "node_type": "research",
                    }
                ]
            }
        )
    )
    assert store.latest_change_seq() > planning_map_seq
    snapshot = store.module_execution_snapshot("atomic-node")
    workflow = ModificationWorkflow(store)
    if before_freeze is not None:
        before_freeze(store, snapshot)
    contract = freeze_contract_for_candidate_identity(
        workflow,
        "atomic-node",
        project_root=root,
        test_commands=list(snapshot["test_commands"]),
        test_paths=[item["path"] for item in snapshot["test_entities"]],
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
    materialized = store.get_node("atomic-node")["execution_spec"]
    assert materialized["base_map_seq"] == contract.map_seq
    advance_to_implementing(workflow, "atomic-node", contract)
    changed = await client.post(
        f"/api/v1/sessions/{session['id']}/role",
        json={"role": "executing", "actor": "user", "confirmed": True},
    )
    assert changed.status_code == 200, changed.text
    return project, session, store


@pytest.mark.asyncio
async def test_contract_freeze_never_exposes_partial_execution_spec(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_prepare = CandidateExecutionService.prepare_from_snapshot
    original_record_change = ProjectPlanStore._record_change
    failed_store: dict[str, ProjectPlanStore] = {}

    def install_failure(store: ProjectPlanStore, _snapshot: dict) -> None:
        failed_store["store"] = store

        def fail_prepare(*_args, **_kwargs):
            raise ValueError("candidate_preparation_failed")

        monkeypatch.setattr(
            CandidateExecutionService,
            "prepare_from_snapshot",
            fail_prepare,
        )

    failed_root = test_workspace / "atomic-freeze-failure"
    failed_root.mkdir()
    with pytest.raises(ConflictError):
        await _open_execution_ready_session(
            client,
            failed_root,
            monkeypatch,
            before_freeze=install_failure,
        )

    failed = failed_store["store"]
    assert failed.get_active_test_contract("atomic-node") is None
    failed_node = failed.get_node("atomic-node")
    assert failed_node.get("execution_spec") is None
    assert failed_node.get("execution_spec_status") is None

    monkeypatch.setattr(
        CandidateExecutionService,
        "prepare_from_snapshot",
        original_prepare,
    )
    observed_visibility: list[tuple[bool, bool]] = []
    dispatch_blocked: list[bool] = []
    dispatch_results: list[dict] = []
    dispatch_errors: list[Exception] = []
    dispatch_workers: list[threading.Thread] = []
    dispatch_started = threading.Event()
    dispatch_finished = threading.Event()
    prepared_candidate_id: dict[str, str] = {}

    def install_visibility_probe(store: ProjectPlanStore, _snapshot: dict) -> None:
        def prepare_with_capture(service, snapshot, *args, **kwargs):
            setup = original_prepare(service, snapshot, *args, **kwargs)
            prepared_candidate_id["value"] = setup.candidate_id
            return setup

        def record_change_with_probe(
            connection,
            entity_type: str,
            entity_id: str,
            operation: str,
            payload: dict | None = None,
        ) -> None:
            original_record_change(
                connection,
                entity_type,
                entity_id,
                operation,
                payload,
            )
            if entity_type != "test_contract" or operation != "freeze":
                return
            observer = ProjectPlanStore(
                store.project_root,
                project_id=store.project_id,
            )
            observed_visibility.append((
                observer.get_active_test_contract("atomic-node") is None,
                observer.get_node("atomic-node").get("execution_spec_status") is None,
            ))

            def attempt_dispatch() -> None:
                dispatch_started.set()
                try:
                    dispatch_results.append(
                        observer.dispatch_child_agent(
                            "atomic-node",
                            target_role="executing",
                            parent_turn_id="atomic-freeze-observer-turn",
                            owner_session_id="atomic-freeze-observer-session",
                            dispatch_parameters={
                                "candidate_id": prepared_candidate_id["value"],
                            },
                        )
                    )
                except Exception as exc:
                    dispatch_errors.append(exc)
                finally:
                    dispatch_finished.set()

            worker = threading.Thread(target=attempt_dispatch)
            dispatch_workers.append(worker)
            worker.start()
            assert dispatch_started.wait(timeout=5)
            dispatch_blocked.append(not dispatch_finished.wait(timeout=0.2))

        monkeypatch.setattr(
            CandidateExecutionService,
            "prepare_from_snapshot",
            prepare_with_capture,
        )
        monkeypatch.setattr(
            ProjectPlanStore,
            "_record_change",
            staticmethod(record_change_with_probe),
        )

    success_root = test_workspace / "atomic-freeze-success"
    success_root.mkdir()
    _project, _session, success = await _open_execution_ready_session(
        client,
        success_root,
        monkeypatch,
        before_freeze=install_visibility_probe,
    )

    assert dispatch_finished.wait(timeout=5)
    for worker in dispatch_workers:
        worker.join(timeout=5)
        assert not worker.is_alive()
    assert observed_visibility == [(True, True)]
    assert dispatch_blocked == [True]
    assert dispatch_errors == []
    assert len(dispatch_results) == 1
    assert success.get_active_test_contract("atomic-node") is not None
    assert success.get_node("atomic-node")["execution_spec_status"] == "ready"


@pytest.mark.asyncio
async def test_same_contract_replay_preserves_materialized_candidate(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = test_workspace / "idempotent-contract-replay"
    root.mkdir()
    _project, _session, store = await _open_execution_ready_session(
        client,
        root,
        monkeypatch,
    )
    before_spec = store.get_node("atomic-node")["execution_spec"]
    active = store.get_active_test_contract("atomic-node")
    assert active is not None
    candidate = existing_candidate_root(
        root,
        str(before_spec["module_id"]),
        str(before_spec["candidate_id"]),
    )
    child_change = candidate / "project" / "src" / "atomic.py"
    child_change.write_text("VALUE = 2\n", encoding="utf-8")
    child_output = candidate / "output" / "child-progress.txt"
    child_output.write_text("in progress\n", encoding="utf-8")

    def reject_rebuild(*_args, **_kwargs):
        raise AssertionError("same contract replay rebuilt its candidate")

    monkeypatch.setattr(
        CandidateExecutionService,
        "prepare_from_snapshot",
        reject_rebuild,
    )
    replay = ModificationWorkflow(store).freeze_test_contract(
        "atomic-node",
        contract_version=str(active["contract_version"]),
        snapshot=dict(active["snapshot"]),
    )

    assert replay["applied"] is False
    assert replay["materialized_execution_node_ids"] == []
    assert store.get_node("atomic-node")["execution_spec"] == before_spec
    assert child_change.read_text(encoding="utf-8") == "VALUE = 2\n"
    assert child_output.read_text(encoding="utf-8") == "in progress\n"


def test_concurrent_first_contract_freeze_materializes_candidate_once(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = test_workspace / "concurrent-contract-freeze"
    root.mkdir()
    source = root / "src" / "atomic.py"
    source.parent.mkdir(parents=True)
    source.write_text("VALUE = 1\n", encoding="utf-8")
    test_file = root / "tests" / "test_atomic.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_atomic():\n    assert True\n", encoding="utf-8")
    store = ProjectPlanStore(root, project_id="concurrent-contract-freeze")
    store.initialize()
    store.patch(
        PlanPatchSchema.model_validate(
            {
                "add_nodes": [
                    {
                        "id": "atomic-node",
                        "title": "Atomic node",
                        "goal": "Freeze one candidate under concurrency",
                        "node_type": "code_change",
                        "module_id": "atomic-module",
                        "files": ["src/atomic.py"],
                        "tests": ["pytest tests/test_atomic.py -q"],
                    }
                ]
            }
        )
    )
    store.rescan()
    snapshot = store.module_execution_snapshot("atomic-node")
    map_seq = store.latest_change_seq()
    boundary_fingerprint = compute_boundary_fingerprint(
        module_id=str(snapshot["module_id"]),
        implementation_entities=list(snapshot["implementation_entities"]),
        test_entities=list(snapshot["test_entities"]),
        interfaces=list(snapshot.get("interfaces") or []),
        readonly_files=[],
        test_dir=snapshot.get("test_dir"),
    )
    ModificationWorkflow(store).apply(
        "atomic-node",
        event=ModificationEvent.START,
        event_id="setup:atomic-node:start",
    )

    original_prepare = CandidateExecutionService.prepare_from_snapshot
    prepare_lock = threading.Lock()
    first_prepare_started = threading.Event()
    second_prepare_started = threading.Event()
    release_prepare = threading.Event()
    prepare_calls = 0

    def counted_prepare(service, candidate_snapshot, *args, **kwargs):
        nonlocal prepare_calls
        with prepare_lock:
            prepare_calls += 1
            if prepare_calls == 1:
                first_prepare_started.set()
            else:
                second_prepare_started.set()
        assert release_prepare.wait(timeout=5)
        return original_prepare(service, candidate_snapshot, *args, **kwargs)

    monkeypatch.setattr(
        CandidateExecutionService,
        "prepare_from_snapshot",
        counted_prepare,
    )
    start = threading.Barrier(2)
    results: list[object] = []
    failures: list[BaseException] = []

    def freeze_once() -> None:
        try:
            reopened = ProjectPlanStore.open_existing(root)
            start.wait(timeout=5)
            results.append(
                freeze_contract_for_candidate_identity(
                    ModificationWorkflow(reopened),
                    "atomic-node",
                    project_root=root,
                    test_commands=list(snapshot["test_commands"]),
                    test_paths=[item["path"] for item in snapshot["test_entities"]],
                    map_seq=map_seq,
                    boundary_fingerprint=boundary_fingerprint,
                    image_version=TEST_AGENT_IMAGE_DIGEST,
                )
            )
        except BaseException as exc:  # pragma: no cover - asserted in parent thread
            failures.append(exc)

    workers = [threading.Thread(target=freeze_once) for _index in range(2)]
    for worker in workers:
        worker.start()
    assert first_prepare_started.wait(timeout=5)
    second_prepare_started.wait(timeout=0.5)
    release_prepare.set()
    for worker in workers:
        worker.join(timeout=10)

    assert not failures
    assert all(not worker.is_alive() for worker in workers)
    assert len(results) == 2
    assert prepare_calls == 1
    contract_versions = {result.contract_version for result in results}
    assert len(contract_versions) == 1
    assert store.get_test_contract("atomic-node", contract_versions.pop()) is not None


@pytest.mark.asyncio
async def test_execution_spec_lifecycle_logs_are_complete_and_redacted(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="bridle")
    sink = _EventSink()
    facade = LoggingFacade(sinks=[sink])
    monkeypatch.setattr(
        project_map_store_module,
        "get_logging_facade",
        lambda: facade,
    )
    monkeypatch.setattr(
        candidate_service_module,
        "get_logging_facade",
        lambda: facade,
    )
    monkeypatch.setattr(gateway_module, "get_logging_facade", lambda: facade)
    root = test_workspace / "execution-spec-log-contract"
    root.mkdir()
    _project, session, _store = await _open_execution_ready_session(
        client,
        root,
        monkeypatch,
    )

    class _BlockedExecutingProvider:
        name = "execution-spec-log-provider"

        async def generate(self, context):
            assert context.role == "executing"
            return ExecutingProposalSchema(
                role="executing",
                terminal_status="blocked",
                reason="log contract probe",
                summary="log contract probe",
            )

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        lambda *_args, **_kwargs: _BlockedExecutingProvider(),
    )
    result = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "exercise execution-spec logs", "node_id": "atomic-node"},
    )
    assert result.status_code == 201, result.text

    changed = await client.post(
        f"/api/v1/sessions/{session['id']}/role",
        json={"role": "planning", "actor": "user", "confirmed": True},
    )
    assert changed.status_code == 200, changed.text

    class _DispatchExecutingProvider:
        name = "execution-spec-child-log-provider"

        def __init__(self, registry: AgentToolRegistry) -> None:
            self._registry = registry

        async def generate(self, context):
            assert context.role == "planning"
            dispatched = await _execute_tool(
                self._registry,
                "dispatch_child_agent",
                {"node_id": "atomic-node", "target_role": "executing"},
                tool_call_id="execution-spec-log-dispatch-child",
            )
            attempt_id = str(dispatched["attempt_id"])
            for delivery_attempt in range(1, 4):
                awaited = await self._registry.execute(
                    "await_child_result",
                    {"attempt_id": attempt_id},
                    tool_call_id=(
                        "execution-spec-log-await-child-"
                        f"{delivery_attempt}"
                    ),
                )
                if str(awaited.get("attempt_id", "")) == attempt_id:
                    break
                if not awaited.get("retryable") or delivery_attempt == 3:
                    raise RuntimeError(
                        str(awaited.get("error_code") or "child_result_delivery_failed")
                    )
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="execution child log probe completed",
                orchestration_summary="execution child log probe completed",
                child_attempt_ids=[attempt_id],
            )

    def create_provider(context=None, **kwargs):
        assert context is not None
        if context.role == "planning":
            return _DispatchExecutingProvider(kwargs["tool_registry"])
        return _BlockedExecutingProvider()

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    child_result = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "dispatch execution child for log coverage"},
    )
    assert child_result.status_code == 201, child_result.text

    lifecycle = [
        event for event in sink.events
        if event.action in {
            "candidate_execution_spec.materialize",
            "candidate_execution_spec.load",
            "candidate_execution_spec.reused",
        } and event.status == "completed"
    ]
    actions = [event.action for event in lifecycle]
    assert "candidate_execution_spec.materialize" in actions
    assert "candidate_execution_spec.load" in actions
    assert actions.count("candidate_execution_spec.reused") >= 2
    reused = [
        event for event in lifecycle
        if event.action == "candidate_execution_spec.reused"
    ]
    assert any("attempt_id" not in event.detail for event in reused)
    assert any("attempt_id" in event.detail for event in reused)
    for event in lifecycle:
        payload = event.to_dict()
        assert payload.get("node_id") or event.detail.get("node_id")
        for field in (
            "candidate_id",
            "boundary_fingerprint",
            "image_digest",
            "result",
        ):
            assert event.detail.get(field)
        assert event.duration_ms is not None and event.duration_ms >= 0
    serialized = json.dumps(
        [event.to_dict() for event in lifecycle],
        ensure_ascii=False,
        default=str,
    )
    assert "VALUE = 1" not in serialized
    assert str(root.resolve()) not in serialized
    assert "candidate_workspace_ref" not in serialized

    workspace_events = [
        {
            "action": getattr(record, "action", None),
            "status": getattr(record, "status", None),
            "detail": getattr(record, "detail", None),
        }
        for record in caplog.records
        if record.getMessage() == "candidate_workspace_built"
    ]
    assert workspace_events
    workspace_serialized = json.dumps(
        workspace_events,
        ensure_ascii=False,
        default=str,
    )
    assert str(root.resolve()) not in workspace_serialized
    for event in workspace_events:
        detail = event["detail"]
        assert isinstance(detail, dict)
        assert "root" not in detail
        assert not any(
            isinstance(value, str) and Path(value).is_absolute()
            for value in detail.values()
        )


@pytest.mark.asyncio
async def test_executing_dispatch_requires_pre_materialized_node_execution_spec(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = test_workspace / "pre-materialized-execution-spec"
    root.mkdir()
    _project, session, store = await _open_execution_ready_session(
        client,
        root,
        monkeypatch,
    )

    node = store.get_node("atomic-node")
    execution_spec = node.get("execution_spec")
    assert isinstance(execution_spec, dict)
    assert {
        "candidate_id",
        "candidate_workspace_ref",
        "boundary_fingerprint",
        "read_set",
        "write_set",
        "test_commands",
        "image_digest",
        "materialized_at",
        "base_map_seq",
        "module_id",
    } <= execution_spec.keys()
    assert not Path(str(execution_spec["candidate_workspace_ref"])).is_absolute()
    assert str(execution_spec["image_digest"]).startswith("sha256:")

    def fail_if_dispatch_rebuilds_candidate(*_args, **_kwargs):
        raise AssertionError("dispatch_rebuilt_pre_materialized_candidate")

    class _BlockedExecutingProvider:
        name = "pre-materialized-execution-provider"

        async def generate(self, context):
            assert context.role == "executing"
            return ExecutingProposalSchema(
                role="executing",
                terminal_status="blocked",
                reason="execution spec dispatch probe",
                summary="execution spec dispatch probe",
            )

    monkeypatch.setattr(
        CandidateExecutionService,
        "prepare_from_snapshot",
        fail_if_dispatch_rebuilds_candidate,
    )
    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        lambda *_args, **_kwargs: _BlockedExecutingProvider(),
    )
    result = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "dispatch frozen execution spec", "node_id": "atomic-node"},
    )

    assert result.status_code == 201, result.text
    attempts = [
        item
        for item in store.list_child_attempts_for_recovery()
        if item["attempt"]["node_id"] == "atomic-node"
    ]
    assert len(attempts) == 1
    assert attempts[0]["attempt"]["status"] == "blocked"
    assert attempts[0]["attempt"]["provider_request_state"] == "finished"
    assert attempts[0]["result"]["result_status"] == "blocked"
    assert (
        store.get_modification_workflow("atomic-node")["state"]
        == ModificationState.IMPLEMENTING.value
    )


@pytest.mark.asyncio
async def test_executing_redispatch_reuses_node_execution_spec_without_rebuild(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = test_workspace / "execution-spec-redispatch"
    root.mkdir()
    _project, session, store = await _open_execution_ready_session(
        client,
        root,
        monkeypatch,
    )
    before = store.get_node("atomic-node")["execution_spec"]
    frozen = json.dumps(before, ensure_ascii=False, sort_keys=True)

    def fail_if_candidate_is_rebuilt(*_args, **_kwargs):
        raise AssertionError("candidate_rebuilt_during_redispatch")

    monkeypatch.setattr(
        CandidateExecutionService,
        "prepare_from_snapshot",
        fail_if_candidate_is_rebuilt,
    )
    parameters = {"candidate_id": before["candidate_id"]}
    first = store.dispatch_child_agent(
        "atomic-node",
        target_role="executing",
        parent_turn_id="redispatch-turn",
        owner_session_id=session["id"],
        dispatch_parameters=parameters,
    )
    repeated = store.dispatch_child_agent(
        "atomic-node",
        target_role="executing",
        parent_turn_id="redispatch-turn",
        owner_session_id=session["id"],
        dispatch_parameters=parameters,
    )

    assert repeated["attempt_id"] == first["attempt_id"]
    assert repeated["generation"] == first["generation"] == 1
    assert json.dumps(
        store.get_node("atomic-node")["execution_spec"],
        ensure_ascii=False,
        sort_keys=True,
    ) == frozen
    assert len(store.list_child_attempts_for_recovery()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variant", "replacement", "expected_error_code"),
    [
        ("missing_ref", None, "candidate_rel_required"),
        ("path_escape", "../escape", "candidate_rel_invalid"),
        ("mutable_image", "bridle-agent:latest", "execution_spec_image_not_immutable"),
    ],
)
async def test_executing_dispatch_rejects_invalid_execution_spec_before_attempt(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    replacement: str | None,
    expected_error_code: str,
) -> None:
    root = test_workspace / f"execution-spec-invalid-{variant}"
    root.mkdir()
    _project, session, store = await _open_execution_ready_session(
        client,
        root,
        monkeypatch,
    )
    spec = dict(store.get_node("atomic-node")["execution_spec"])
    if variant == "missing_ref":
        spec.pop("candidate_workspace_ref")
    elif variant == "path_escape":
        spec["candidate_workspace_ref"] = replacement
    else:
        spec["image_digest"] = replacement
    with closing(sqlite3.connect(store.database_path)) as connection:
        connection.execute(
            "UPDATE plan_nodes SET payload=json_set(payload, "
            "'$.execution_spec', json(?)) WHERE id='atomic-node'",
            (json.dumps(spec, ensure_ascii=False),),
        )
        connection.commit()
        before_count = int(
            connection.execute("SELECT COUNT(*) FROM child_attempts").fetchone()[0]
        )

    with pytest.raises(ConflictError) as exc_info:
        store.dispatch_child_agent(
            "atomic-node",
            target_role="executing",
            parent_turn_id="invalid-spec-turn",
            owner_session_id=session["id"],
            dispatch_parameters={"candidate_id": spec.get("candidate_id")},
        )

    assert exc_info.value.api_error.code == expected_error_code
    with closing(sqlite3.connect(store.database_path)) as connection:
        after_count = int(
            connection.execute("SELECT COUNT(*) FROM child_attempts").fetchone()[0]
        )
    assert after_count == before_count == 0


async def _restart_gateway_for_test(client, db):
    return await restart_gateway_for_client(client, db)


class _CaptureProvider:
    """Return deterministic assistant text; context input exits into the test capture list."""

    name = "capture"

    def __init__(
        self,
        captured: list,
        registry: AgentToolRegistry,
        tool_results: list,
    ) -> None:
        self._captured = captured
        self._registry = registry
        self._tool_results = tool_results

    async def generate(self, context):
        """Capture one bounded runtime context; provider input exits as a valid proposal response."""
        self._captured.append(context)
        if len(self._captured) == 1:
            self._tool_results.append(
                await _execute_tool(
                    self._registry,
                    "read_project_map",
                    {"layer": "plan", "mode": "overview"},
                    tool_call_id="capture-read-map",
                )
            )
            self._tool_results.append(
                await _execute_tool(
                    self._registry,
                    "patch_plan_nodes",
                    {
                        "add_nodes": [
                            {
                                "id": "planned-node",
                                "title": "Planned node",
                                "goal": "Implement the planned node",
                                "node_type": "code_change",
                                "module_id": "planned-module",
                                "files": ["src/example.py"],
                                "tests": ["pytest tests/test_example.py -q"],
                            },
                            {
                                "id": "child-node",
                                "title": "Child node",
                                "goal": "Map one child task",
                                "node_type": "research",
                                "files": [],
                                "tests": [],
                            },
                        ],
                    },
                    tool_call_id="capture-patch-plan",
                )
            )
            self._tool_results.append(
                await _execute_tool(
                    self._registry,
                    "dispatch_child_agent",
                    {"node_id": "child-node", "target_role": "mapping"},
                    tool_call_id="capture-dispatch-child",
                )
            )
            child_attempt_id = str(self._tool_results[2]["attempt_id"])
            for delivery_attempt in range(1, 4):
                awaited = await self._registry.execute(
                    "await_child_result",
                    {"attempt_id": child_attempt_id},
                    tool_call_id=f"capture-await-child-{delivery_attempt}",
                )
                self._tool_results.append(awaited)
                if str(awaited.get("attempt_id", "")) == child_attempt_id:
                    break
                if not awaited.get("retryable") or delivery_attempt == 3:
                    raise RuntimeError(
                        str(
                            awaited.get("error_code")
                            or "child_result_delivery_failed"
                        )
                    )
            self._tool_results.append(
                await _execute_tool(
                    self._registry,
                    "read_project_map",
                    {"layer": "code", "mode": "overview"},
                    tool_call_id="capture-read-code-map",
                )
            )
            self._tool_results.append(
                await _execute_tool(
                    self._registry,
                    "read_project_map",
                    {"layer": "semantic", "mode": "overview"},
                    tool_call_id="capture-read-semantic-map",
                )
            )
        else:
            candidate_root = Path(
                context.tool_capabilities["sandbox"]["workspace_root"]
            )
            (candidate_root / "src" / "example.py").write_text(
                "VALUE = 1\n",
                encoding="utf-8",
            )
        if context.role == "planning":
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary=f"reply-{len(self._captured)}",
                orchestration_summary="plan nodes and one mapping child dispatched",
                child_attempt_ids=[self._tool_results[2]["attempt_id"]],
            )
        assert context.role == "executing"
        return ExecutingProposalSchema(
            role="executing",
            terminal_status="completed",
            reason="",
            summary=f"reply-{len(self._captured)}",
            tests_to_run=list(context.tests),
        )


class _RenderedContextProvider:
    """Capture the exact template messages a real model provider would receive."""

    name = "rendered-capture"

    def __init__(
        self,
        captured: list[dict],
        proposal: AgentProposalSchema | None = None,
        *,
        registry: AgentToolRegistry | None = None,
    ) -> None:
        self._captured = captured
        self._proposal = proposal
        self._registry = registry

    async def generate(self, context):
        child_results = list(context.tool_capabilities.get("child_agent_results", []))
        builder = ContextTemplateBuilder(
            context,
            tool_context=(
                []
                if self._registry is None
                else [
                    definition.descriptor.model_dump()
                    for definition in self._registry.available_tool_definitions()
                ]
            ),
            child_agent_results=child_results,
        )
        messages = builder.build_messages()
        self._captured.append({
            "context": context,
            "messages": messages,
            "payload": json.loads(messages[1]["content"]),
        })
        if self._proposal is not None:
            return self._proposal
        return PlanningProposalSchema(
            role="planning",
            terminal_status="completed",
            reason="",
            summary=f"reply-{len(self._captured)}",
            orchestration_summary="rendered planning context captured",
        )


class _BlockingRenderedContextProvider(_RenderedContextProvider):
    def __init__(
        self,
        captured: list[dict],
        first_provider_entered: asyncio.Event,
        release_first: asyncio.Event,
    ) -> None:
        super().__init__(captured)
        self._first_provider_entered = first_provider_entered
        self._release_first = release_first

    async def generate(self, context):
        proposal = await super().generate(context)
        if len(self._captured) == 1:
            self._first_provider_entered.set()
            await self._release_first.wait()
        return proposal


class _DispatchProvider:
    """Create and dispatch real plan nodes through the Gateway's production tool handlers."""

    name = "dispatch"

    def __init__(
        self,
        registry: AgentToolRegistry,
        node_ids: tuple[str, ...],
        *,
        dispatched: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
        await_results: list[dict] | None = None,
    ) -> None:
        self._registry = registry
        self._node_ids = node_ids
        self._dispatched = dispatched
        self._release = release
        self._await_results = await_results
        self._conversation_events: list[dict] = []

    def drain_conversation_events(self) -> list[dict]:
        events = list(self._conversation_events)
        self._conversation_events.clear()
        return events

    async def generate(self, context):
        if context.role == "mapping":
            self._conversation_events = [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "mapping-read-1",
                            "type": "function",
                            "function": {
                                "name": "read_project_map",
                                "arguments": '{"layer":"semantic","mode":"overview"}',
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "content": '{"status":"completed"}',
                    "tool_result": {
                        "tool_call_id": "mapping-read-1",
                        "tool_name": "read_project_map",
                        "result": {"status": "completed"},
                    },
                },
            ]
            return MappingProposalSchema(
                role="mapping",
                terminal_status="completed",
                reason="",
                summary="mapping child completed",
            )
        assert context.role == "planning"
        await _execute_tool(
            self._registry,
            "patch_plan_nodes",
            {
                "add_nodes": [
                    {
                        "id": node_id,
                        "title": node_id,
                        "goal": f"Run {node_id}",
                        "node_type": "research",
                        "files": [],
                        "tests": [],
                    }
                    for node_id in self._node_ids
                ]
            },
            tool_call_id="dispatch-provider-patch",
        )
        attempt_ids: list[str] = []
        for node_id in self._node_ids:
            dispatched = await _execute_tool(
                self._registry,
                "dispatch_child_agent",
                {"node_id": node_id, "target_role": "mapping"},
                tool_call_id=f"dispatch-provider-{node_id}",
            )
            attempt_ids.append(str(dispatched["attempt_id"]))
        if self._dispatched is not None:
            self._dispatched.set()
        if self._release is not None:
            await self._release.wait()
        for attempt_id in attempt_ids:
            for delivery_attempt in range(1, 4):
                awaited = await self._registry.execute(
                    "await_child_result",
                    {"attempt_id": attempt_id},
                    tool_call_id=(
                        f"dispatch-provider-await-{attempt_id}-{delivery_attempt}"
                    ),
                )
                if self._await_results is not None:
                    self._await_results.append(dict(awaited))
                if str(awaited.get("attempt_id", "")) == attempt_id:
                    break
                if not awaited.get("retryable") or delivery_attempt == 3:
                    raise RuntimeError(
                        str(
                            awaited.get("error_code")
                            or "child_result_delivery_failed"
                        )
                    )
        return PlanningProposalSchema(
            role="planning",
            terminal_status="completed",
            reason="",
            summary="dispatched",
            orchestration_summary="mapping child attempts dispatched",
            child_attempt_ids=attempt_ids,
        )


class _InstructionProvider:
    name = "instruction"

    def __init__(self, instruction: str, execution_order: list[str]) -> None:
        self._instruction = instruction
        self._execution_order = execution_order

    async def generate(self, context):
        assert context.role == "planning"
        self._execution_order.append(self._instruction)
        return PlanningProposalSchema(
            role="planning",
            terminal_status="completed",
            reason="",
            summary=f"reply:{self._instruction}",
            orchestration_summary="scripted planning turn completed",
        )


class _EventSink:
    def __init__(self) -> None:
        self.events: list[LogEvent] = []

    def emit(self, event: LogEvent) -> None:
        self.events.append(event)


class _ObservedTrace:
    def __init__(
        self,
        owner: "_ObservabilitySpy",
        name: str,
        metadata: dict[str, object],
    ) -> None:
        self._owner = owner
        self.name = name
        self.metadata = metadata
        self.trace_id = str(metadata.get("trace_id") or f"spy-{name}")

    def end(
        self,
        *,
        status: str = "completed",
        error_code: str | None = None,
    ) -> None:
        self._owner.events.append(
            ("trace.end", self.name, status, error_code, dict(self.metadata))
        )


class _ObservabilitySpy:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str, str | None, dict[str, object]]] = []

    @contextmanager
    def bind_context(self, context):
        from bridle.observability.context import (
            active_observability_facade_scope,
            obs_context_scope,
        )

        with obs_context_scope(context), active_observability_facade_scope(self):
            yield

    def start_trace(self, name: str, **metadata: object) -> _ObservedTrace:
        self.events.append(("trace.start", name, "started", None, dict(metadata)))
        return _ObservedTrace(self, name, dict(metadata))

    def record_log_event(self, event: LogEvent) -> None:
        self.events.append(
            (
                "log",
                event.action,
                event.status,
                event.error_code,
                event.to_dict(),
            )
        )


class _AdmissionEventSink(_EventSink):
    def __init__(self, session_id: str) -> None:
        super().__init__()
        self._session_id = session_id
        self.admission_waiting = asyncio.Event()

    def emit(self, event: LogEvent) -> None:
        super().emit(event)
        if (
            event.action == "session_turn.admission_waiting"
            and event.session_id == self._session_id
        ):
            self.admission_waiting.set()


@pytest.mark.asyncio
async def test_gateway_context_is_incremental_complete_and_deduplicated(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = await _restart_gateway_for_test(client, db)
    monkeypatch.setattr(gateway, "_session_memory_manager", None)
    root = test_workspace / "incremental-rendered-context"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Incremental rendered context"},
        )
    ).json()
    captured: list[dict] = []

    def create_provider(context=None, **kwargs):
        assert context is not None
        registry = kwargs["tool_registry"]
        assert isinstance(registry, AgentToolRegistry)
        assert "runtime_tool_handlers" not in kwargs
        assert "test_backend" not in kwargs
        return _RenderedContextProvider(captured, registry=registry)

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    first = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "first request"},
    )
    assert first.status_code == 201, first.text

    original_list_messages = ProjectSessionService.list_messages

    async def forbidden_history(*_args, **_kwargs):
        raise AssertionError("hot path must not read full message history")

    monkeypatch.setattr(ProjectSessionService, "list_messages", forbidden_history)
    second = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "second request"},
    )
    assert second.status_code == 201, second.text

    second_payload = captured[1]["payload"]
    rendered = json.dumps(captured[1]["messages"], ensure_ascii=False)
    memory_contents = [
        str(item.get("content", ""))
        for item in second_payload["short_term_memory"]
    ]
    assert rendered.count("second request") == 1
    assert "second request" not in memory_contents
    assert "first request" in memory_contents
    assert "reply-1" in memory_contents
    assert memory_contents.index("first request") < memory_contents.index("reply-1")

    history = await original_list_messages(db, session["id"])
    assert [(item.role, item.content) for item in history] == [
        ("user", "first request"),
        ("assistant", "reply-1"),
        ("user", "second request"),
        ("assistant", "reply-2"),
    ]
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_gateway_rejects_second_active_turn_without_persisting_context(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _restart_gateway_for_test(client, db)
    root = test_workspace / "concurrent-context-order"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Concurrent context order"},
        )
    ).json()
    captured: list[dict] = []
    first_provider_entered = asyncio.Event()
    release_first = asyncio.Event()

    def create_provider(context=None, **_kwargs):
        assert context is not None
        return _BlockingRenderedContextProvider(
            captured,
            first_provider_entered,
            release_first,
        )

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    try:
        first = await client.post(
            f"/api/v1/sessions/{session['id']}/turns",
            json={"content": "concurrent-user-1", "idempotency_key": "first"},
        )
        assert first.status_code == 202, first.text
        await asyncio.wait_for(first_provider_entered.wait(), timeout=5)
        second = await client.post(
            f"/api/v1/sessions/{session['id']}/turns",
            json={"content": "concurrent-user-2", "idempotency_key": "second"},
        )
        assert second.status_code == 409, second.text
        assert second.json()["code"] == "session_turn_in_progress"
        release_first.set()
        task = gateway_for_client(client)._turn_tasks[first.json()["turn_id"]]
        await asyncio.wait_for(asyncio.shield(task), timeout=5)

        first_context = captured[0]["context"]
        assert first_context.instruction == "concurrent-user-1"
        assert all(
            message.get("content") != "concurrent-user-2"
            for message in first_context.short_term_memory
        )

        history = await ProjectSessionService.list_messages(db, session["id"])
        expected = [
            ("user", "concurrent-user-1"),
            ("assistant", "reply-1"),
        ]
        assert [(message.role, message.content) for message in history] == expected
        parent_workers = [
            worker
            for worker in gateway_for_client(client)._parent_workers.values()
            if worker.session_id == session["id"]
        ]
        assert len(parent_workers) == 1
    finally:
        await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_gateway_recovers_checkpoint_delta_after_runtime_restart(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = await _restart_gateway_for_test(client, db)

    async def optimizer(summary: str, evicted: list[dict]) -> str:
        delta = "|".join(
            f"{item.get('id')}:{item.get('content')}"
            for item in evicted
        )
        return "|".join(part for part in (summary, delta) if part)

    monkeypatch.setattr(
        gateway,
        "_session_memory_manager",
        gateway_module.SessionMemoryWindowManager(
            budget=20,
            recent_window=1,
            optimizer=optimizer,
        ),
    )
    root = test_workspace / "cold-recovered-context"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Cold recovered context"},
        )
    ).json()
    captured: list[dict] = []

    def create_provider(context=None, **kwargs):
        assert context is not None
        return _RenderedContextProvider(
            captured,
            registry=kwargs["tool_registry"],
        )

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    await ProjectSessionService.ensure_memory_table(db)
    await ProjectSessionService.ensure_memory_table(db)
    first = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "old-" + "x" * 40},
    )
    second = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "before restart"},
    )
    assert first.status_code == second.status_code == 201
    checkpoint = await ProjectSessionService.get_memory_checkpoint(db, session["id"])
    assert checkpoint is not None
    assert checkpoint.anchor_message_id
    assert checkpoint.summary
    checkpoint_summary = checkpoint.summary

    gateway = await _restart_gateway_for_test(client, db)
    monkeypatch.setattr(
        gateway,
        "_session_memory_manager",
        gateway_module.SessionMemoryWindowManager(
            budget=20,
            recent_window=1,
            optimizer=optimizer,
        ),
    )
    async def forbidden_full_history(*_args, **_kwargs):
        raise AssertionError("cold recovery must use the exact Turn boundary")

    monkeypatch.setattr(ProjectSessionService, "list_messages", forbidden_full_history)
    third = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "after restart"},
    )
    assert third.status_code == 201, third.text

    recovered = json.dumps(captured[-1]["messages"], ensure_ascii=False)
    assert recovered.count("after restart") == 1
    assert "before restart" in recovered
    assert "reply-2" in recovered
    assert checkpoint_summary in recovered
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_gateway_context_has_one_memory_entry_and_preserves_other_sections(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = await _restart_gateway_for_test(client, db)
    monkeypatch.setattr(gateway, "_session_memory_manager", None)
    root = test_workspace / "single-memory-entry"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Single memory entry"},
        )
    ).json()
    captured: list[dict] = []

    def create_provider(context=None, **kwargs):
        assert context is not None
        return _RenderedContextProvider(
            captured,
            registry=kwargs["tool_registry"],
        )

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "inspect context layers"},
    )
    assert response.status_code == 201, response.text

    payload = captured[0]["payload"]
    assert "short_term_memory" in payload
    assert isinstance(payload["short_term_memory"], list)
    assert "memory" not in payload["accessible_context"]
    assert "long_term_memory" not in payload
    assert "rag" not in payload
    assert payload["accessible_context"]["project_map"]
    assert isinstance(payload["accessible_context"]["skill_ids"], list)
    assert payload["accessible_context"]["session_role"] == "planning"
    assert payload["tool_context"]
    assert payload["tool_capabilities"]["sandbox"]["project_id"] == project["id"]
    assert payload["child_agent_results"] == []
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_gateway_persists_completed_and_blocked_terminal_decisions(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = await _restart_gateway_for_test(client, db)
    monkeypatch.setattr(gateway, "_session_memory_manager", None)
    sink = _EventSink()
    monkeypatch.setattr(
        logging_facade_module,
        "_global_facade",
        LoggingFacade(sinks=[sink]),
    )
    root = test_workspace / "gateway-terminal-decisions"
    root.mkdir()
    project = await _open_ready_project(client, root)
    completed_session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Completed terminal"},
        )
    ).json()
    blocked_session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Blocked terminal"},
        )
    ).json()
    proposals = [
        PlanningProposalSchema(
            role="planning",
            terminal_status="completed",
            reason="",
            summary="completed summary",
            orchestration_summary="planning completed",
        ),
        PlanningProposalSchema(
            role="planning",
            terminal_status="blocked",
            reason="dependency unavailable",
            summary="cannot continue",
            orchestration_summary="planning blocked by dependency",
        ),
    ]

    def create_provider(context=None, **kwargs):
        assert context is not None
        return _RenderedContextProvider(
            [],
            proposals.pop(0),
            registry=kwargs["tool_registry"],
        )

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    completed = await submit_turn_and_wait(
        client,
        completed_session["id"],
        json={"content": "finish this"},
    )
    blocked = await submit_turn_and_wait(
        client,
        blocked_session["id"],
        json={"content": "try blocked work"},
    )
    assert completed.status_code == blocked.status_code == 201
    assert completed.json()["content"] == "completed summary"
    assert blocked.json()["content"] == "[blocked] dependency unavailable"

    completed_history = await ProjectSessionService.list_messages(db, completed_session["id"])
    blocked_history = await ProjectSessionService.list_messages(db, blocked_session["id"])
    assert completed_history[-1].role == "assistant"
    assert completed_history[-1].content == "completed summary"
    assert blocked_history[-1].role == "assistant"
    assert blocked_history[-1].content == "[blocked] dependency unavailable"
    terminal_events = [event for event in sink.events if event.action == "agent_terminal_decision"]
    assert [event.detail["terminal_status"] for event in terminal_events] == [
        "completed",
        "blocked",
    ]
    assert terminal_events[1].detail["reason"] == "dependency unavailable"
    await client.post(f"/api/v1/sessions/{completed_session['id']}/close")
    await client.post(f"/api/v1/sessions/{blocked_session['id']}/close")


@pytest.mark.asyncio
async def test_gateway_does_not_apply_request_timeout_to_full_provider_turn(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = await _restart_gateway_for_test(client, db)
    monkeypatch.setattr(gateway, "_session_memory_manager", None)
    monkeypatch.setenv("BRIDLE_AGENT_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("BRIDLE_DEEPSEEK_MAX_WALL_SECONDS", "2")
    sink = _EventSink()
    monkeypatch.setattr(
        logging_facade_module,
        "_global_facade",
        LoggingFacade(sinks=[sink]),
    )
    root = test_workspace / "gateway-request-timeout-boundary"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Delayed completion"},
        )
    ).json()
    observed_limits: list[tuple[int, float]] = []

    class _DelayedCompletedProvider:
        name = "delayed-completed"

        async def generate(self, context):
            assert context.role == "planning"
            config = AgentProviderFactory.get_config()
            observed_limits.append(
                (
                    config["timeout_seconds"],
                    config["deepseek_max_wall_seconds"],
                )
            )
            await asyncio.sleep(1.05)
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="completed after request timeout",
                orchestration_summary="delayed planning turn completed",
            )

    def create_provider(context=None, **kwargs):
        assert context is not None
        return _DelayedCompletedProvider()

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    try:
        response = await submit_turn_and_wait(
            client,
            session["id"],
            json={"content": "finish after one slow request"},
        )
        assert response.status_code == 201, response.text
        assert response.json()["content"] == "completed after request timeout"
        assert observed_limits == [(1, 2.0)]

        history = await ProjectSessionService.list_messages(db, session["id"])
        assert history[-1].role == "assistant"
        assert history[-1].content == "completed after request timeout"
        terminal_events = [
            event
            for event in sink.events
            if event.action == "agent_terminal_decision"
            and event.session_id == session["id"]
        ]
        assert [event.detail["terminal_status"] for event in terminal_events] == [
            "completed"
        ]
        assert terminal_events[0].detail["provider"] == "delayed-completed"
    finally:
        await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_gateway_wall_watchdog_releases_same_session_turn_lock(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = await _restart_gateway_for_test(client, db)
    monkeypatch.setattr(gateway, "_session_memory_manager", None)
    root = test_workspace / "gateway-wall-watchdog-lock-release"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Wall watchdog lock release"},
        )
    ).json()
    provider_calls = 0
    request_started = asyncio.Event()
    request_cancelled = asyncio.Event()
    release = asyncio.Event()
    request_timeouts: list[float] = []
    observed_turn_grants = []

    class _BlockingClient:
        async def chat_completion(self, **kwargs):
            request_timeouts.append(kwargs["timeout_seconds"])
            request_started.set()
            try:
                await release.wait()
            finally:
                request_cancelled.set()
            raise AssertionError("blocked request must be cancelled by the wall watchdog")

    class _CompletedProvider:
        name = "completed-after-wall-timeout"

        async def generate(self, context):
            assert context.role == "planning"
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="continued after wall timeout",
                orchestration_summary="planning continued after timeout",
            )

    def create_provider(context=None, **kwargs):
        nonlocal provider_calls
        assert context is not None
        registry = kwargs["tool_registry"]
        assert registry._authorization_context is not None
        observed_turn_grants.append(registry._authorization_context.grant)
        provider_calls += 1
        if provider_calls == 1:
            return DeepSeekAgentProvider(
                client=_BlockingClient(),
                model="deepseek-v4-flash",
                max_wall_seconds=1.0,
                timeout_seconds=23,
                registry=kwargs["tool_registry"],
            )
        return _CompletedProvider()

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    try:
        failed_task = asyncio.create_task(
            submit_turn_and_wait(
                client,
                session["id"],
                json={"content": "block until provider wall deadline"},
            )
        )
        await asyncio.wait_for(request_started.wait(), timeout=5.0)
        failed = await asyncio.wait_for(
            failed_task,
            timeout=2.0,
        )
        assert failed.status_code == 200, failed.text
        assert failed.json()["status"] == "failed"
        assert failed.json()["error_code"] == "tool_budget_exhausted"
        assert failed.json()["error_summary"] == "Turn execution failed"
        assert request_started.is_set()
        assert request_cancelled.is_set()
        assert request_timeouts == [23]

        continued = await asyncio.wait_for(
            submit_turn_and_wait(
                client,
                session["id"],
                json={"content": "continue after provider wall deadline"},
            ),
            timeout=2.0,
        )
        assert continued.status_code == 201, continued.text
        assert continued.json()["content"] == "continued after wall timeout"
        assert provider_calls == 2
        assert observed_turn_grants
        assert all(grant.expires_at is None for grant in observed_turn_grants)
    finally:
        await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_same_parent_runtime_switches_planning_mapping_and_sidecar_grants(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = test_workspace / "role-grant-switch"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Role grants"},
        )
    ).json()
    expected_by_role = {
        "planning": (
            "report_blocked",
            "read_project_map",
            "patch_plan_nodes",
            "dispatch_child_agent",
            "await_child_result",
        ),
        "mapping": (
            "report_blocked",
            "read_project_map",
            "propose_semantic_annotation",
        ),
        "sidecar": ("report_blocked", "read_project_map"),
    }
    visible_by_role: dict[str, tuple[str, ...]] = {}
    role_denials: list[dict] = []
    turn_registries = []

    class _RoleProbeProvider:
        name = "role-probe"

        def __init__(self, role: str, registry) -> None:
            self._role = role
            self._registry = registry

        async def generate(self, context):
            role_denials.append(
                await self._registry.execute(
                    "run_command",
                    {"command": "echo must-not-run"},
                    tool_call_id=f"deny-{self._role}",
                )
            )
            if context.role == "planning":
                return PlanningProposalSchema(
                    role="planning",
                    terminal_status="completed",
                    reason="",
                    summary=f"{self._role} completed",
                    orchestration_summary="planning grant verified",
                )
            if context.role == "mapping":
                return MappingProposalSchema(
                    role="mapping",
                    terminal_status="completed",
                    reason="",
                    summary=f"{self._role} completed",
                )
            assert context.role == "sidecar"
            return SidecarProposalSchema(
                role="sidecar",
                terminal_status="completed",
                reason="",
                summary=f"{self._role} completed",
            )

    def create_provider(context=None, **kwargs):
        assert context is not None
        role = context.accessible_context["session_role"]
        registry = kwargs["tool_registry"]
        visible_by_role[role] = tuple(
            definition.name
            for definition in registry.available_tool_definitions()
        )
        turn_registries.append(registry)
        return _RoleProbeProvider(role, registry)

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )

    for index, role in enumerate(("planning", "mapping", "sidecar"), start=1):
        if role != "planning":
            changed = await client.post(
                f"/api/v1/sessions/{session['id']}/role",
                json={"role": role, "actor": "user", "confirmed": False},
            )
            assert changed.status_code == 200
            assert changed.json()["role"] == role
        response = await submit_turn_and_wait(
            client,
            session["id"],
            json={"content": f"run {role}"},
        )
        assert response.status_code == 201, response.text
        stale = await turn_registries[-1].execute(
            "read_project_map",
            {"layer": "plan"},
            tool_call_id=f"stale-{index}",
        )
        assert stale["error_code"] == "grant_revoked"

    assert visible_by_role == expected_by_role
    assert [result["error_code"] for result in role_denials] == [
        "role_capability_denied",
        "role_capability_denied",
        "role_capability_denied",
    ]
    parent_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(AgentRuntimeRecord)
                .where(AgentRuntimeRecord.runtime_type == "parent")
            )
        ).scalar_one()
    )
    assert parent_count == 1

    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_mapping_and_implementer_children_receive_strict_derived_grants(
    recovery_client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db, _sessions = recovery_client
    from bridle.agent.runtime.agent_runtime import RuntimeRole
    from bridle.agent.runtime.authorization import AgentRole

    root = test_workspace / "child-grant-axis"
    root.mkdir()
    source = root / "src" / "example.py"
    source.parent.mkdir(parents=True)
    source.write_text("VALUE = 0\n", encoding="utf-8")
    test_file = root / "tests" / "test_example.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_example():\n    assert True\n", encoding="utf-8")
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Child grants"},
        )
    ).json()
    store = ProjectPlanStore(root, project_id=project["id"])
    gateway = gateway_for_client(client)
    host, _ = await gateway._components_for(db)
    original_create_runtime = host.create_runtime
    captured_children: list[dict] = []

    async def capture_create_runtime(**kwargs):
        if kwargs["role"] is RuntimeRole.CHILD:
            captured_children.append(dict(kwargs))
        return await original_create_runtime(**kwargs)

    monkeypatch.setattr(host, "create_runtime", capture_create_runtime)

    class _DispatchBothProvider:
        name = "dispatch-both"

        def __init__(self, registry) -> None:
            self._registry = registry

        async def generate(self, context):
            if context.role == "mapping":
                return MappingProposalSchema(
                    role="mapping",
                    terminal_status="completed",
                    reason="",
                    summary="mapping child grant verified",
                )
            if context.role == "executing":
                return ExecutingProposalSchema(
                    role="executing",
                    terminal_status="blocked",
                    reason="grant-only child did not execute configured tests",
                    summary="implementer child grant verified",
                )
            assert context.role == "planning"
            patch_result = await self._registry.execute(
                "patch_plan_nodes",
                {
                    "add_nodes": [
                        {
                            "id": "mapping-child",
                            "title": "Mapping child",
                            "goal": "Map one bounded subgraph",
                            "node_type": "research",
                            "files": [],
                            "tests": [],
                        },
                        {
                            "id": "implementer-child",
                            "title": "Implementer child",
                            "goal": "Inspect one executable module",
                            "node_type": "code_change",
                            "files": ["src/example.py"],
                            "tests": ["pytest tests/test_example.py -q"],
                        },
                    ]
                },
                tool_call_id="child-grants-patch",
            )
            assert patch_result["status"] == "completed"
            _materialize_execution_node(store, "implementer-child")
            attempt_ids: list[str] = []
            for node_id, target_role in (
                ("mapping-child", "mapping"),
                ("implementer-child", "executing"),
            ):
                dispatched = await self._registry.execute(
                    "dispatch_child_agent",
                    {"node_id": node_id, "target_role": target_role},
                    tool_call_id=f"dispatch-{target_role}",
                )
                assert dispatched["status"] == "completed"
                attempt_ids.append(str(dispatched["attempt_id"]))
            for attempt_id in attempt_ids:
                awaited = await self._registry.execute(
                    "await_child_result",
                    {"attempt_id": attempt_id},
                    tool_call_id=f"await-{attempt_id}",
                )
                assert awaited["attempt_id"] == attempt_id
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="children dispatched",
                orchestration_summary="mapping and executing children dispatched",
                child_attempt_ids=attempt_ids,
            )

    monkeypatch.setattr(
        gateway._provider_factory,
        "create",
        lambda context=None, **kwargs: _DispatchBothProvider(
            kwargs["tool_registry"]
        ),
    )

    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "dispatch both child roles"},
    )

    assert response.status_code == 201, response.text
    assert len(captured_children) == 2
    expected_roles = {
        AgentRole.PROJECT_MAPPER: {
            "report_blocked",
            "read_project_map",
            "propose_semantic_annotation",
        },
        AgentRole.IMPLEMENTER: {
            "run_command",
            "report_blocked",
            "read_project_map",
            "execute_plan_node",
        },
    }
    for captured in captured_children:
        child_grant = captured["grant"]
        parent = captured["parent"]
        context = captured["authorization_context"]
        child_tools = {grant.tool_id for grant in child_grant.tool_grants}
        parent_tools = {grant.tool_id for grant in parent.grant.tool_grants}
        assert child_tools == expected_roles[child_grant.identity.role]
        assert child_tools < parent_tools
        assert context.candidate_tool_ids == child_tools
        assert child_grant.parent_grant_hash == parent.grant.grant_hash
        assert child_grant.revocation.parent is parent.grant.revocation

    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_gateway_run_command_binds_runtime_lineage_and_rejects_boundary_drift(
    recovery_client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db, _sessions = recovery_client
    from bridle.agent.container.test_backend import ContainerProjectTestBackend
    from bridle.agent.runtime.agent_runtime import RuntimeRole
    from bridle.agent.runtime.authorization import AgentRole
    from bridle.agent.tools.sandboxed_executor import SandboxedToolExecutor

    root = test_workspace / "cmd-lineage"
    root.mkdir()
    source = root / "src" / "example.py"
    source.parent.mkdir(parents=True)
    source.write_text("VALUE = 0\n", encoding="utf-8")
    test_file = root / "tests" / "test_example.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_example():\n    assert True\n", encoding="utf-8")
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Run command lineage"},
        )
    ).json()
    store = ProjectPlanStore(root, project_id=project["id"])
    gateway = gateway_for_client(client)
    host, _ = await gateway._components_for(db)
    original_create_runtime = host.create_runtime
    runtime_captures: dict[str, dict] = {}
    turn_registries: list[AgentToolRegistry] = []
    decision_sink = _EventSink()
    monkeypatch.setattr(
        logging_facade_module,
        "_global_facade",
        LoggingFacade(sinks=[decision_sink]),
    )

    async def capture_create_runtime(**kwargs):
        if kwargs["role"] is RuntimeRole.PARENT:
            runtime_captures["parent"] = dict(kwargs)
        elif (
            kwargs["role"] is RuntimeRole.CHILD
            and kwargs["grant"].identity.role is AgentRole.IMPLEMENTER
        ):
            runtime_captures["child"] = dict(kwargs)
        return await original_create_runtime(**kwargs)

    monkeypatch.setattr(host, "create_runtime", capture_create_runtime)

    class _PrepareLineageProvider:
        name = "prepare-run-command-lineage"

        def __init__(self, registry: AgentToolRegistry) -> None:
            self._registry = registry

        async def generate(self, context):
            assert context.role == "planning"
            await _execute_tool(
                self._registry,
                "patch_plan_nodes",
                {
                    "add_nodes": [
                        {
                            "id": "command-node",
                            "title": "Command node",
                            "goal": "Execute one candidate command",
                            "node_type": "code_change",
                                "module_id": "command-module",
                            "files": ["src/example.py"],
                            "tests": ["pytest tests/test_example.py -q"],
                        },
                        {
                            "id": "implementer-probe",
                            "title": "Implementer probe",
                            "goal": "Capture the production child grant",
                            "node_type": "code_change",
                            "module_id": "implementer-probe-module",
                            "files": ["src/example.py"],
                            "tests": ["pytest tests/test_example.py -q"],
                        },
                    ]
                },
                tool_call_id="prepare-run-command-nodes",
            )
            _materialize_execution_node(store, "implementer-probe")
            dispatched = await _execute_tool(
                self._registry,
                "dispatch_child_agent",
                {"node_id": "implementer-probe", "target_role": "executing"},
                tool_call_id="capture-implementer-child",
            )
            awaited = await self._registry.execute(
                "await_child_result",
                {"attempt_id": dispatched["attempt_id"]},
                tool_call_id="await-implementer-child",
            )
            assert awaited["attempt_id"] == dispatched["attempt_id"]
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary="lineage prepared",
                orchestration_summary="run-command lineage prepared",
                child_attempt_ids=[dispatched["attempt_id"]],
            )

    bottom_calls: list[dict] = []

    class _RunCommandBoundaryProvider:
        name = "run-command-boundary"

        def __init__(self, registry: AgentToolRegistry) -> None:
            self._registry = registry

        def _decisions(self) -> list[LogEvent]:
            context = self._registry._authorization_context
            assert context is not None
            return [
                event
                for event in decision_sink.events
                if event.action == "runtime.authorization_decision"
                and event.detail.get("tool") == "run_command"
                and event.detail.get("turn_id") == context.turn_id
                and event.detail.get("generation") == context.generation
            ]

        async def generate(self, _context):
            if _context.node and _context.node["id"] == "implementer-probe":
                return ExecutingProposalSchema(
                    role="executing",
                    terminal_status="blocked",
                    reason="grant-only child did not execute configured tests",
                    summary="implementer child grant verified",
                )
            turn_registries.append(self._registry)
            context = self._registry._authorization_context
            assert context is not None
            assert isinstance(self._registry._executor, SandboxedToolExecutor)
            backend = self._registry._executor._test_backend
            assert isinstance(backend, ContainerProjectTestBackend)
            base_boundary = backend.authorization_boundary()
            assert base_boundary["candidate_id"]
            assert base_boundary["boundary_fingerprint"]

            before_decisions = len(self._decisions())
            allowed = await self._registry.execute(
                "run_command",
                {"command": "echo production-chain"},
                tool_call_id="run-command-allowed",
            )
            assert allowed["status"] == "completed", allowed
            assert len(bottom_calls) == 1
            allowed_decisions = self._decisions()[before_decisions:]
            assert len(allowed_decisions) == 1
            allowed_decision = allowed_decisions[0]
            assert allowed_decision.status == "completed"
            assert allowed_decision.trace_id == context.trace_id
            assert allowed_decision.detail["allowed"] is True
            assert allowed_decision.detail["grant_id"] == context.grant.grant_id
            assert allowed_decision.detail["grant_hash"] == context.grant.grant_hash
            assert allowed_decision.detail["run_id"] == session["id"]
            assert allowed_decision.detail["session_id"] == session["id"]
            assert allowed_decision.detail["agent_id"] == context.agent_id
            assert allowed_decision.detail["turn_id"] == context.turn_id
            assert allowed_decision.detail["node_id"] == "command-node"

            mismatch_boundaries = {
                "candidate": {
                    **base_boundary,
                    "candidate_id": f"{base_boundary['candidate_id']}-stale",
                },
                "fingerprint": {
                    **base_boundary,
                    "boundary_fingerprint": (
                        f"{base_boundary['boundary_fingerprint']}-stale"
                    ),
                },
                "write": {
                    **base_boundary,
                    "write_set": [*base_boundary["write_set"], "outside.py"],
                },
                "readonly": {
                    **base_boundary,
                    "readonly_files": [
                        *base_boundary["readonly_files"],
                        "outside-readonly.py",
                    ],
                },
                "network": {**base_boundary, "network_allowed": True},
            }
            original_boundary = backend.authorization_boundary
            try:
                for mismatch, boundary in mismatch_boundaries.items():
                    monkeypatch.setattr(
                        backend,
                        "authorization_boundary",
                        lambda boundary=boundary: dict(boundary),
                    )
                    calls_before = len(bottom_calls)
                    decisions_before = len(self._decisions())
                    denied = await self._registry.execute(
                        "run_command",
                        {"command": f"echo reject-{mismatch}"},
                        tool_call_id=f"run-command-{mismatch}-mismatch",
                    )
                    assert denied["error_code"] == (
                        "candidate_authorization_boundary_mismatch"
                    )
                    assert len(bottom_calls) == calls_before, mismatch
                    mismatch_decisions = self._decisions()[decisions_before:]
                    assert len(mismatch_decisions) == 1, mismatch
                    decision = mismatch_decisions[0]
                    assert decision.status == "failed"
                    assert decision.trace_id == context.trace_id
                    assert decision.error_code == (
                        "candidate_authorization_boundary_mismatch"
                    )
                    assert decision.detail["allowed"] is False
                    assert decision.detail["grant_id"] == context.grant.grant_id
                    assert decision.detail["grant_hash"] == context.grant.grant_hash
                    assert decision.detail["reason"] == (
                        "candidate_authorization_boundary_mismatch"
                    )
                    assert decision.detail["run_id"] == session["id"]
                    assert decision.detail["session_id"] == session["id"]
                    assert decision.detail["agent_id"] == context.agent_id
                    assert decision.detail["turn_id"] == context.turn_id
                    assert denied["decision_id"] == decision.detail["decision_id"]
            finally:
                monkeypatch.setattr(
                    backend,
                    "authorization_boundary",
                    original_boundary,
                )
            return ExecutingProposalSchema(
                role="executing",
                terminal_status="blocked",
                reason="boundary probe did not run the configured test command",
                summary="run command boundary verified",
            )

    def create_provider(context=None, **kwargs):
        assert context is not None
        registry = kwargs["tool_registry"]
        if context.role == "planning":
            return _PrepareLineageProvider(registry)
        return _RunCommandBoundaryProvider(registry)

    monkeypatch.setattr(gateway._provider_factory, "create", create_provider)

    try:
        planned = await submit_turn_and_wait(
            client,
            session["id"],
            json={"content": "prepare lineage"},
        )
        assert planned.status_code == 201, planned.text
        assert set(runtime_captures) == {"parent", "child"}

        snapshot = store.module_execution_snapshot("command-node")
        workflow = ModificationWorkflow(store)
        contract = freeze_contract_for_candidate_identity(
            workflow,
            "command-node",
            project_root=root,
            test_commands=list(snapshot["test_commands"]),
            test_paths=[item["path"] for item in snapshot["test_entities"]],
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
        advance_to_implementing(workflow, "command-node", contract)
        runner = PassingStructuredRunner(root)
        container_backend = install_container_runner_for_client(
            client,
            root,
            runner,
        )

        def capture_run_command_in_candidate(**kwargs):
            bottom_calls.append(dict(kwargs))
            return {
                "test_results": [
                    {
                        "command_id": "exploratory-command",
                        "exit_code": 0,
                        "stdout": "production-chain\n",
                        "stderr": "",
                        "duration_ms": 1,
                        "timed_out": False,
                    }
                ]
            }

        monkeypatch.setattr(
            container_backend,
            "run_command_in_candidate",
            capture_run_command_in_candidate,
        )
        changed = await client.post(
            f"/api/v1/sessions/{session['id']}/role",
            json={"role": "executing", "actor": "user", "confirmed": True},
        )
        assert changed.status_code == 200, changed.text
        executed = await submit_turn_and_wait(
            client,
            session["id"],
            json={"content": "exercise run command", "node_id": "command-node"},
        )
        assert executed.status_code == 201, executed.text
        assert len(turn_registries) == 1

        parent_grant = runtime_captures["parent"]["grant"]
        child_grant = runtime_captures["child"]["grant"]
        parent_registry = runtime_captures["parent"]["tool_registry"]
        child_registry = runtime_captures["child"]["tool_registry"]
        assert isinstance(parent_registry, AgentToolRegistry)
        assert isinstance(child_registry, AgentToolRegistry)
        assert isinstance(parent_registry._executor, SandboxedToolExecutor)
        assert isinstance(child_registry._executor, SandboxedToolExecutor)
        turn_context = turn_registries[0]._authorization_context
        assert turn_context is not None
        turn_grant = turn_context.grant
        sandbox_run_id = turn_registries[0]._policy.run_id
        assert sandbox_run_id == session["id"]
        assert parent_registry._authorization_context is not None
        assert child_registry._authorization_context is not None
        assert parent_registry._authorization_context.grant is parent_grant
        assert child_registry._authorization_context.grant is child_grant
        assert {
            parent_registry._policy.run_id,
            turn_registries[0]._policy.run_id,
            child_registry._policy.run_id,
        } == {sandbox_run_id}
        assert {
            parent_grant.identity.run_id,
            turn_grant.identity.run_id,
            child_grant.identity.run_id,
        } == {sandbox_run_id}
        assert all(
            grant.identity.run_id
            for grant in (parent_grant, turn_grant, child_grant)
        )
        assert all(
            grant.expires_at is None
            for grant in (parent_grant, turn_grant, child_grant)
        )
        assert bottom_calls[0]["run_id"] == sandbox_run_id
        assert bottom_calls[0]["node_id"] == "command-node"
        assert bottom_calls[0]["module_id"] == "command-module"
        assert bottom_calls[0]["boundary_fingerprint"]
        assert bottom_calls[0]["network_allowed"] is False
        assert bottom_calls[0]["candidate_rel"].endswith(
            str(turn_registries[0]._sandbox_attributes["candidate_id"])
        )
    finally:
        await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_turn_map_revision_drift_fails_before_provider(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = test_workspace / "turn-map-revision-drift"
    root.mkdir()
    _project, session, store = await _open_execution_ready_session(
        client,
        root,
        monkeypatch,
    )
    gateway = gateway_for_client(client)
    original_execute = gateway._execute_persisted_turn
    execution_paused = asyncio.Event()
    release_execution = asyncio.Event()
    provider_calls = 0

    async def pause_execution(db, delivery, *, sequence_no: int):
        execution_paused.set()
        await release_execution.wait()
        return await original_execute(db, delivery, sequence_no=sequence_no)

    class _CountingProvider:
        name = "map-drift-provider"

        async def generate(self, context):
            nonlocal provider_calls
            provider_calls += 1
            assert context.role == "executing"
            return ExecutingProposalSchema(
                role="executing",
                terminal_status="blocked",
                reason="provider must not run after map drift",
                summary="must not run after map drift",
            )

    monkeypatch.setattr(gateway, "_execute_persisted_turn", pause_execution)
    monkeypatch.setattr(
        gateway._provider_factory,
        "create",
        lambda *_args, **_kwargs: _CountingProvider(),
    )
    submitted = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={
            "content": "execute frozen map",
            "idempotency_key": "map-drift",
            "node_id": "atomic-node",
        },
    )
    assert submitted.status_code == 202, submitted.text
    turn_id = submitted.json()["turn_id"]
    await asyncio.wait_for(execution_paused.wait(), timeout=2)
    turn_task = gateway._turn_tasks[turn_id]
    store.patch(
        PlanPatchSchema(
            add_nodes=[
                {
                    "id": "unrelated-map-change",
                    "title": "Unrelated map change",
                    "goal": "Advance the map revision after Turn submission",
                }
            ]
        )
    )
    release_execution.set()
    await asyncio.wait_for(asyncio.shield(turn_task), timeout=3)

    failed = await client.get(f"/api/v1/turns/{turn_id}")
    assert failed.json()["status"] == "failed"
    assert failed.json()["error_code"] == "turn_snapshot_mismatch"
    assert failed.json()["result_message_id"] is None
    assert provider_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("drift", "expected_status", "expected_provider_calls"),
    [(False, 201, 1), (True, 200, 0)],
)
async def test_turn_candidate_identity_is_exact_before_provider(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    drift: bool,
    expected_status: int,
    expected_provider_calls: int,
) -> None:
    root = test_workspace / f"turn-candidate-identity-{drift}"
    root.mkdir()
    _project, session, _store = await _open_execution_ready_session(
        client,
        root,
        monkeypatch,
    )
    original_load = CandidateExecutionService.load_execution_spec
    provider_calls = 0

    def load_with_optional_drift(service, *args, **kwargs):
        setup = original_load(service, *args, **kwargs)
        if not drift:
            return setup
        return replace(setup, candidate_id=f"{setup.candidate_id}-drift")

    class _CountingProvider:
        name = "candidate-identity-provider"

        async def generate(self, context):
            nonlocal provider_calls
            provider_calls += 1
            assert context.role == "executing"
            return ExecutingProposalSchema(
                role="executing",
                terminal_status="blocked",
                reason="identity probe did not execute configured tests",
                summary="candidate identity accepted",
            )

    monkeypatch.setattr(
        CandidateExecutionService,
        "load_execution_spec",
        load_with_optional_drift,
    )
    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        lambda *_args, **_kwargs: _CountingProvider(),
    )
    result = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "execute candidate identity", "node_id": "atomic-node"},
    )

    assert result.status_code == expected_status, result.text
    assert provider_calls == expected_provider_calls
    if drift:
        assert result.json()["status"] == "failed"
        assert result.json()["error_code"] == "turn_snapshot_mismatch"
        assert result.json()["result_message_id"] is None
    else:
        assert result.json()["content"] == (
            "[blocked] identity probe did not execute configured tests"
        )


@pytest.mark.asyncio
async def test_candidate_submission_failure_does_not_persist_turn_result(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = test_workspace / "candidate-submission-postwork-failure"
    root.mkdir()
    _project, session, _store = await _open_execution_ready_session(
        client,
        root,
        monkeypatch,
    )

    class _ImmediateProvider:
        name = "candidate-submission-failure"

        async def generate(self, context):
            assert context.role == "executing"
            return ExecutingProposalSchema(
                role="executing",
                terminal_status="completed",
                reason="",
                summary="must remain in memory",
                tests_to_run=list(context.tests),
            )

    original_apply = ModificationWorkflow.apply

    def fail_submission(workflow, node_id, *args, **kwargs):
        if kwargs.get("event") is gateway_module.ModificationEvent.SUBMITTED:
            raise RuntimeError("candidate_submission_failure")
        return original_apply(workflow, node_id, *args, **kwargs)

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        lambda *_args, **_kwargs: _ImmediateProvider(),
    )
    monkeypatch.setattr(ModificationWorkflow, "apply", fail_submission)
    failed = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "fail candidate submission", "node_id": "atomic-node"},
    )

    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] == "failed"
    assert failed.json()["error_code"] == "RuntimeError"
    assert failed.json()["result_message_id"] is None
    messages = await client.get(f"/api/v1/sessions/{session['id']}/messages")
    assert [message["role"] for message in messages.json()] == [
        "user",
        "assistant",
        "user",
    ]


@pytest.mark.asyncio
async def test_same_session_keeps_messages_tools_skills_and_memory_across_roles(
    recovery_client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Converse across roles; project/session inputs exit with continuous shared runtime context."""
    client, db, _sessions = recovery_client
    caplog.set_level(
        "INFO",
        logger="bridle.agent.runtime.verification_orchestrator",
    )
    caplog.set_level("INFO", logger="bridle")
    root = test_workspace / "unified-runtime"
    root.mkdir()
    example = root / "src" / "example.py"
    example.parent.mkdir(parents=True, exist_ok=True)
    example.write_text("# example\n", encoding="utf-8")
    test_file = root / "tests" / "test_example.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text("def test_example():\n    assert True\n", encoding="utf-8")
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Shared runtime"},
        )
    ).json()
    captured = []
    tool_results = []

    def create_provider(context=None, **kwargs):
        """Assert provider construction has context; context input exits as one shared capture provider."""
        assert context is not None
        registry = kwargs["tool_registry"]
        visible_names = {
            definition.name
            for definition in registry.available_tool_definitions()
        }
        expected_names = {
            "planning": {
                "read_project_map",
                "patch_plan_nodes",
                "dispatch_child_agent",
                "await_child_result",
                "report_blocked",
            },
            "executing": {
                "read_project_map",
                "run_command",
                "execute_plan_node",
                "report_blocked",
            },
            "mapping": {
                "read_project_map",
                "propose_semantic_annotation",
                "report_blocked",
            },
        }[context.role]
        assert visible_names == expected_names
        if context.role == "mapping":
            return _DispatchProvider(registry, ())
        return _CaptureProvider(captured, registry, tool_results)

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )

    first = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "plan the change"},
    )
    assert first.status_code == 201, (first.text, tool_results)
    store = ProjectPlanStore(root, project_id=project["id"])
    snapshot = store.module_execution_snapshot("planned-node")
    workflow = ModificationWorkflow(store)
    contract = freeze_contract_for_candidate_identity(
        workflow,
        "planned-node",
        project_root=root,
        test_commands=list(snapshot["test_commands"]),
        test_paths=[item["path"] for item in snapshot["test_entities"]],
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
    advance_to_implementing(workflow, "planned-node", contract)
    runner = PassingStructuredRunner(root)
    install_container_runner_for_client(client, root, runner)
    changed = await client.post(
        f"/api/v1/sessions/{session['id']}/role",
        json={"role": "executing", "actor": "user", "confirmed": True},
    )
    formal_hash_before = _hash_file(example)

    second = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "execute the next node", "node_id": "planned-node"},
    )
    assert changed.status_code == 200
    assert second.status_code == 201, second.text

    assert first.json()["content"] == "reply-1"
    assert changed.json()["role"] == "executing"
    assert second.json()["content"] == "reply-2"
    assert captured[0].instruction == "plan the change"
    assert captured[0].short_term_memory == []
    assert any(
        message["content"] == "plan the change"
        for message in captured[1].short_term_memory
    )
    assert any(
        message["content"] == "reply-1"
        for message in captured[1].short_term_memory
    )
    assert captured[0].accessible_context["skill_ids"] == captured[1].accessible_context["skill_ids"]
    assert set(captured[0].tool_capabilities) == set(captured[1].tool_capabilities)
    assert captured[0].tool_capabilities != captured[1].tool_capabilities
    assert tool_results[0]["plan_node_count"] == 0
    assert tool_results[1]["changed_node_ids"] == ["child-node", "planned-node"]
    assert tool_results[2]["runtime_id"]
    layer_results = {
        result["layer"]: result
        for result in tool_results
        if result.get("layer") in {"code", "semantic"}
    }
    assert layer_results["code"]["code_entity_count"] >= 1
    assert "plan_node_count" not in layer_results["code"]
    assert layer_results["semantic"]["semantic_module_count"] >= 1
    assert "code_entity_count" not in layer_results["semantic"]
    assert captured[1].node["id"] == "planned-node"
    assert captured[1].node["module_id"] == "planned-module"
    assert "src/example.py" in captured[1].allowed_files
    assert captured[1].tests == ["pytest tests/test_example.py -q"]
    sandbox = captured[1].tool_capabilities["sandbox"]
    assert sandbox["node_id"] == "planned-node"
    assert sandbox["module_id"] == "planned-module"
    assert "src/example.py" in sandbox["allowed_files"]
    assert sandbox["candidate_id"] is not None
    assert Path(sandbox["workspace_root"]).name == "project"
    assert Path(sandbox["workspace_root"]).parent.parent.name == "c"
    assert (Path(sandbox["workspace_root"]) / "src" / "example.py").read_text(
        encoding="utf-8"
    ) == "VALUE = 1\n"
    assert _hash_file(example) == formal_hash_before
    parent_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(AgentRuntimeRecord)
                .where(AgentRuntimeRecord.runtime_type == "parent")
            )
        ).scalar_one()
    )
    child_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(AgentRuntimeRecord)
                .where(AgentRuntimeRecord.runtime_type == "child")
            )
        ).scalar_one()
    )
    result_count = int(
        (
            await db.execute(select(func.count()).select_from(RuntimeInputResultRecord))
        ).scalar_one()
    )
    assert (parent_count, child_count, result_count) == (1, 1, 2)
    child_attempt_id = tool_results[2]["attempt_id"]
    for _ in range(100):
        child_bundle = _child_attempt_bundle(store, "child-node")
        child_result = child_bundle["result"]
        if child_result is not None and child_result["node_resolution"] != "pending":
            break
        await asyncio.sleep(0.01)
    assert child_bundle["attempt"]["attempt_id"] == child_attempt_id
    assert child_bundle["attempt"]["status"] == "completed"
    assert child_bundle["attempt"]["provider_request_state"] == "finished"
    assert child_result is not None
    assert child_result["result_status"] == "completed"
    assert child_result["node_resolution"] == "applied"
    child_history = await ProjectSessionService.list_messages(
        db,
        session["id"],
        attempt_id=child_attempt_id,
    )
    assert [message.role for message in child_history] == [
        "assistant",
        "tool",
        "assistant",
    ]
    assert {message.agent_id for message in child_history} == {
        f"child-{child_attempt_id}"
    }
    assert {message.agent_generation for message in child_history} == {1}
    assert child_history[0].tool_calls[0]["id"] == "mapping-read-1"
    assert child_history[1].tool_result["result"]["status"] == "completed"
    assert "mapping child completed" in child_history[2].content
    child_result_message_id = child_result["result_message_id"]
    final_receipts = await _finalized_attempt_receipts(db, child_attempt_id)
    assert final_receipts[child_attempt_id].result_message_id == child_result_message_id
    assert ProjectPlanStore(root, project_id=project["id"]).get_node("child-node")["status"] == "completed"
    with closing(sqlite3.connect(root / ".bridle" / "mail.db")) as connection:
        runtime_inputs = int(
            connection.execute(
                "SELECT COUNT(*) FROM mail_messages WHERE message_type='runtime-input'"
            ).fetchone()[0]
        )
        child_result_status = connection.execute(
            "SELECT status FROM mail_messages WHERE message_id=?",
            (child_result_message_id,),
        ).fetchone()[0]
    assert runtime_inputs == 2
    assert child_result_status == "delivered"
    candidate_root = Path(sandbox["workspace_root"]).parent
    assert candidate_root.is_dir()
    result_path = candidate_root / "result.json"
    for _ in range(300):
        current = ModificationWorkflow(
            ProjectPlanStore.open_existing(root)
        ).get("planned-node")
        result_payload = (
            json.loads(result_path.read_text(encoding="utf-8"))
            if result_path.is_file()
            else None
        )
        if (
            current["state"] == ModificationState.READY_TO_PUBLISH.value
            and result_payload is not None
            and result_payload["status"] == "ready"
        ):
            break
        await asyncio.sleep(0.01)
    assert current["state"] == ModificationState.READY_TO_PUBLISH.value
    assert result_payload is not None
    assert result_payload["candidate_id"] == sandbox["candidate_id"]
    assert result_payload["status"] == "ready"
    assert result_payload["error_code"] is None
    assert result_payload["verification"]["status"] == "passed"
    assert len(runner.executions) == 1
    submitted_events = [
        item
        for item in workflow.events("planned-node")
        if item["event"] == "submitted"
    ]
    assert len(submitted_events) == 1
    assert submitted_events[0]["payload"]["candidate_id"] == sandbox["candidate_id"]
    assert (
        submitted_events[0]["payload"]["test_contract_version"]
        == contract.contract_version
    )
    assert list(
        (root / ".bridle" / "runtime").rglob("result.json")
    ) == [result_path]
    verification_run = store.latest_verification_run("planned-node")
    assert verification_run is not None
    assert verification_run["candidate_id"] == sandbox["candidate_id"]
    assert verification_run["phase"] == "final"
    assert verification_run["state"] == "completed"
    assert verification_run["outcome"]["event"] == "final_verification_passed"
    assert verification_run["outcome"]["status"] == "passed"
    assert result_payload["verification"]["run_id"] == verification_run["run_id"]
    result_logs = [
        record
        for record in caplog.records
        if getattr(record, "action", None) == "candidate_result_persisted"
    ]
    assert len(result_logs) == 1
    assert result_logs[0].detail == {
        "run_id": verification_run["run_id"],
        "node_id": "planned-node",
        "candidate_id": sandbox["candidate_id"],
        "attempt": 1,
        "status": "ready",
        "duration_ms": result_payload["verification"]["duration_ms"],
        "error_code": None,
    }
    turn_revocation_logs = [
        record
        for record in caplog.records
        if getattr(record, "action", None) == "runtime.turn_grant_revoked"
    ]
    assert len(turn_revocation_logs) == 2
    assert all(record.detail["changed"] is True for record in turn_revocation_logs)
    history = await client.get(f"/api/v1/sessions/{session['id']}/messages")
    overview = await client.get(f"/api/v1/projects/{project['id']}/map/overview")
    node = await client.get(
        f"/api/v1/projects/{project['id']}/map/nodes/planned-node"
    )
    assert [message["role"] for message in history.json()] == [
        "user", "assistant", "user", "assistant",
    ]
    assert captured[0].tool_capabilities["sandbox"].get("candidate_id") is None
    assert overview.json()["plan_node_count"] == 2
    assert node.json()["status"] == "executing"

    closed = await client.post(f"/api/v1/sessions/{session['id']}/close")
    closed_history = await client.get(f"/api/v1/sessions/{session['id']}/messages")
    rejected = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "must not run", "node_id": "planned-node"},
    )
    assert closed.status_code == 200
    assert closed.json()["status"] == "closed"
    assert closed_history.json() == history.json()
    assert rejected.status_code == 409
    assert all(
        handle.spec.session_id != session["id"]
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
    )
    db.expire_all()
    runtime_rows = (
        await db.execute(
            select(AgentRuntimeRecord).where(AgentRuntimeRecord.session_id == session["id"])
        )
    ).scalars().all()
    assert runtime_rows
    assert {record.status for record in runtime_rows} == {"DESTROYED"}


@pytest.mark.asyncio
async def test_gateway_runs_multiple_children_and_applies_each_durable_result(
    recovery_client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db, _sessions = recovery_client
    root = test_workspace / "multiple-child-runtime"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Multiple children"},
        )
    ).json()
    await_results: list[dict] = []

    def create_provider(context=None, **kwargs):
        assert context is not None
        return _DispatchProvider(
            kwargs["tool_registry"],
            ("child-a", "child-b"),
            await_results=await_results,
        )

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "dispatch two"},
    )
    assert response.status_code == 201, (response.text, await_results)
    store = ProjectPlanStore(root, project_id=project["id"])
    assert [store.get_node(node_id)["status"] for node_id in ("child-a", "child-b")] == [
        "completed",
        "completed",
    ]
    bundles = [_child_attempt_bundle(store, node_id) for node_id in ("child-a", "child-b")]
    assert [bundle["attempt"]["status"] for bundle in bundles] == [
        "completed",
        "completed",
    ]
    assert all(
        bundle["attempt"]["provider_request_state"] == "finished"
        and bundle["attempt"]["target_role"] == "mapping"
        for bundle in bundles
    )
    assert all(
        bundle["result"] is not None
        and bundle["result"]["result_status"] == "completed"
        and bundle["result"]["node_resolution"] == "applied"
        and bundle["result"]["result"]["proposal"]["role"] == "mapping"
        for bundle in bundles
    )
    attempt_ids = [bundle["attempt"]["attempt_id"] for bundle in bundles]
    final_receipts = await _finalized_attempt_receipts(db, *attempt_ids)
    assert set(final_receipts) == set(attempt_ids)
    assert {
        receipt.result_message_id for receipt in final_receipts.values()
    } == {
        bundle["result"]["result_message_id"] for bundle in bundles
    }
    child_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(AgentRuntimeRecord)
                .where(AgentRuntimeRecord.runtime_type == "child")
            )
        ).scalar_one()
    )
    assert child_count == 2
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_gateway_revokes_turn_grant_when_registry_construction_fails(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = test_workspace / "turn-registry-construction-failure"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Turn registry failure"},
        )
    ).json()
    gateway = gateway_for_client(client)
    execution_order: list[str] = []

    def create_provider(context=None, **_kwargs):
        assert context is not None
        return _InstructionProvider(context.instruction, execution_order)

    original_from_context = AgentToolRegistry.from_context
    failed_turn_contexts = []

    def fail_first_turn_registry(context, **kwargs):
        authorization_context = kwargs.get("authorization_context")
        if (
            authorization_context is not None
            and authorization_context.grant.parent_grant_hash is not None
            and not failed_turn_contexts
        ):
            failed_turn_contexts.append(authorization_context)
            raise RuntimeError("turn_registry_exploded")
        return original_from_context(context, **kwargs)

    monkeypatch.setattr(gateway._provider_factory, "create", create_provider)
    monkeypatch.setattr(
        AgentToolRegistry,
        "from_context",
        fail_first_turn_registry,
    )

    failed = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "first turn"},
    )

    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] == "failed"
    assert failed.json()["error_code"] == "RuntimeError"

    assert len(failed_turn_contexts) == 1
    failed_grant = failed_turn_contexts[0].grant
    assert failed_grant.revocation.revoked is True
    parent_runtime_ids = [
        handle.spec.runtime_id
        for _, host, _ in gateway._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
        and handle.spec.role is gateway_module.RuntimeRole.PARENT
    ]
    assert len(parent_runtime_ids) == 1
    turn_logs = [
        record
        for record in caplog.records
        if getattr(record, "action", None) == "runtime.turn_grant_revoked"
        and record.detail.get("grant_id") == failed_grant.grant_id
    ]
    assert len(turn_logs) == 1
    assert turn_logs[0].detail["changed"] is True

    await asyncio.sleep(1.1)
    continued = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "second turn"},
    )

    assert continued.status_code == 201, continued.text
    assert execution_order == ["second turn"]
    assert [
        handle.spec.runtime_id
        for _, host, _ in gateway._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
        and handle.spec.role is gateway_module.RuntimeRole.PARENT
    ] == parent_runtime_ids
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_gateway_retries_child_destroy_before_completing_turn(
    recovery_client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db, _sessions = recovery_client
    root = test_workspace / "multiple-child-cleanup-failure"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Child cleanup failure"},
        )
    ).json()
    await_results: list[dict] = []

    def create_provider(context=None, **kwargs):
        assert context is not None
        return _DispatchProvider(
            kwargs["tool_registry"],
            ("child-a", "child-b"),
            await_results=await_results,
        )

    destroyed_children = []
    child_destroy_attempts: dict[str, int] = {}
    first_child_runtime_id: str | None = None
    original_destroy = AgentRuntimeHost.destroy

    async def fail_first_child_destroy_attempt(host, handle):
        nonlocal first_child_runtime_id
        if handle.spec.role is gateway_module.RuntimeRole.CHILD:
            if first_child_runtime_id is None:
                first_child_runtime_id = handle.spec.runtime_id
            child_destroy_attempts[handle.spec.runtime_id] = (
                child_destroy_attempts.get(handle.spec.runtime_id, 0) + 1
            )
            if (
                handle.spec.runtime_id == first_child_runtime_id
                and child_destroy_attempts[handle.spec.runtime_id] == 1
            ):
                host._revoke_grant(handle)
                raise RuntimeError("first_child_destroy_exploded")
        result = await original_destroy(host, handle)
        if handle.spec.role is gateway_module.RuntimeRole.CHILD:
            destroyed_children.append(handle)
        return result

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    monkeypatch.setattr(
        AgentRuntimeHost,
        "destroy",
        fail_first_child_destroy_attempt,
    )

    completed = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "dispatch two"},
    )

    assert completed.status_code == 201, (completed.text, await_results)
    assert completed.json()["content"] == "dispatched"

    assert len(destroyed_children) == 2
    assert sorted(child_destroy_attempts.values()) == [1, 2]
    assert all(handle.grant.revocation.revoked for handle in destroyed_children)
    assert all(
        handle.spec.role is not gateway_module.RuntimeRole.CHILD
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
    )
    parent_handle = next(
        handle
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
        and handle.spec.role is gateway_module.RuntimeRole.PARENT
    )
    assert parent_handle.children == set()
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_gateway_child_cleanup_failure_does_not_persist_turn_result(
    recovery_client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _db, _sessions = recovery_client
    root = test_workspace / "persistent-child-cleanup-failure"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Persistent cleanup failure"},
        )
    ).json()

    def create_provider(context=None, **kwargs):
        assert context is not None
        return _DispatchProvider(kwargs["tool_registry"], ("child-never-destroyed",))

    original_destroy = AgentRuntimeHost.destroy
    destroy_attempts = 0

    async def always_fail_child_destroy(host, handle):
        nonlocal destroy_attempts
        if handle.spec.role is gateway_module.RuntimeRole.CHILD:
            destroy_attempts += 1
            host._revoke_grant(handle)
            raise RuntimeError("persistent_child_destroy_failure")
        return await original_destroy(host, handle)

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    monkeypatch.setattr(
        AgentRuntimeHost,
        "destroy",
        always_fail_child_destroy,
    )

    failed = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "dispatch child with cleanup failure"},
    )

    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] == "failed"
    assert failed.json()["result_message_id"] is None
    assert failed.json()["error_code"] == "RuntimeError"
    assert destroy_attempts == 4
    messages = await client.get(f"/api/v1/sessions/{session['id']}/messages")
    assert [message["role"] for message in messages.json()] == ["user"]

    monkeypatch.setattr(AgentRuntimeHost, "destroy", original_destroy)
    closed = await client.post(f"/api/v1/sessions/{session['id']}/close")
    assert closed.status_code == 200, closed.text


@pytest.mark.asyncio
async def test_gateway_child_failure_is_applied_and_acked_before_destroy(
    recovery_client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db, _sessions = recovery_client
    root = test_workspace / "failed-child-runtime"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Failed child"},
        )
    ).json()

    class _FailingMappingProvider:
        name = "failing-mapping-child"

        async def generate(self, context):
            assert context.role == "mapping"
            raise RuntimeError("failed:child-failed:mapping")

    def create_provider(context=None, **kwargs):
        assert context is not None
        if context.role == "mapping":
            return _FailingMappingProvider()
        return _DispatchProvider(kwargs["tool_registry"], ("child-failed",))

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "dispatch failing child"},
    )
    assert response.status_code == 201, response.text
    store = ProjectPlanStore(root, project_id=project["id"])
    assert store.get_node("child-failed")["status"] == "failed"
    bundle = _child_attempt_bundle(store, "child-failed")
    assert bundle["attempt"]["status"] == "failed"
    assert bundle["attempt"]["provider_request_state"] == "finished"
    assert bundle["result"] is not None
    assert bundle["result"]["result_status"] == "failed"
    assert bundle["result"]["node_resolution"] == "applied"
    assert bundle["result"]["result"] == {
        "error_code": "RuntimeError",
        "message": "failed:child-failed:mapping",
    }
    attempt_id = bundle["attempt"]["attempt_id"]
    final_receipts = await _finalized_attempt_receipts(db, attempt_id)
    assert final_receipts[attempt_id].result_message_id == bundle["result"][
        "result_message_id"
    ]
    with closing(sqlite3.connect(root / ".bridle" / "mail.db")) as connection:
        child_mail = connection.execute(
            "SELECT status FROM mail_messages WHERE message_type='child-result'"
        ).fetchone()
    assert child_mail == ("delivered",)
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_gateway_rejects_missing_execution_spec_before_child_attempt(
    recovery_client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db, _sessions = recovery_client
    await _restart_gateway_for_test(client, db)
    sink = _EventSink()
    monkeypatch.setattr(
        logging_facade_module,
        "_global_facade",
        LoggingFacade(sinks=[sink]),
    )
    root = test_workspace / "snapshot-error-child-runtime"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Snapshot error child"},
        )
    ).json()
    snapshot_await_results: list[dict] = []

    class _SnapshotErrorProvider:
        name = "snapshot-error"

        def __init__(self, registry: AgentToolRegistry) -> None:
            self._registry = registry

        async def generate(self, context):
            assert context.role == "planning"
            await _execute_tool(
                self._registry,
                "patch_plan_nodes",
                {
                    "add_nodes": [
                        {
                            "id": "snapshot-error-node",
                            "title": "Snapshot error node",
                            "goal": "Exercise a real incomplete execution snapshot",
                            "node_type": "code_change",
                            "files": ["src/missing.py"],
                            "tests": ["pytest tests/test_missing.py -q"],
                        }
                    ]
                },
                tool_call_id="snapshot-error-patch",
            )
            dispatched = await self._registry.execute(
                "dispatch_child_agent",
                {"node_id": "snapshot-error-node", "target_role": "executing"},
                tool_call_id="snapshot-error-dispatch",
            )
            snapshot_await_results.append(dict(dispatched))
            assert dispatched["status"] == "failed"
            return PlanningProposalSchema(
                role="planning",
                terminal_status="blocked",
                reason="execution spec was not materialized",
                summary="executing child rejected before attempt",
                orchestration_summary="executing child rejected before attempt",
            )

    provider_calls = 0
    continued: list[str] = []

    def create_provider(context=None, **kwargs):
        nonlocal provider_calls
        assert context is not None
        provider_calls += 1
        if provider_calls == 1:
            return _SnapshotErrorProvider(kwargs["tool_registry"])
        return _InstructionProvider(context.instruction, continued)

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "dispatch real snapshot error"},
    )

    assert response.status_code == 201, (response.text, snapshot_await_results)
    store = ProjectPlanStore(root, project_id=project["id"])
    node = store.get_node("snapshot-error-node")
    assert node["status"] == "pending"
    assert node.get("execution_spec") is None
    assert snapshot_await_results[0]["status"] == "failed"
    assert snapshot_await_results[0]["error_code"] == "ConflictError"
    assert snapshot_await_results[0]["message"] == (
        "Execution node has no valid materialized candidate"
    )
    assert not any(
        item["attempt"]["node_id"] == "snapshot-error-node"
        for item in store.list_child_attempts_for_recovery()
    )
    with closing(sqlite3.connect(root / ".bridle" / "mail.db")) as connection:
        child_results = connection.execute(
            "SELECT COUNT(*) FROM mail_messages WHERE message_type='child-result'"
        ).fetchone()
    assert child_results == (0,)
    parent_handles = [
        handle
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
        and handle.spec.role is gateway_module.RuntimeRole.PARENT
    ]
    assert len(parent_handles) == 1
    parent_runtime_id = parent_handles[0].spec.runtime_id
    failed_events = [
        event
        for event in sink.events
        if event.action == "runtime.state_changed"
        and event.detail.get("role") == "child"
        and event.detail.get("to_state") == "FAILED"
    ]
    assert failed_events == []

    continued_response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "continue after snapshot failure"},
    )
    assert continued_response.status_code == 201, continued_response.text
    assert continued_response.json()["content"] == "reply:continue after snapshot failure"
    assert continued == ["continue after snapshot failure"]
    continued_parents = [
        handle
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
        and handle.spec.role is gateway_module.RuntimeRole.PARENT
    ]
    assert [handle.spec.runtime_id for handle in continued_parents] == [parent_runtime_id]
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
@pytest.mark.parametrize("backpressure_status", ["full", "busy"])
async def test_close_active_gateway_session_cancels_children_and_preserves_history(
    recovery_client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    backpressure_status: str,
) -> None:
    client, db, _sessions = recovery_client
    root = test_workspace / "active-close-runtime"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Active close"},
        )
    ).json()
    dispatched = asyncio.Event()
    release = asyncio.Event()

    class _BlockingMappingProvider:
        name = "blocking-mapping-child"

        async def generate(self, context):
            assert context.role == "mapping"
            await release.wait()
            return MappingProposalSchema(
                role="mapping",
                terminal_status="completed",
                reason="",
                summary="must be cancelled before completion",
            )

    def create_provider(context=None, **kwargs):
        assert context is not None
        if context.role == "mapping":
            return _BlockingMappingProvider()
        return _DispatchProvider(
            kwargs["tool_registry"],
            ("child-cancelled",),
            dispatched=dispatched,
            release=release,
        )

    original_enqueue = gateway_module.PersistentMailbox.enqueue
    backpressure_attempts = 0

    def enqueue_with_child_result_backpressure(mailbox, envelope):
        nonlocal backpressure_attempts
        if envelope.message_type == "child-result":
            backpressure_attempts += 1
            return MailboxResult(
                status=backpressure_status,
                message_id=envelope.message_id,
            )
        return original_enqueue(mailbox, envelope)

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    monkeypatch.setattr(
        gateway_module.PersistentMailbox,
        "enqueue",
        enqueue_with_child_result_backpressure,
    )
    turn = asyncio.create_task(
        submit_turn_and_wait(
            client,
            session["id"],
            json={"content": "dispatch then wait"},
        )
    )
    await asyncio.wait_for(dispatched.wait(), timeout=2)
    closed = await asyncio.wait_for(
        client.post(f"/api/v1/sessions/{session['id']}/close"),
        timeout=5,
    )
    turn_result = (await asyncio.gather(turn, return_exceptions=True))[0]
    assert closed.status_code == 200
    assert closed.json()["status"] == "closed"
    assert isinstance(turn_result, BaseException) or turn_result.status_code >= 400
    history = await client.get(f"/api/v1/sessions/{session['id']}/messages")
    assert history.status_code == 200
    assert [message["role"] for message in history.json()] == ["user"]
    assert ProjectPlanStore(root, project_id=project["id"]).get_node("child-cancelled")[
        "status"
    ] == "mapping"
    store = ProjectPlanStore(root, project_id=project["id"])
    bundle = _child_attempt_bundle(store, "child-cancelled")
    assert backpressure_attempts == 3
    assert bundle["attempt"]["status"] == "cancelled"
    assert bundle["result"] is not None
    assert bundle["result"]["result_status"] == "cancelled"
    assert bundle["result"]["node_resolution"] == "pending"
    assert bundle["result"]["result"] == {
        "error_code": "child_cancelled",
        "message": "Child runtime was cancelled",
    }
    attempt_id = bundle["attempt"]["attempt_id"]
    assert await _finalized_attempt_receipts(db, attempt_id) == {}
    assert all(
        handle.spec.session_id != session["id"]
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
    )


@pytest.mark.asyncio
async def test_gateway_turn_logs_share_production_trace_across_parent_and_child(
    recovery_client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db, _sessions = recovery_client
    await _restart_gateway_for_test(client, db)
    sink = _EventSink()
    facade = LoggingFacade(sinks=[sink])
    monkeypatch.setattr(logging_facade_module, "_global_facade", facade)
    observability = _ObservabilitySpy()
    monkeypatch.setattr(observability_facade_module, "_global_facade", observability)
    gateway_for_client(client)._observability = observability
    root = test_workspace / "gateway-trace-runtime"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Gateway trace"},
        )
    ).json()

    def create_provider(context=None, **kwargs):
        assert context is not None
        return _DispatchProvider(kwargs["tool_registry"], ("trace-child",))

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "trace this turn"},
    )
    assert response.status_code == 201, response.text
    by_action = {event.action: event for event in sink.events}
    actions = (
        "turn.submitted",
        "runtime_input.delivered",
        "runtime_parent.input_handled",
        "runtime_child.result_delivered",
    )
    events = [by_action[action] for action in actions]
    assert len({event.trace_id for event in events}) == 1
    assert events[0].trace_id is not None
    assert len({event.message_id for event in events[:3]}) == 1
    assert all(event.project_id == project["id"] for event in events)
    assert all(event.agent_id and event.generation for event in events)
    assert all(event.detail["attempt"] >= 0 for event in events[:3])
    assert events[3].detail["attempt_id"]
    assert events[3].detail["mail_attempt"] >= 1

    background_trace_starts = [
        item
        for item in observability.events
        if item[0] == "trace.start" and item[1] == "agent.turn"
    ]
    assert len(background_trace_starts) == 1
    root_trace_id = str(background_trace_starts[0][4]["trace_id"])
    observed_actions = [
        item[1]
        for item in observability.events
        if item[0] == "log"
    ]
    assert "runtime_child.provider_generation" in observed_actions
    assert "runtime_child.result_delivered" in observed_actions
    assert "runtime_child.destroyed" in observed_actions
    assert "turn.task_completed" in observed_actions
    root_start_index = observability.events.index(background_trace_starts[0])
    child_index = next(
        index
        for index, item in enumerate(observability.events)
        if item[0] == "log" and item[1] == "runtime_child.result_delivered"
    )
    terminal_index = next(
        index
        for index, item in enumerate(observability.events)
        if item[0] == "log" and item[1] == "turn.task_completed"
    )
    root_end_index = next(
        index
        for index, item in enumerate(observability.events)
        if item[0] == "trace.end" and item[1] == "agent.turn"
    )
    assert root_start_index < child_index < terminal_index < root_end_index
    mirrored_child = observability.events[child_index]
    assert mirrored_child[4]["trace_id"] == root_trace_id
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "provider_request_state",
        "has_durable_result",
        "has_child_runtime",
    ),
    [
        ("queued", False, False),
        ("started", False, True),
        ("finished", True, True),
    ],
)
async def test_restarted_parent_recovers_child_attempt_without_provider_replay(
    recovery_client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider_request_state: str,
    has_durable_result: bool,
    has_child_runtime: bool,
) -> None:
    client, db, sessions = recovery_client
    sink = _EventSink()
    facade = LoggingFacade(sinks=[sink])
    monkeypatch.setattr(
        logging_facade_module,
        "_global_facade",
        facade,
    )
    root = test_workspace / f"parent-restart-child-{provider_request_state}"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Recover child result"},
        )
    ).json()
    provider_roles: list[str] = []

    def create_dispatch_provider(context=None, **kwargs):
        assert context is not None
        provider_roles.append(context.role)
        return _DispatchProvider(kwargs["tool_registry"], ("restart-child",))

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_dispatch_provider,
    )
    first = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "dispatch before restart"},
    )
    assert first.status_code == 201, first.text
    store = ProjectPlanStore(root, project_id=project["id"])
    initial_bundle = _child_attempt_bundle(store, "restart-child")
    attempt_id = initial_bundle["attempt"]["attempt_id"]
    parent_turn_id = initial_bundle["attempt"]["parent_turn_id"]
    assert initial_bundle["result"] is not None
    result_message_id = initial_bundle["result"]["result_message_id"]
    assert result_message_id == f"child-result-{attempt_id}"

    gateway = await _restart_gateway_for_test(client, db)
    with closing(sqlite3.connect(root / ".bridle" / "plan.db")) as connection:
        if has_durable_result:
            connection.execute(
                "UPDATE child_attempt_results SET node_resolution='pending', "
                "node_resolved_at=NULL WHERE attempt_id=?",
                (attempt_id,),
            )
        else:
            connection.execute(
                "DELETE FROM child_attempt_results WHERE attempt_id=?",
                (attempt_id,),
            )
            connection.execute(
                "UPDATE child_attempts SET status='queued', provider_request_state=?, "
                "started_at=CASE WHEN ?='started' THEN CURRENT_TIMESTAMP ELSE NULL END, "
                "finished_at=NULL WHERE attempt_id=?",
                (provider_request_state, provider_request_state, attempt_id),
            )
        connection.execute(
            "UPDATE plan_nodes SET status='mapping' WHERE id='restart-child'"
        )
        connection.commit()

    with closing(sqlite3.connect(root / ".bridle" / "mail.db")) as connection:
        if has_durable_result:
            connection.execute(
                "UPDATE mail_messages SET status='pending', attempt=0, "
                "next_retry_at=NULL, lease_owner=NULL, lease_token=NULL, "
                "lease_expires_at=NULL WHERE message_id=?",
                (result_message_id,),
            )
        else:
            connection.execute(
                "DELETE FROM mail_messages WHERE message_id=?",
                (result_message_id,),
            )
        connection.commit()

    db.expire_all()
    child_runtime = (
        await db.execute(
            select(AgentRuntimeRecord).where(
                AgentRuntimeRecord.session_id == session["id"],
                AgentRuntimeRecord.runtime_type == "child",
            )
        )
    ).scalar_one()
    child_runtime_id = child_runtime.id
    if has_child_runtime:
        child_runtime.status = "INTERRUPTED"
        child_runtime.status_reason = "process_restart"
    else:
        await db.delete(child_runtime)
    parent_turn = (
        await db.execute(
            select(RuntimeInputDeliveryRecord).where(
                RuntimeInputDeliveryRecord.message_id == parent_turn_id
            )
        )
    ).scalar_one()
    parent_turn.turn_status = "waiting_child"
    parent_turn.provider_request_state = "started"
    parent_turn.active_session_id = session["id"]
    parent_turn.waiting_child_at = parent_turn.started_at
    parent_turn.finished_at = None
    parent_turn.error_code = None
    parent_turn.error_summary = None
    await db.execute(
        delete(RuntimeChildAttemptReceiptRecord).where(
            RuntimeChildAttemptReceiptRecord.attempt_id == attempt_id
        )
    )
    await db.execute(
        delete(RuntimeInputResultRecord).where(
            RuntimeInputResultRecord.message_id == parent_turn_id
        )
    )
    await db.commit()

    provider_calls_before_recovery = len(provider_roles)

    def forbid_provider_replay(context=None, **_kwargs):
        role = None if context is None else context.role
        raise AssertionError(f"startup recovery replayed Provider role={role}")

    monkeypatch.setattr(
        gateway._provider_factory,
        "create",
        forbid_provider_replay,
    )
    recovery_event_start = len(sink.events)
    assert await gateway.recover_turns(sessions) == 1
    db.expire_all()
    recovered_parent = (
        await db.execute(
            select(RuntimeInputDeliveryRecord).where(
                RuntimeInputDeliveryRecord.message_id == parent_turn_id
            )
        )
    ).scalar_one()
    assert recovered_parent.turn_status == "interrupted"
    assert recovered_parent.provider_request_state == "interrupted"
    await gateway.recover_project_runtime(
        project_path=str(root),
        project_id=project["id"],
        sessions=sessions,
        facade=facade,
    )
    assert len(provider_roles) == provider_calls_before_recovery

    recovered_bundle = _child_attempt_bundle(store, "restart-child")
    recovered_attempt = recovered_bundle["attempt"]
    recovered_result = recovered_bundle["result"]
    assert recovered_result is not None
    if has_durable_result:
        assert recovered_attempt["status"] == "completed"
        assert recovered_attempt["provider_request_state"] == "finished"
        assert recovered_result["result_status"] == "completed"
    else:
        assert recovered_attempt["status"] == "interrupted"
        assert recovered_attempt["provider_request_state"] == provider_request_state
        assert recovered_result["result_status"] == "interrupted"
        assert recovered_result["result"] == {
            "error_code": "child_provider_result_unknown_after_restart",
            "provider_request_state": provider_request_state,
        }
    assert recovered_result["node_resolution"] == "skipped_owner_terminal"
    assert store.get_node("restart-child")["status"] == "mapping"

    final_receipts = await _finalized_attempt_receipts(db, attempt_id)
    assert final_receipts[attempt_id].result_message_id == result_message_id
    db.expire_all()
    recovered_child_runtime = await db.scalar(
        select(AgentRuntimeRecord).where(AgentRuntimeRecord.id == child_runtime_id)
    )
    if has_child_runtime:
        assert recovered_child_runtime is not None
        assert recovered_child_runtime.status == "DESTROYED"
    else:
        assert recovered_child_runtime is None
        destroyed_events = [
            event
            for event in sink.events[recovery_event_start:]
            if event.action == "runtime_child.destroyed"
            and event.detail.get("attempt_id") == attempt_id
        ]
        assert [event.status for event in destroyed_events] == ["not_required"]
        assert destroyed_events[0].detail["destroy_required"] is False

    with closing(sqlite3.connect(root / ".bridle" / "mail.db")) as connection:
        mail_status = connection.execute(
            "SELECT status FROM mail_messages WHERE message_id=?",
            (result_message_id,),
        ).fetchone()
    assert mail_status == ("delivered",)

    execution_order: list[str] = []

    def create_recovery_provider(context=None, **_kwargs):
        assert context is not None
        return _InstructionProvider(context.instruction, execution_order)

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_recovery_provider,
    )
    recovered = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "continue after restart"},
    )
    assert recovered.status_code == 201, recovered.text
    assert execution_order == ["continue after restart"]
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
async def test_first_async_gateway_turn_owns_one_parent_runtime(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _restart_gateway_for_test(client, db)
    root = test_workspace / "concurrent-first-gateway"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "Concurrent first turns"},
        )
    ).json()
    execution_order: list[str] = []
    provider_entered = asyncio.Event()
    release_provider = asyncio.Event()

    class _BlockingProvider:
        name = "blocking-first"

        async def generate(self, context):
            execution_order.append(context.instruction)
            provider_entered.set()
            await release_provider.wait()
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary=f"reply:{context.instruction}",
                orchestration_summary="first parent turn completed",
            )

    def create_provider(context=None, **_kwargs):
        assert context is not None
        return _BlockingProvider()

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    first = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "first", "idempotency_key": "first-parent"},
    )
    assert first.status_code == 202, first.text
    await asyncio.wait_for(provider_entered.wait(), timeout=5)
    second = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "second", "idempotency_key": "second-parent"},
    )
    assert second.status_code == 409, second.text
    assert second.json()["code"] == "session_turn_in_progress"
    parent_handles = [
        handle
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
        and handle.spec.role is gateway_module.RuntimeRole.PARENT
    ]
    assert len(parent_handles) == 1
    assert execution_order == ["first"]
    release_provider.set()
    task = gateway_for_client(client)._turn_tasks[first.json()["turn_id"]]
    await asyncio.wait_for(asyncio.shield(task), timeout=5)
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
@pytest.mark.parametrize("ack_failure_mode", ["busy_exhausted", "lost_lease"])
async def test_successful_provider_ack_failure_settles_once(
    client,
    db,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    ack_failure_mode: str,
) -> None:
    await _restart_gateway_for_test(client, db)
    root = test_workspace / f"successful-provider-{ack_failure_mode}"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post(
            "/api/v1/sessions",
            json={"project_id": project["id"], "title": "ACK recovery"},
        )
    ).json()
    execution_order: list[str] = []

    def create_provider(context=None, **_kwargs):
        assert context is not None
        return _InstructionProvider(context.instruction, execution_order)

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )
    original_ack = gateway_module.PersistentMailbox.ack
    original_nack = gateway_module.PersistentMailbox.nack
    failed_ack_attempts = 0
    acquire_lock = threading.Event()
    lock_ready = threading.Event()
    release_lock = threading.Event()
    lock_released = threading.Event()

    def hold_mail_write_lock() -> None:
        acquire_lock.wait(timeout=2)
        with closing(sqlite3.connect(root / ".bridle" / "mail.db")) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            lock_ready.set()
            release_lock.wait(timeout=2)
            blocker.rollback()
        lock_released.set()

    lock_thread = None
    if ack_failure_mode == "busy_exhausted":
        lock_thread = threading.Thread(target=hold_mail_write_lock, daemon=True)
        lock_thread.start()

    def fail_ack_with_real_mailbox_state(mailbox, message_id, lease_token, *, target):
        nonlocal failed_ack_attempts
        if ack_failure_mode == "busy_exhausted" and failed_ack_attempts < 3:
            if failed_ack_attempts == 0:
                acquire_lock.set()
                assert lock_ready.wait(timeout=1)
            failed_ack_attempts += 1
            result = original_ack(mailbox, message_id, lease_token, target=target)
            assert result.status == "mailbox_busy"
            if failed_ack_attempts == 3:
                release_lock.set()
                assert lock_released.wait(timeout=1)
            return result
        if ack_failure_mode == "lost_lease" and failed_ack_attempts == 0:
            failed_ack_attempts += 1
            released = original_nack(mailbox, message_id, lease_token, target=target)
            assert released.status == "nacked"
            return original_ack(mailbox, message_id, lease_token, target=target)
        return original_ack(mailbox, message_id, lease_token, target=target)

    monkeypatch.setattr(
        gateway_module.PersistentMailbox,
        "ack",
        fail_ack_with_real_mailbox_state,
    )
    first = await asyncio.wait_for(
        submit_turn_and_wait(
            client,
            session["id"],
            json={"content": "first"},
        ),
        timeout=5,
    )
    assert first.status_code == 201, first.text
    assert first.json()["content"] == "reply:first"
    if lock_thread is not None:
        lock_thread.join(timeout=1)
        assert not lock_thread.is_alive()
    parent_runtime_id = next(
        handle.spec.runtime_id
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
        and handle.spec.role is gateway_module.RuntimeRole.PARENT
    )
    if ack_failure_mode == "lost_lease":
        await asyncio.sleep(1.1)
    second = await asyncio.wait_for(
        submit_turn_and_wait(
            client,
            session["id"],
            json={"content": "second"},
        ),
        timeout=5,
    )
    assert second.status_code == 201, second.text
    assert second.json()["content"] == "reply:second"
    assert execution_order == ["first", "second"]
    assert failed_ack_attempts == (3 if ack_failure_mode == "busy_exhausted" else 1)
    continued_parents = [
        handle.spec.runtime_id
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
        and handle.spec.role is gateway_module.RuntimeRole.PARENT
    ]
    assert continued_parents == [parent_runtime_id]
    with closing(sqlite3.connect(root / ".bridle" / "mail.db")) as connection:
        input_statuses = connection.execute(
            "SELECT status FROM mail_messages "
            "WHERE message_type = 'runtime-input' ORDER BY sequence_no"
        ).fetchall()
    assert input_statuses == [("delivered",), ("delivered",)]
    await client.post(f"/api/v1/sessions/{session['id']}/close")


@pytest.mark.asyncio
@pytest.mark.parametrize("nack_failure_status", ["busy", "lost_lease"])
async def test_executing_provider_error_does_not_persist_candidate_result(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    nack_failure_status: str,
) -> None:
    root = test_workspace / "provider-error-runtime"
    root.mkdir()
    example = root / "src" / "example.py"
    example.parent.mkdir(parents=True, exist_ok=True)
    example.write_text("# example\n", encoding="utf-8")
    (root / "tests" / "test_example.py").parent.mkdir(parents=True, exist_ok=True)
    (root / "tests" / "test_example.py").write_text("def test_example():\n    assert True\n", encoding="utf-8")

    project = await _open_ready_project(client, root)
    session = (await client.post("/api/v1/sessions", json={"project_id": project["id"]})).json()
    captured: list = []

    class _BoomProvider:
        name = "boom"

        async def generate(self, context):
            raise RuntimeError("provider_exploded")

    class _SuccessProvider:
        name = "success"

        async def generate(self, context):
            assert context.role == "executing"
            return ExecutingProposalSchema(
                role="executing",
                terminal_status="completed",
                reason="",
                summary="reply-after-error",
                tests_to_run=list(context.tests),
            )

    def create_provider(context=None, **kwargs):
        captured.append(context)
        if len(captured) == 1:
            registry = kwargs["tool_registry"]

            class _PlanOnce:
                name = "capture-once"

                async def generate(self, ctx):
                    await _execute_tool(
                        registry,
                        "patch_plan_nodes",
                        {
                        "add_nodes": [{
                            "id": "planned-node",
                            "title": "Planned node",
                            "goal": "Implement",
                            "node_type": "code_change",
                            "files": ["src/example.py"],
                            "tests": ["pytest tests/test_example.py -q"],
                        }, {
                            "id": "continued-node",
                            "title": "Continued node",
                            "goal": "Continue after provider failure",
                            "node_type": "code_change",
                            "files": ["src/example.py"],
                            "tests": ["pytest tests/test_example.py -q"],
                        }],
                        },
                        tool_call_id="plan-once-patch",
                    )
                    return PlanningProposalSchema(
                        role="planning",
                        terminal_status="completed",
                        reason="",
                        summary="reply-1",
                        orchestration_summary="execution nodes planned once",
                    )

            return _PlanOnce()
        if len(captured) == 2:
            return _BoomProvider()
        return _SuccessProvider()

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        create_provider,
    )

    await submit_turn_and_wait(client, session["id"], json={"content": "plan"})
    store = ProjectPlanStore(root, project_id=project["id"])
    execution_specs = {
        node_id: _materialize_execution_node(store, node_id)
        for node_id in ("planned-node", "continued-node")
    }
    parent_runtime_id = next(
        handle.spec.runtime_id
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
        and handle.spec.role is gateway_module.RuntimeRole.PARENT
    )
    await client.post(
        f"/api/v1/sessions/{session['id']}/role",
        json={"role": "executing", "actor": "user", "confirmed": True},
    )
    original_nack = gateway_module.PersistentMailbox.nack
    failed_nack_attempts = 0

    def fail_runtime_input_nack_once(mailbox, message_id, lease_token, *, target):
        nonlocal failed_nack_attempts
        if failed_nack_attempts == 0:
            failed_nack_attempts += 1
            released = original_nack(mailbox, message_id, lease_token, target=target)
            assert released.status == "nacked"
            if nack_failure_status == "lost_lease":
                return original_nack(mailbox, message_id, lease_token, target=target)
            return MailboxResult(status="busy", message_id=message_id)
        return original_nack(mailbox, message_id, lease_token, target=target)

    monkeypatch.setattr(
        gateway_module.PersistentMailbox,
        "nack",
        fail_runtime_input_nack_once,
    )
    failed = await asyncio.wait_for(
        submit_turn_and_wait(
            client,
            session["id"],
            json={"content": "execute", "node_id": "planned-node"},
        ),
        timeout=5,
    )
    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] == "failed"
    assert failed.json()["error_code"] == "RuntimeError"
    candidate_roots = [
        existing_candidate_root(
            root,
            str(spec["module_id"]),
            str(spec["candidate_id"]),
        )
        for spec in execution_specs.values()
    ]
    assert all(path.is_dir() for path in candidate_roots)
    assert all(not (path / "result.json").exists() for path in candidate_roots)
    await asyncio.sleep(1.1)
    assert failed_nack_attempts == 1
    continued = await asyncio.wait_for(
        submit_turn_and_wait(
            client,
            session["id"],
            json={"content": "continue", "node_id": "continued-node"},
        ),
        timeout=5,
    )
    assert continued.status_code == 201, continued.text
    assert continued.json()["content"] == "reply-after-error"
    continued_parents = [
        handle.spec.runtime_id
        for _, host, _ in gateway_for_client(client)._runtime_components.values()
        for handle in host.active_handles()
        if handle.spec.session_id == session["id"]
        and handle.spec.role is gateway_module.RuntimeRole.PARENT
    ]
    assert continued_parents == [parent_runtime_id]
    with closing(sqlite3.connect(root / ".bridle" / "mail.db")) as connection:
        input_statuses = connection.execute(
            "SELECT status FROM mail_messages "
            "WHERE message_type = 'runtime-input' ORDER BY sequence_no"
        ).fetchall()
    expected_failed_status = (
        "retry_wait" if nack_failure_status == "busy" else "delivered"
    )
    assert input_statuses == [
        ("delivered",),
        (expected_failed_status,),
        ("delivered",),
    ]


@pytest.mark.asyncio
async def test_executing_conversation_requires_an_explicit_plan_node(
    client,
    test_workspace: Path,
) -> None:
    """Send an executing turn without a node; request input exits as a fail-closed rejection."""
    root = test_workspace / "execution-node-required"
    root.mkdir()
    project = await _open_ready_project(client, root)
    session = (
        await client.post("/api/v1/sessions", json={"project_id": project["id"]})
    ).json()
    await client.post(
        f"/api/v1/sessions/{session['id']}/role",
        json={"role": "executing", "actor": "user", "confirmed": True},
    )

    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "execute"},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "execution_node_required"


@pytest.mark.asyncio
async def test_main_conversation_requires_ready_project_map(
    client,
    test_workspace: Path,
) -> None:
    """Converse before map readiness; session input exits with a structured map gate rejection."""
    root = test_workspace / "not-ready-runtime"
    root.mkdir()
    project = (await client.post("/api/v1/projects/open", json={"path": str(root)})).json()
    ProjectPlanStore(root, project_id=project["id"]).mark_map_status(
        "needs_arbitration",
        reason="pending_user_decision",
    )
    session = (
        await client.post("/api/v1/sessions", json={"project_id": project["id"]})
    ).json()

    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "can we plan?"},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "project_map_not_ready"
    assert response.json()["details"]["scan_status"] == "needs_arbitration"

