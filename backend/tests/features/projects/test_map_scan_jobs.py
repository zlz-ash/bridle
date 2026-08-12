from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

import bridle.agent.runtime.gateway as gateway_module
from bridle.agent.runtime.project_map_agent import ProjectRuntimeShutdownError
from bridle.agent.runtime.schemas import MappingProposalSchema
from bridle.api.errors import ConflictError
from bridle.features.project_map.service import ProjectMapService
from bridle.features.project_map.store import MapScanCancelled, ProjectPlanStore
from bridle.features.projects.scan_jobs import MapScanJobCoordinator
from bridle.features.projects.service import ProjectService
from bridle.models.project import ProjectRecord
from tests.helpers.app_factory import create_test_app


class _RecordingFacade:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    def info_event(self, action: str, status: str, **fields: Any) -> None:
        self.events.append((action, status, fields))

    def warn_event(self, action: str, status: str, **fields: Any) -> None:
        self.events.append((action, status, fields))

    def error_event(self, action: str, status: str, **fields: Any) -> None:
        self.events.append((action, status, fields))


def _project(test_workspace: Path, name: str) -> Path:
    root = test_workspace / name
    root.mkdir()
    (root / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root


async def _wait_for_status(
    coordinator: MapScanJobCoordinator,
    project_root: Path,
    project_id: str,
    job_id: str,
    expected: set[str],
) -> dict[str, Any]:
    for _ in range(200):
        current = await coordinator.status(project_root, project_id, job_id)
        if current["status"] in expected:
            return current
        await asyncio.sleep(0.01)
    raise AssertionError(f"scan job {job_id} did not reach {sorted(expected)}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("semantic_status", "scan_status"),
    (
        ("pending", "structure_ready"),
        ("failed", "semantic_scanning"),
        ("running", "semantic_scanning"),
    ),
)
async def test_open_existing_project_never_resumes_any_semantic_scan(
    db: AsyncSession,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    semantic_status: str,
    scan_status: str,
) -> None:
    root = _project(test_workspace, f"open-with-{semantic_status}-scan")
    project = await ProjectService.open_project(db, str(root))
    store = ProjectPlanStore(root, project_id=project.id)
    with store._connect() as connection:
        store._set_map_status(connection, scan_status, reason="explicit_user_scan_required")
        store._set_metadata(connection, "semantic_scan_status", semantic_status)

    def forbidden_scan(*_args: object, **_kwargs: object) -> dict[str, Any]:
        raise AssertionError("open_must_not_run_scan")

    monkeypatch.setattr(ProjectPlanStore, "run_semantic_scan", forbidden_scan)

    reopened = await ProjectService.open_project(db, str(root))

    assert reopened.id == project.id
    assert reopened.scan_status == scan_status


@pytest.mark.asyncio
async def test_project_map_service_initializes_missing_database_without_scanning(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "map-service-no-scan")
    captured: dict[str, bool] = {}

    async def get_record(_db: object, _project_id: str) -> SimpleNamespace:
        return SimpleNamespace(id="project-map-service", path=str(root))

    def initialize(
        self: ProjectPlanStore,
        *,
        scan_if_created: bool = True,
        resume_semantic: bool = True,
    ) -> dict[str, Any]:
        captured.update(
            scan_if_created=scan_if_created,
            resume_semantic=resume_semantic,
        )
        self.ensure_schema()
        return {"scan_status": "not_scanned"}

    monkeypatch.setattr(ProjectService, "get_record", get_record)
    monkeypatch.setattr(ProjectPlanStore, "initialize", initialize)

    store = await ProjectMapService.store_for(object(), "project-map-service")

    assert store.database_path.is_file()
    assert captured == {"scan_if_created": False, "resume_semantic": False}


@pytest.mark.asyncio
async def test_gateway_initializes_missing_database_without_scanning(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "gateway-no-scan")
    captured: dict[str, bool] = {}

    class StopAfterInitialization(Exception):
        pass

    class StoreProbe:
        def __init__(self, project_root: Path, *, project_id: str, facade: object) -> None:
            del project_id, facade
            self.database_path = Path(project_root) / ".bridle" / "plan.db"

        def initialize(
            self,
            *,
            scan_if_created: bool = True,
            resume_semantic: bool = True,
        ) -> None:
            captured.update(
                scan_if_created=scan_if_created,
                resume_semantic=resume_semantic,
            )

    async def stop_after_initialization(*_args: object, **_kwargs: object) -> None:
        raise StopAfterInitialization

    monkeypatch.setattr(gateway_module, "ProjectPlanStore", StoreProbe)
    monkeypatch.setattr(
        gateway_module,
        "_recover_child_attempts_for_gateway",
        stop_after_initialization,
    )

    with pytest.raises(StopAfterInitialization):
        await gateway_module._recover_project_runtime_for_gateway(
            object(),
            project_path=str(root),
            project_id="project-gateway-no-scan",
            sessions=object(),
            facade=object(),
        )

    assert captured == {"scan_if_created": False, "resume_semantic": False}


@pytest.mark.asyncio
async def test_app_startup_explicitly_recovers_registered_scan_jobs_without_scanning(
    db: AsyncSession,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "startup-scan-recovery")
    project = ProjectRecord(path=str(root.resolve()), name=root.name)
    db.add(project)
    await db.commit()
    await db.refresh(project)
    store = ProjectPlanStore(root, project_id=project.id)
    store.ensure_schema()
    created = store.create_map_scan_job(owner_instance_id="old-app")
    store.claim_map_scan_job(created["job_id"], owner_instance_id="old-app")

    def forbidden_scan(*_args: object, **_kwargs: object) -> dict[str, Any]:
        raise AssertionError("startup_must_not_scan")

    monkeypatch.setattr(ProjectPlanStore, "rescan", forbidden_scan)
    monkeypatch.setattr(ProjectPlanStore, "run_semantic_scan", forbidden_scan)
    app = await create_test_app(
        monkeypatch,
        test_workspace / "startup-app",
        db=db,
    )

    async with app.router.lifespan_context(app):
        recovered = store.get_map_scan_job(created["job_id"])
        assert recovered["status"] == "interrupted"
        assert recovered["error_code"] == "process_restarted"


@pytest.mark.asyncio
async def test_map_scan_shutdown_uses_runtime_shutdown_timeout(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class SlowScanCoordinator:
        async def shutdown(self) -> None:
            await asyncio.sleep(0.1)

    app = await create_test_app(
        monkeypatch,
        test_workspace / "bounded-scan-shutdown",
        runtime_shutdown_timeout=0.01,
        initialize_database=True,
    )
    app.state.map_scan_job_coordinator = SlowScanCoordinator()

    async def exercise_lifespan() -> None:
        async with app.router.lifespan_context(app):
            pass

    with pytest.raises(ProjectRuntimeShutdownError) as captured:
        await asyncio.wait_for(exercise_lifespan(), timeout=0.5)

    failures = captured.value.failures
    assert any(
        failure.project_id == "map-scan-jobs"
        and failure.error_code == "map_scan_job_shutdown_timeout"
        and failure.error_type == "TimeoutError"
        for failure in failures
    )


@pytest.mark.asyncio
async def test_interrupted_job_fences_late_worker_writes_and_retry_completes(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "interrupted-write-fence")
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def controlled_rescan(
        self: ProjectPlanStore,
        *,
        cancel_requested=None,
        progress=None,
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            assert release.wait(timeout=1.0)
            with self._connect() as connection:
                self._set_metadata(connection, "stale_worker_write", "committed")
        return {"scan_status": "structure_ready", "entity_count": 1}

    def successful_semantic(
        self: ProjectPlanStore,
        *,
        executor=None,
        cancel_requested=None,
        progress=None,
    ) -> dict[str, Any]:
        return {"scan_status": "ready", "can_chat": True, "can_edit_plan": True}

    monkeypatch.setattr(ProjectPlanStore, "rescan", controlled_rescan)
    monkeypatch.setattr(ProjectPlanStore, "run_semantic_scan", successful_semantic)

    coordinator = MapScanJobCoordinator(owner_instance_id="old-app")
    created = await coordinator.start(root, "project-write-fence")
    assert await asyncio.wait_for(asyncio.to_thread(entered.wait), timeout=1.0)

    shutdown_task = asyncio.create_task(coordinator.shutdown())
    store = ProjectPlanStore(root, project_id="project-write-fence")
    for _ in range(100):
        if (await asyncio.to_thread(store.get_map_scan_job, created["job_id"]))[
            "status"
        ] == "interrupted":
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("shutdown did not durably interrupt the active scan")

    release.set()
    await asyncio.wait_for(shutdown_task, timeout=1.0)

    assert store._metadata("stale_worker_write") is None
    assert store.get_map_scan_job(created["job_id"])["status"] == "interrupted"

    restarted = MapScanJobCoordinator(owner_instance_id="new-app")
    retried = await restarted.retry(root, "project-write-fence", created["job_id"])
    completed = await _wait_for_status(
        restarted,
        root,
        "project-write-fence",
        retried["job_id"],
        {"completed"},
    )
    assert completed["retry_of_job_id"] == created["job_id"]
    await restarted.shutdown()


@pytest.mark.asyncio
async def test_scan_mapping_pages_all_facts_then_uses_token_bounded_recursive_ai_merge(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "token-bounded-ai-map")
    project_id = "project-token-bounded-ai-map"
    store = ProjectPlanStore(root, project_id=project_id)
    store.ensure_schema()
    with store._connect() as connection:
        connection.execute("DELETE FROM code_entities")
        for index in range(244):
            entity_id = f"entity-{index:03d}"
            connection.execute(
                "INSERT INTO code_entities(id, path, kind, name, parent_id, payload) "
                "VALUES (?, ?, 'function', ?, NULL, ?)",
                (
                    entity_id,
                    f"pkg/file_{index:03d}.py::symbol_{index:03d}",
                    f"symbol_{index:03d}",
                    json.dumps(
                        {
                            "signature": f"symbol_{index:03d}()",
                            "docstring": "indexed semantic fact " * 8,
                            "start_line": index * 3 + 1,
                            "end_line": index * 3 + 2,
                        }
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO map_blind_spots(id, kind, file_path, range, detail, source, status) "
                "VALUES (?, 'dynamic_reference', ?, '{}', '{}', 'static', 'open')",
                (f"blind-{index:03d}", f"pkg/file_{index:03d}.py"),
            )

    page_state = {
        "entities_complete": False,
        "relations_complete": False,
        "blind_spots_complete": False,
    }
    original_entities = ProjectPlanStore.list_code_entities
    original_relations = ProjectPlanStore.list_code_relations
    original_blind_spots = ProjectPlanStore.list_blind_spots

    def tracked_entities(self: ProjectPlanStore, *, cursor=None, limit=50):
        page = original_entities(self, cursor=cursor, limit=limit)
        if page["next_cursor"] is None:
            page_state["entities_complete"] = True
        return page

    def tracked_relations(self: ProjectPlanStore, *, cursor=None, limit=50, kinds=None):
        page = original_relations(self, cursor=cursor, limit=limit, kinds=kinds)
        if page["next_cursor"] is None:
            page_state["relations_complete"] = True
        return page

    def tracked_blind_spots(self: ProjectPlanStore, *, cursor=None, limit=50):
        page = original_blind_spots(self, cursor=cursor, limit=limit)
        if page["next_cursor"] is None:
            page_state["blind_spots_complete"] = True
        return page

    monkeypatch.setattr(ProjectPlanStore, "list_code_entities", tracked_entities)
    monkeypatch.setattr(ProjectPlanStore, "list_code_relations", tracked_relations)
    monkeypatch.setattr(ProjectPlanStore, "list_blind_spots", tracked_blind_spots)

    class MappingProvider:
        name = "recording-semantic-mapper"

        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def generate(self, context: object) -> MappingProposalSchema:
            assert page_state == {
                "entities_complete": True,
                "relations_complete": True,
                "blind_spots_complete": True,
            }
            semantic_batch = dict(context.accessible_context["semantic_batch"])
            self.calls.append(semantic_batch)
            entity_ids = list(dict.fromkeys(semantic_batch["entity_ids"]))
            payload = dict(semantic_batch.get("payload") or {})
            blind_spot_ids = [
                str(spot["id"])
                for spot in list(payload.get("blind_spots") or [])
            ]
            for item in list(payload.get("items") or []):
                summary = dict(dict(item).get("summary") or {})
                blind_spot_ids.extend(
                    str(inference["blind_spot_id"])
                    for inference in list(summary.get("inferences") or [])
                    if dict(inference).get("blind_spot_id")
                )
                blind_spot_ids.extend(
                    str(decision["blind_spot_id"])
                    for decision in list(summary.get("blind_spot_decisions") or [])
                )
            return MappingProposalSchema(
                role="mapping",
                terminal_status="completed",
                reason="",
                summary="Merged the complete token-bounded semantic batch.",
                module_groups=[
                    {
                        "module_id": "ai-project",
                        "name": "AI project",
                        "member_ids": entity_ids,
                        "evidence_entity_ids": [entity_ids[0]],
                        "confidence": 0.9,
                    }
                ],
                blind_spot_decisions=[
                    {
                        "blind_spot_id": spot_id,
                        "disposition": "not_map_relevant",
                        "reason": "The static uncertainty does not change semantic module ownership.",
                        "evidence_entity_ids": [spot_id.replace("blind-", "entity-")],
                        "confidence": 0.9,
                    }
                    for spot_id in blind_spot_ids
                ],
            )

    provider = MappingProvider()

    class MappingProviderFactory:
        def create(self, context=None, *, budget_override=None, tool_registry=None):
            del context, budget_override, tool_registry
            return provider

        def create_memory_optimizer(self):
            async def optimize(summary: str, evicted: list[dict[str, Any]]) -> str:
                del evicted
                return summary

            return optimize

    app = await create_test_app(
        monkeypatch,
        test_workspace / "token-bounded-ai-map-app",
        provider_factory=MappingProviderFactory(),
    )
    monkeypatch.setenv("BRIDLE_AGENT_CONTEXT_TOKENS", "4096")

    await app.state.run_scan_mapping(root, project_id)

    assert len(provider.calls) > 1
    assert all(
        int(call["payload_token_count"]) <= int(call["available_tokens"])
        for call in provider.calls
    )
    ai_candidates = [
        item
        for item in ProjectPlanStore.open_existing(root).list_module_candidates()["items"]
        if item["source"] == "ai" and item["status"] == "candidate"
    ]
    covered = [entity_id for item in ai_candidates for entity_id in item["member_entity_ids"]]
    assert sorted(covered) == [f"entity-{index:03d}" for index in range(244)]
    assert len(covered) == len(set(covered))
    attached_blind_spots = [
        str(spot["id"])
        for call in provider.calls
        for spot in dict(call.get("payload") or {}).get("blind_spots", [])
    ]
    assert sorted(attached_blind_spots) == [f"blind-{index:03d}" for index in range(244)]
    assert len(attached_blind_spots) == len(set(attached_blind_spots))


@pytest.mark.asyncio
async def test_scan_job_fails_without_persisting_ai_map_when_ai_omits_an_entity(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "ai-map-coverage-failure")
    project_id = "project-ai-map-coverage-failure"
    store = ProjectPlanStore(root, project_id=project_id)
    store.ensure_schema()
    with store._connect() as connection:
        connection.execute("DELETE FROM code_entities")
        for index in range(3):
            connection.execute(
                "INSERT INTO code_entities(id, path, kind, name, parent_id, payload) "
                "VALUES (?, ?, 'function', ?, NULL, '{}')",
                (f"entity-{index}", f"pkg/main.py::symbol_{index}", f"symbol_{index}"),
            )

    def preserve_structure(self: ProjectPlanStore, *, cancel_requested=None, progress=None):
        del self, cancel_requested, progress
        return {"scan_status": "structure_ready", "entity_count": 3}

    def preserve_semantic(self: ProjectPlanStore, *, executor=None, cancel_requested=None, progress=None):
        del self, executor, cancel_requested, progress
        return {"scan_status": "ready", "can_chat": True, "can_edit_plan": True}

    monkeypatch.setattr(ProjectPlanStore, "rescan", preserve_structure)
    monkeypatch.setattr(ProjectPlanStore, "run_semantic_scan", preserve_semantic)

    class IncompleteProvider:
        name = "incomplete-semantic-mapper"

        async def generate(self, context: object) -> MappingProposalSchema:
            semantic_batch = context.accessible_context["semantic_batch"]
            entity_ids = list(semantic_batch["entity_ids"])
            assert [
                spot["id"] for spot in semantic_batch["payload"].get("blind_spots", [])
            ] == ["blind-main"]
            return MappingProposalSchema(
                role="mapping",
                terminal_status="completed",
                reason="",
                summary="Intentionally incomplete test proposal.",
                module_groups=[
                    {
                        "module_id": "incomplete",
                        "name": "Incomplete",
                        "member_ids": entity_ids[:-1],
                        "evidence_entity_ids": [entity_ids[0]],
                        "confidence": 0.5,
                    }
                ],
            )

    class IncompleteProviderFactory:
        def create(self, context=None, *, budget_override=None, tool_registry=None):
            del context, budget_override, tool_registry
            return IncompleteProvider()

        def create_memory_optimizer(self):
            async def optimize(summary: str, evicted: list[dict[str, Any]]) -> str:
                del evicted
                return summary

            return optimize

    app = await create_test_app(
        monkeypatch,
        test_workspace / "ai-map-coverage-failure-app",
        provider_factory=IncompleteProviderFactory(),
    )
    coordinator = app.state.map_scan_job_coordinator
    created = await coordinator.start(root, project_id)
    failed = await _wait_for_status(coordinator, root, project_id, created["job_id"], {"failed"})

    assert failed["status"] == "failed"
    assert failed["phase"] == "ai_analysis"
    assert failed["error_code"] == "ai_mapping_failed"
    assert not any(
        item["source"] == "ai"
        for item in ProjectPlanStore.open_existing(root).list_module_candidates()["items"]
    )
    await coordinator.shutdown()


@pytest.mark.asyncio
async def test_run_scan_mapping_rejects_ai_that_omits_blind_spot_classification(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "ai-map-blind-spot-coverage-failure")
    project_id = "project-ai-map-blind-spot-coverage-failure"
    store = ProjectPlanStore(root, project_id=project_id)
    store.ensure_schema()
    with store._connect() as connection:
        connection.execute(
            "INSERT INTO code_entities(id, path, kind, name, parent_id, payload) "
            "VALUES ('entity-main', 'main.py', 'file', 'main.py', NULL, '{}')"
        )
        connection.execute(
            "INSERT INTO map_blind_spots(id, kind, file_path, range, detail, source, status) "
            "VALUES ('blind-main', 'dynamic_reference', 'main.py', '{}', '{}', 'static', 'open')"
        )

    class MissingDecisionProvider:
        name = "missing-blind-spot-decision-mapper"

        async def generate(self, context: object) -> MappingProposalSchema:
            entity_ids = list(context.accessible_context["semantic_batch"]["entity_ids"])
            return MappingProposalSchema(
                role="mapping",
                terminal_status="completed",
                reason="",
                summary="Grouped entities but intentionally omitted the blind-spot decision.",
                module_groups=[
                    {
                        "module_id": "main",
                        "name": "Main",
                        "member_ids": entity_ids,
                        "evidence_entity_ids": entity_ids,
                        "confidence": 0.9,
                    }
                ],
            )

    class MissingDecisionProviderFactory:
        def create(self, context=None, *, budget_override=None, tool_registry=None):
            del context, budget_override, tool_registry
            return MissingDecisionProvider()

        def create_memory_optimizer(self):
            async def optimize(summary: str, evicted: list[dict[str, Any]]) -> str:
                del evicted
                return summary

            return optimize

    app = await create_test_app(
        monkeypatch,
        test_workspace / "ai-map-blind-spot-coverage-failure-app",
        provider_factory=MissingDecisionProviderFactory(),
    )

    with pytest.raises(ValueError, match="blind spot classification coverage mismatch"):
        await app.state.run_scan_mapping(root, project_id)

    with ProjectPlanStore.open_existing(root)._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM map_objections").fetchone()[0] == 0
        assert connection.execute(
            "SELECT status FROM map_blind_spots WHERE id = 'blind-main'"
        ).fetchone()[0] == "open"


@pytest.mark.asyncio
async def test_scan_job_runs_ai_before_routing_only_unresolved_blind_spots_to_review(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "ai-before-review-routing")
    project_id = "project-ai-before-review-routing"
    store = ProjectPlanStore(root, project_id=project_id)
    store.ensure_schema()
    with store._connect() as connection:
        connection.execute("DELETE FROM code_entities")
        connection.execute(
            "INSERT INTO code_entities(id, path, kind, name, parent_id, payload) "
            "VALUES ('entity-main', 'main.py', 'file', 'main.py', NULL, '{}')"
        )
        connection.execute(
            "INSERT INTO map_blind_spots(id, kind, file_path, range, detail, source, status) "
            "VALUES ('blind-main', 'dynamic_reference', 'main.py', '{}', '{}', 'static', 'open')"
        )
        store._set_map_status(connection, "structure_ready", reason="test_structure_ready")
        store._set_metadata(connection, "semantic_scan_status", "pending")

    def preserve_structure(self: ProjectPlanStore, *, cancel_requested=None, progress=None):
        del self, cancel_requested, progress
        return {"scan_status": "structure_ready", "entity_count": 1}

    monkeypatch.setattr(ProjectPlanStore, "rescan", preserve_structure)

    class ResolvingProvider:
        name = "resolving-semantic-mapper"

        async def generate(self, context: object) -> MappingProposalSchema:
            entity_ids = list(context.accessible_context["semantic_batch"]["entity_ids"])
            return MappingProposalSchema(
                role="mapping",
                terminal_status="completed",
                reason="",
                summary="Resolved the blind spot from indexed evidence.",
                module_groups=[
                    {
                        "module_id": "main",
                        "name": "Main",
                        "member_ids": entity_ids,
                        "evidence_entity_ids": entity_ids,
                        "confidence": 0.9,
                    }
                ],
                inferences=[
                    {
                        "source_id": "entity-main",
                        "summary": "The dynamic reference belongs to the main module.",
                        "evidence_entity_ids": ["entity-main"],
                        "confidence": 0.85,
                        "blind_spot_id": "blind-main",
                    }
                ],
            )

    class ResolvingProviderFactory:
        def create(self, context=None, *, budget_override=None, tool_registry=None):
            del context, budget_override, tool_registry
            return ResolvingProvider()

        def create_memory_optimizer(self):
            async def optimize(summary: str, evicted: list[dict[str, Any]]) -> str:
                del evicted
                return summary

            return optimize

    app = await create_test_app(
        monkeypatch,
        test_workspace / "ai-before-review-routing-app",
        provider_factory=ResolvingProviderFactory(),
    )
    coordinator = app.state.map_scan_job_coordinator
    created = await coordinator.start(root, project_id)
    completed = await _wait_for_status(
        coordinator,
        root,
        project_id,
        created["job_id"],
        {"completed"},
    )

    reopened = ProjectPlanStore.open_existing(root)
    with reopened._connect() as connection:
        blind_status = connection.execute(
            "SELECT status FROM map_blind_spots WHERE id = 'blind-main'"
        ).fetchone()[0]
        review_count = int(connection.execute("SELECT COUNT(*) FROM map_objections").fetchone()[0])
    assert completed["scan_status"] == "ready"
    assert blind_status == "resolved"
    assert review_count == 0
    await coordinator.shutdown()


def test_map_scan_job_store_persists_authoritative_lifecycle(test_workspace: Path) -> None:
    root = _project(test_workspace, "durable-job")
    store = ProjectPlanStore(root, project_id="project-durable")
    store.ensure_schema()

    created = store.create_map_scan_job(owner_instance_id="app-a")
    claimed = store.claim_map_scan_job(created["job_id"], owner_instance_id="app-a")
    progressed = store.update_map_scan_job_progress(
        created["job_id"],
        owner_instance_id="app-a",
        phase="semantic",
        progress={"processed": 3, "remaining": 1},
        scan_status="semantic_scanning",
        entity_count=7,
    )
    completed = store.finish_map_scan_job(
        created["job_id"],
        owner_instance_id="app-a",
        status="completed",
        phase="completed",
        scan_status="ready",
        entity_count=7,
    )

    reopened = ProjectPlanStore.open_existing(root)
    durable = reopened.get_map_scan_job(created["job_id"])

    assert created["status"] == "queued"
    assert claimed["status"] == "running"
    assert progressed["progress"] == {"processed": 3, "remaining": 1}
    assert completed["status"] == "completed"
    assert completed["retryable"] is False
    assert durable == completed
    assert reopened.latest_map_scan_job() == completed


def test_map_scan_job_store_allows_only_one_active_job(test_workspace: Path) -> None:
    root = _project(test_workspace, "single-active")
    store = ProjectPlanStore(root, project_id="project-single")
    store.ensure_schema()
    active = store.create_map_scan_job(owner_instance_id="app-a")

    with pytest.raises(ConflictError) as exc:
        store.create_map_scan_job(owner_instance_id="app-a")

    assert exc.value.api_error.code == "map_scan_in_progress"
    assert exc.value.api_error.details == {"job_id": active["job_id"]}


def test_restart_marks_previous_owner_active_jobs_interrupted(test_workspace: Path) -> None:
    root = _project(test_workspace, "restart")
    store = ProjectPlanStore(root, project_id="project-restart")
    store.ensure_schema()
    queued = store.create_map_scan_job(owner_instance_id="old-app")
    store.claim_map_scan_job(queued["job_id"], owner_instance_id="old-app")

    recovered = store.recover_map_scan_jobs(owner_instance_id="new-app")
    current = store.get_map_scan_job(queued["job_id"])

    assert [item["job_id"] for item in recovered] == [queued["job_id"]]
    assert current["status"] == "interrupted"
    assert current["error_code"] == "process_restarted"
    assert current["recovery_reason"] == "process_restarted"
    assert current["retryable"] is True


@pytest.mark.asyncio
async def test_coordinator_reads_are_pure_until_explicit_startup_recovery(
    test_workspace: Path,
) -> None:
    root = _project(test_workspace, "explicit-recovery")
    store = ProjectPlanStore(root, project_id="project-explicit-recovery")
    store.ensure_schema()
    created = store.create_map_scan_job(owner_instance_id="old-app")
    running = store.claim_map_scan_job(
        created["job_id"],
        owner_instance_id="old-app",
    )
    coordinator = MapScanJobCoordinator(owner_instance_id="new-app")

    latest = await coordinator.latest(root, "project-explicit-recovery")
    status = await coordinator.status(
        root,
        "project-explicit-recovery",
        created["job_id"],
    )

    assert latest == running
    assert status == running
    recovered = await coordinator.recover_project(root, "project-explicit-recovery")
    assert [item["job_id"] for item in recovered] == [created["job_id"]]
    assert recovered[0]["status"] == "interrupted"
    assert recovered[0]["error_code"] == "process_restarted"


@pytest.mark.asyncio
async def test_explicit_recovery_rejects_missing_project_without_recreating_it(
    test_workspace: Path,
) -> None:
    root = test_workspace / "missing-recovery-project"
    coordinator = MapScanJobCoordinator(owner_instance_id="new-app")

    with pytest.raises(FileNotFoundError, match="project_path_unavailable"):
        await coordinator.recover_project(root, "project-missing")

    assert not root.exists()


@pytest.mark.asyncio
async def test_coordinator_reads_never_ensure_or_migrate_schema(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "pure-read-no-ddl")
    store = ProjectPlanStore(root, project_id="project-pure-read-no-ddl")
    store.ensure_schema()
    created = store.create_map_scan_job(owner_instance_id="app-a")
    coordinator = MapScanJobCoordinator(owner_instance_id="app-a")

    def forbidden_ensure(_self: ProjectPlanStore) -> None:
        raise AssertionError("scan_job_get_must_not_ensure_schema")

    monkeypatch.setattr(ProjectPlanStore, "ensure_schema", forbidden_ensure)

    latest = await coordinator.latest(root, "project-pure-read-no-ddl")
    current = await coordinator.status(
        root,
        "project-pure-read-no-ddl",
        created["job_id"],
    )

    assert latest == current == created


@pytest.mark.asyncio
async def test_scan_job_sqlite_lock_wait_does_not_block_event_loop(
    test_workspace: Path,
) -> None:
    root = _project(test_workspace, "sqlite-heartbeat")
    store = ProjectPlanStore(root, project_id="project-sqlite-heartbeat")
    store.ensure_schema()
    created = store.create_map_scan_job(owner_instance_id="app-a")
    coordinator = MapScanJobCoordinator(owner_instance_id="app-a")
    lock_acquired = threading.Event()

    def hold_write_lock() -> None:
        connection = sqlite3.connect(store.database_path, timeout=1)
        try:
            connection.execute("BEGIN IMMEDIATE")
            lock_acquired.set()
            time.sleep(0.2)
            connection.rollback()
        finally:
            connection.close()

    holder = threading.Thread(target=hold_write_lock, daemon=True)
    holder.start()
    assert await asyncio.to_thread(lock_acquired.wait, 1.0)

    heartbeat = asyncio.Event()

    async def tick() -> None:
        await asyncio.sleep(0.02)
        heartbeat.set()

    heartbeat_task = asyncio.create_task(tick())
    try:
        cancel_task = asyncio.create_task(
            coordinator.cancel(root, "project-sqlite-heartbeat", created["job_id"])
        )
        await asyncio.wait_for(heartbeat.wait(), timeout=0.1)
        cancelled = await asyncio.wait_for(cancel_task, timeout=1.0)
        await heartbeat_task
    finally:
        heartbeat_task.cancel()
        holder.join(timeout=1.0)

    assert cancelled["status"] == "cancelled"


@pytest.mark.asyncio
async def test_coordinator_mutations_never_run_implicit_recovery(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start_root = _project(test_workspace, "start-without-recovery")
    cancel_root = _project(test_workspace, "cancel-without-recovery")
    retry_root = _project(test_workspace, "retry-without-recovery")
    coordinator = MapScanJobCoordinator(owner_instance_id="current-app")

    cancel_store = ProjectPlanStore(
        cancel_root,
        project_id="project-cancel-without-recovery",
    )
    cancel_store.ensure_schema()
    cancellable = cancel_store.create_map_scan_job(owner_instance_id="current-app")

    retry_store = ProjectPlanStore(
        retry_root,
        project_id="project-retry-without-recovery",
    )
    retry_store.ensure_schema()
    failed = retry_store.create_map_scan_job(owner_instance_id="current-app")
    retry_store.claim_map_scan_job(
        failed["job_id"],
        owner_instance_id="current-app",
    )
    failed = retry_store.finish_map_scan_job(
        failed["job_id"],
        owner_instance_id="current-app",
        status="failed",
        phase="failed",
        error_code="structure_scan_failed",
    )

    def forbidden_recovery(*_args: object, **_kwargs: object) -> list[dict[str, Any]]:
        raise AssertionError("coordinator_operation_must_not_recover")

    def fast_failure(
        self: ProjectPlanStore,
        *,
        cancel_requested=None,
        progress=None,
    ) -> dict[str, Any]:
        return {
            "scan_status": "failed",
            "entity_count": 0,
            "error_code": "structure_scan_failed",
        }

    monkeypatch.setattr(ProjectPlanStore, "recover_map_scan_jobs", forbidden_recovery)
    monkeypatch.setattr(ProjectPlanStore, "rescan", fast_failure)

    started = await coordinator.start(start_root, "project-start-without-recovery")
    cancelled = await coordinator.cancel(
        cancel_root,
        "project-cancel-without-recovery",
        cancellable["job_id"],
    )
    retried = await coordinator.retry(
        retry_root,
        "project-retry-without-recovery",
        failed["job_id"],
    )

    assert started["status"] == "queued"
    assert cancelled["status"] == "cancelled"
    assert retried["retry_of_job_id"] == failed["job_id"]
    await coordinator.shutdown()


@pytest.mark.parametrize("late_status", ("completed", "failed"))
def test_cancelling_wins_over_late_worker_terminal_state(
    test_workspace: Path,
    late_status: str,
) -> None:
    root = _project(test_workspace, f"cancel-race-{late_status}")
    store = ProjectPlanStore(root, project_id=f"project-cancel-race-{late_status}")
    store.ensure_schema()
    created = store.create_map_scan_job(owner_instance_id="app-a")
    store.claim_map_scan_job(created["job_id"], owner_instance_id="app-a")
    cancelling = store.request_map_scan_cancel(created["job_id"])

    terminal = store.finish_map_scan_job(
        created["job_id"],
        owner_instance_id="app-a",
        status=late_status,
        phase=late_status,
        scan_status="ready" if late_status == "completed" else "failed",
        entity_count=99,
        error_code=None if late_status == "completed" else "late_worker_failure",
        progress={"processed": 99},
    )

    assert cancelling["status"] == "cancelling"
    assert terminal["status"] == "cancelled"
    assert terminal["phase"] == "cancelled"
    assert terminal["error_code"] == "map_scan_cancelled"
    assert terminal["scan_status"] == cancelling["scan_status"]
    assert terminal["entity_count"] == cancelling["entity_count"]
    assert terminal["progress"] == cancelling["progress"]


def test_terminal_cancel_and_restart_states_reject_late_completion(test_workspace: Path) -> None:
    root = _project(test_workspace, "terminal-cas")
    store = ProjectPlanStore(root, project_id="project-terminal-cas")
    store.ensure_schema()

    cancelling = store.create_map_scan_job(owner_instance_id="app-a")
    store.claim_map_scan_job(cancelling["job_id"], owner_instance_id="app-a")
    store.request_map_scan_cancel(cancelling["job_id"])
    cancelled = store.finish_map_scan_job(
        cancelling["job_id"],
        owner_instance_id="app-a",
        status="cancelled",
        phase="cancelled",
    )
    late_cancel_completion = store.finish_map_scan_job(
        cancelling["job_id"],
        owner_instance_id="app-a",
        status="completed",
        phase="completed",
        scan_status="ready",
    )

    interrupted_source = store.create_map_scan_job(owner_instance_id="old-app")
    store.claim_map_scan_job(interrupted_source["job_id"], owner_instance_id="old-app")
    store.recover_map_scan_jobs(owner_instance_id="new-app")
    late_restart_completion = store.finish_map_scan_job(
        interrupted_source["job_id"],
        owner_instance_id="old-app",
        status="completed",
        phase="completed",
        scan_status="ready",
    )

    assert cancelled["status"] == late_cancel_completion["status"] == "cancelled"
    assert late_restart_completion["status"] == "interrupted"
    assert late_restart_completion["recovery_reason"] == "process_restarted"


@pytest.mark.asyncio
async def test_coordinator_persists_before_thread_and_cancels_cooperatively(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "cooperative-cancel")
    started = threading.Event()

    def blocking_rescan(
        self: ProjectPlanStore,
        *,
        cancel_requested=None,
        progress=None,
    ) -> dict[str, Any]:
        assert self.latest_map_scan_job()["status"] == "running"
        if progress is not None:
            progress({"processed": 1, "remaining": 1})
        started.set()
        while cancel_requested is None or not cancel_requested():
            threading.Event().wait(0.005)
        raise MapScanCancelled("map_scan_cancelled")

    monkeypatch.setattr(ProjectPlanStore, "rescan", blocking_rescan)
    recorder = _RecordingFacade()
    coordinator = MapScanJobCoordinator(owner_instance_id="app-cancel", facade=recorder)

    created = await coordinator.start(root, "project-cancel")
    assert created["status"] == "queued"
    assert await asyncio.wait_for(asyncio.to_thread(started.wait), timeout=1.0)

    cancelling = await coordinator.cancel(root, "project-cancel", created["job_id"])
    cancelled = await _wait_for_status(
        coordinator,
        root,
        "project-cancel",
        created["job_id"],
        {"cancelled"},
    )

    assert cancelling["status"] == "cancelling"
    assert cancelling["cancel_requested_at"] is not None
    assert cancelled["status"] == "cancelled"
    assert cancelled["retryable"] is True
    job_statuses = [status for action, status, _ in recorder.events if action == "project_map_scan_job"]
    assert {"created", "started", "progress", "cancel_requested", "cancelled"} <= set(
        job_statuses
    )
    await coordinator.shutdown()


@pytest.mark.asyncio
async def test_job_lifecycle_logs_are_correlated_and_content_free(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "job-logs")
    recorder = _RecordingFacade()
    calls = 0

    def rescan(
        self: ProjectPlanStore,
        *,
        cancel_requested=None,
        progress=None,
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "scan_status": "failed",
                "entity_count": 0,
                "error_code": "structure_scan_failed",
            }
        if progress is not None:
            progress({"processed": 1, "remaining": 0})
        return {"scan_status": "structure_ready", "entity_count": 1}

    def semantic(
        self: ProjectPlanStore,
        *,
        executor=None,
        cancel_requested=None,
        progress=None,
    ) -> dict[str, Any]:
        return {"scan_status": "ready", "can_chat": True, "can_edit_plan": True}

    monkeypatch.setattr(ProjectPlanStore, "rescan", rescan)
    monkeypatch.setattr(ProjectPlanStore, "run_semantic_scan", semantic)
    coordinator = MapScanJobCoordinator(owner_instance_id="app-logs", facade=recorder)

    first = await coordinator.start(root, "project-logs")
    await _wait_for_status(coordinator, root, "project-logs", first["job_id"], {"failed"})
    second = await coordinator.retry(root, "project-logs", first["job_id"])
    await _wait_for_status(coordinator, root, "project-logs", second["job_id"], {"completed"})

    store = ProjectPlanStore(root, project_id="project-logs", facade=recorder)
    stale = store.create_map_scan_job(owner_instance_id="old-app")
    store.claim_map_scan_job(stale["job_id"], owner_instance_id="old-app")
    restarted = MapScanJobCoordinator(owner_instance_id="new-app", facade=recorder)
    await restarted.recover_project(root, "project-logs")
    assert (await restarted.latest(root, "project-logs"))["status"] == "interrupted"

    job_events = [event for event in recorder.events if event[0] == "project_map_scan_job"]
    statuses = {status for _, status, _ in job_events}
    assert {"created", "started", "failed", "retried", "progress", "completed", "interrupted"} <= statuses
    for _, _, fields in job_events:
        assert fields["project_id"] == "project-logs"
        assert {"job_id", "attempt", "phase"} <= fields["detail"].keys()
    assert str(root) not in repr(job_events)
    await coordinator.shutdown()
    await restarted.shutdown()


@pytest.mark.asyncio
async def test_http_scan_job_contract_and_old_rescan_removed(
    client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "http-contract")
    opened = await client.post("/api/v1/projects/open", json={"path": str(root)})
    project = opened.json()

    def successful_rescan(
        self: ProjectPlanStore,
        *,
        cancel_requested=None,
        progress=None,
    ) -> dict[str, Any]:
        if progress is not None:
            progress({"processed": 1, "remaining": 0})
        return {
            "scan_status": "ready",
            "entity_count": 1,
            "can_chat": False,
            "can_edit_plan": False,
            "readiness_reason": "structure_ready",
        }

    def successful_semantic(
        self: ProjectPlanStore,
        *,
        executor=None,
        cancel_requested=None,
        progress=None,
    ) -> dict[str, Any]:
        return {
            "scan_status": "structure_ready",
            "can_chat": True,
            "can_edit_plan": True,
            "readiness_reason": None,
        }

    monkeypatch.setattr(ProjectPlanStore, "rescan", successful_rescan)
    monkeypatch.setattr(ProjectPlanStore, "run_semantic_scan", successful_semantic)

    empty_latest = await client.get(f"/api/v1/projects/{project['id']}/scan-jobs/latest")
    started = await client.post(f"/api/v1/projects/{project['id']}/scan-jobs")

    assert empty_latest.status_code == 200
    assert empty_latest.json() is None
    assert started.status_code == 202
    body = started.json()
    assert set(
        (
            "job_id",
            "project_id",
            "status",
            "phase",
            "attempt",
            "retry_of_job_id",
            "cancel_requested_at",
            "progress",
            "scan_status",
            "entity_count",
            "error_code",
            "recovery_reason",
            "retryable",
            "created_at",
            "started_at",
            "finished_at",
            "updated_at",
        )
    ) <= body.keys()

    for _ in range(100):
        status = await client.get(
            f"/api/v1/projects/{project['id']}/scan-jobs/{body['job_id']}"
        )
        if status.json()["status"] == "completed":
            break
        await asyncio.sleep(0.01)
    assert status.status_code == 200
    assert status.json()["scan_status"] == "ready"

    latest = await client.get(f"/api/v1/projects/{project['id']}/scan-jobs/latest")
    legacy = await client.post(f"/api/v1/projects/{project['id']}/rescan")
    assert latest.json()["job_id"] == body["job_id"]
    assert legacy.status_code == 404


@pytest.mark.asyncio
async def test_http_cancel_endpoint_reaches_durable_cancelled_state(
    client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "http-cancel")
    project = (await client.post("/api/v1/projects/open", json={"path": str(root)})).json()
    worker_started = threading.Event()

    def blocking_rescan(
        self: ProjectPlanStore,
        *,
        cancel_requested=None,
        progress=None,
    ) -> dict[str, Any]:
        worker_started.set()
        while cancel_requested is None or not cancel_requested():
            threading.Event().wait(0.005)
        raise MapScanCancelled("map_scan_cancelled")

    monkeypatch.setattr(ProjectPlanStore, "rescan", blocking_rescan)
    started = await client.post(f"/api/v1/projects/{project['id']}/scan-jobs")
    job_id = started.json()["job_id"]
    assert await asyncio.wait_for(asyncio.to_thread(worker_started.wait), timeout=1.0)

    cancellation = await client.post(
        f"/api/v1/projects/{project['id']}/scan-jobs/{job_id}/cancel"
    )
    assert cancellation.status_code == 200
    assert cancellation.json()["status"] in {"cancelling", "cancelled"}

    for _ in range(100):
        status = await client.get(f"/api/v1/projects/{project['id']}/scan-jobs/{job_id}")
        if status.json()["status"] == "cancelled":
            break
        await asyncio.sleep(0.01)
    assert status.json()["status"] == "cancelled"
    assert status.json()["cancel_requested_at"] is not None


@pytest.mark.asyncio
async def test_retry_creates_new_attempt_without_mutating_failed_job(
    client: AsyncClient,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "retry")
    project = (await client.post("/api/v1/projects/open", json={"path": str(root)})).json()

    def failed_rescan(
        self: ProjectPlanStore,
        *,
        cancel_requested=None,
        progress=None,
    ) -> dict[str, Any]:
        return {
            "scan_status": "failed",
            "entity_count": 0,
            "error_code": "structure_scan_failed",
            "can_chat": False,
            "can_edit_plan": False,
            "readiness_reason": "structure_scan_failed",
        }

    monkeypatch.setattr(ProjectPlanStore, "rescan", failed_rescan)
    first = (await client.post(f"/api/v1/projects/{project['id']}/scan-jobs")).json()

    for _ in range(100):
        failed = (
            await client.get(
                f"/api/v1/projects/{project['id']}/scan-jobs/{first['job_id']}"
            )
        ).json()
        if failed["status"] == "failed":
            break
        await asyncio.sleep(0.01)

    retried_response = await client.post(
        f"/api/v1/projects/{project['id']}/scan-jobs/{first['job_id']}/retry"
    )
    retried = retried_response.json()
    original = (
        await client.get(
            f"/api/v1/projects/{project['id']}/scan-jobs/{first['job_id']}"
        )
    ).json()

    assert retried_response.status_code == 202
    assert retried["job_id"] != first["job_id"]
    assert retried["retry_of_job_id"] == first["job_id"]
    assert retried["attempt"] == 2
    assert original["status"] == "failed"
    assert original["attempt"] == 1


@pytest.mark.asyncio
async def test_scan_job_waits_for_ai_mapping_before_completing(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "waits-for-ai-mapping")
    recorder = _RecordingFacade()
    mapping_started = asyncio.Event()
    allow_mapping_to_finish = asyncio.Event()
    mapping_calls: list[tuple[Path, str]] = []

    async def run_mapping(project_root: Path, project_id: str) -> None:
        mapping_calls.append((project_root, project_id))
        mapping_started.set()
        await allow_mapping_to_finish.wait()

    def static_scan_succeeds(
        _self: MapScanJobCoordinator,
        _store: ProjectPlanStore,
        _job_id: str,
        _cancel_event: threading.Event,
    ) -> dict[str, Any]:
        return {
            "scan_status": "structure_ready",
            "entity_count": 1,
            "progress": {"processed": 1, "remaining": 0},
        }

    def semantic_scan_succeeds(
        _self: MapScanJobCoordinator,
        _store: ProjectPlanStore,
        _job_id: str,
        _cancel_event: threading.Event,
    ) -> dict[str, Any]:
        return {
            "scan_status": "ready",
            "entity_count": 1,
            "progress": {"processed": 1, "remaining": 0},
        }

    monkeypatch.setattr(MapScanJobCoordinator, "_execute_scan", static_scan_succeeds)
    monkeypatch.setattr(
        MapScanJobCoordinator,
        "_execute_semantic_scan",
        semantic_scan_succeeds,
    )

    coordinator = MapScanJobCoordinator(
        owner_instance_id="app-ai-wait",
        facade=recorder,
        mapping_runner=run_mapping,
    )
    started = await coordinator.start(root, "project-ai-wait")

    try:
        await asyncio.wait_for(mapping_started.wait(), timeout=2.0)
    except TimeoutError:
        pytest.fail(f"mapping runner did not start; events={recorder.events!r}")
    during_mapping = await coordinator.status(
        root,
        "project-ai-wait",
        started["job_id"],
    )

    assert during_mapping["status"] == "running"
    assert during_mapping["phase"] == "ai_analysis"
    assert during_mapping["scan_status"] == "structure_ready"
    assert during_mapping["entity_count"] > 0
    assert mapping_calls == [(root, "project-ai-wait")]
    assert not any(
        action == "project_map_scan_job" and status == "completed"
        for action, status, _fields in recorder.events
    )

    allow_mapping_to_finish.set()
    completed = await _wait_for_status(
        coordinator,
        root,
        "project-ai-wait",
        started["job_id"],
        {"completed"},
    )

    assert completed["phase"] == "completed"
    progress_phases = [
        fields["detail"]["phase"]
        for action, status, fields in recorder.events
        if action == "project_map_scan_job" and status == "progress"
    ]
    assert "ai_analysis" in progress_phases
    await coordinator.shutdown()


@pytest.mark.asyncio
async def test_scan_job_ai_failure_preserves_static_semantic_map(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _project(test_workspace, "ai-failure-keeps-map")
    recorder = _RecordingFacade()

    async def fail_mapping(_project_root: Path, _project_id: str) -> None:
        raise RuntimeError("provider_unavailable")

    def static_scan_succeeds(
        _self: MapScanJobCoordinator,
        _store: ProjectPlanStore,
        _job_id: str,
        _cancel_event: threading.Event,
    ) -> dict[str, Any]:
        return {
            "scan_status": "structure_ready",
            "entity_count": 1,
            "progress": {"processed": 1, "remaining": 0},
        }

    monkeypatch.setattr(MapScanJobCoordinator, "_execute_scan", static_scan_succeeds)

    coordinator = MapScanJobCoordinator(
        owner_instance_id="app-ai-failure",
        facade=recorder,
        mapping_runner=fail_mapping,
    )
    started = await coordinator.start(root, "project-ai-failure")
    failed = await _wait_for_status(
        coordinator,
        root,
        "project-ai-failure",
        started["job_id"],
        {"failed"},
    )

    assert failed["phase"] == "ai_analysis", recorder.events
    assert failed["error_code"] == "ai_mapping_failed"
    assert failed["scan_status"] == "structure_ready"
    assert failed["entity_count"] > 0
    assert not any(
        action == "project_map_scan_job" and status == "completed"
        for action, status, _fields in recorder.events
    )
    await coordinator.shutdown()
