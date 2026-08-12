"""Task 2.2 — structural blind spots."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from bridle.features.project_map.store import ProjectPlanStore

pytestmark = pytest.mark.usefixtures("test_workspace")


def _write(workspace: Path, rel: str, content: str) -> None:
    target = workspace / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _blind_spots(store: ProjectPlanStore) -> list[dict]:
    connection = sqlite3.connect(store.database_path)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "SELECT id, kind, file_path, range, status, source, detail FROM map_blind_spots"
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def test_only_unresolved_internal_import_and_dynamic_dispatch_create_blind_spots(
    test_workspace: Path,
) -> None:
    """Known stdlib, external, and src-root imports stay out of the human-review pipeline."""
    _write(test_workspace, "backend/src/pkg/__init__.py", "")
    _write(test_workspace, "backend/src/pkg/known.py", "VALUE = 1\n")
    _write(
        test_workspace,
        "backend/src/pkg/dyn.py",
        (
            "import json\n"
            "from fastapi import FastAPI\n"
            "from pkg.known import VALUE\n"
            "from pkg.missing import thing\n"
            "import mod\n\n\n"
            "def run(name):\n"
            "    return getattr(mod, name)()\n"
        ),
    )

    store = ProjectPlanStore(test_workspace, project_id="blind-spots")
    store.initialize()

    spots = _blind_spots(store)
    kinds = {
        s["kind"]
        for s in spots
        if s["source"] == "static" and s["status"] in ("open", "routed", "deferred")
    }
    assert "dynamic_dispatch" in kinds
    assert "unresolved_ref" in kinds
    unresolved = next(s for s in spots if s["kind"] == "unresolved_ref")
    detail = json.loads(unresolved["detail"])
    assert detail.get("module") == "pkg.missing"
    unresolved_modules = {
        json.loads(spot["detail"]).get("module")
        for spot in spots
        if spot["kind"] == "unresolved_ref"
    }
    assert unresolved_modules == {"pkg.missing"}


def test_typescript_bare_and_resolved_relative_imports_are_not_blind_spots(
    test_workspace: Path,
) -> None:
    """Package imports are external facts; only a missing relative module is unresolved."""
    _write(test_workspace, "frontend/src/known.ts", "export const value = 1;\n")
    _write(
        test_workspace,
        "frontend/src/main.ts",
        (
            "import React from 'react';\n"
            "import { value } from './known';\n"
            "import { missing } from './missing';\n"
            "export const result = value + Number(Boolean(React)) + missing;\n"
        ),
    )

    store = ProjectPlanStore(test_workspace, project_id="typescript-blind-spots")
    store.initialize()

    unresolved_modules = {
        json.loads(spot["detail"]).get("module")
        for spot in _blind_spots(store)
        if spot["kind"] == "unresolved_ref"
    }
    assert unresolved_modules == {"./missing"}


def test_static_blind_spot_ids_remain_stable_across_rescan(test_workspace: Path) -> None:
    _write(test_workspace, "pkg/__init__.py", "")
    _write(
        test_workspace,
        "pkg/dyn.py",
        (
            "from pkg.missing import thing\n"
            "from pkg.missing import other\n"
            "import mod\n\n\n"
            "def run(name):\n"
            "    return getattr(mod, name)()\n"
        ),
    )
    store = ProjectPlanStore(test_workspace, project_id="stable-blind-spots")
    store.initialize()

    before = {
        (spot["kind"], spot["file_path"], spot["range"], spot["detail"]): spot["id"]
        for spot in _blind_spots(store)
        if spot["source"] == "static"
    }
    store.rescan()
    after = {
        (spot["kind"], spot["file_path"], spot["range"], spot["detail"]): spot["id"]
        for spot in _blind_spots(store)
        if spot["source"] == "static"
    }

    assert before
    assert len(set(before.values())) == len(before)
    assert after == before


def _seed_open_blind_spots(store: ProjectPlanStore, file_path: str, count: int) -> None:
    with store._connect() as connection:
        for index in range(count):
            connection.execute(
                "INSERT INTO map_blind_spots("
                "id, kind, file_path, range, detail, source, status"
                ") VALUES (?, 'unresolved_ref', ?, NULL, '{}', 'static', 'open')",
                (f"seed-blind-{index}", file_path),
            )


def _open_blind_count(store: ProjectPlanStore) -> int:
    connection = sqlite3.connect(store.database_path)
    try:
        return int(
            connection.execute(
                "SELECT COUNT(*) FROM map_blind_spots WHERE status = 'open'"
            ).fetchone()[0]
        )
    finally:
        connection.close()


def test_semantic_scan_defers_51_blind_spots_in_one_default_run(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default runner defers unclassified blind spots without creating human work."""
    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="batch-51")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    _seed_open_blind_spots(store, "a.py", 51)

    store.run_semantic_scan()

    assert _open_blind_count(store) == 0
    assert int(store._metadata("semantic_scan_remaining") or "0") == 0
    assert int(store._metadata("semantic_scan_processed") or "0") == 51
    assert int(store._metadata("semantic_scan_routed") or "0") == 0
    assert int(store._metadata("semantic_scan_deferred") or "0") == 51
    objections = store.list_arbitration_items()["items"]
    assert objections == []


def test_rescan_supersedes_only_pending_legacy_semantic_scan_arbitration(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="legacy-arbitration-cleanup")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()

    with store._connect() as connection:
        source_id = str(
            connection.execute(
                "SELECT id FROM code_entities WHERE path = 'a.py' OR path LIKE 'a.py::%' "
                "ORDER BY path LIMIT 1"
            ).fetchone()[0]
        )
        for annotation_id, model, annotation_status in (
            ("legacy-pending-annotation", "semantic_scan", "pending"),
            ("legacy-resolved-annotation", "semantic_scan", "active"),
            ("ai-pending-annotation", "test-mapping", "pending"),
        ):
            connection.execute(
                "INSERT INTO semantic_annotations("
                "id, source_id, summary, evidence, model, confidence, file_hash, status"
                ") VALUES (?, ?, ?, '{}', ?, 0.5, ?, ?)",
                (
                    annotation_id,
                    source_id,
                    annotation_id,
                    model,
                    store._file_content_hash("a.py"),
                    annotation_status,
                ),
            )
        for objection_id, annotation_id, status in (
            ("legacy-pending-objection", "legacy-pending-annotation", "pending"),
            ("legacy-resolved-objection", "legacy-resolved-annotation", "resolved"),
            ("ai-pending-objection", "ai-pending-annotation", "pending"),
        ):
            connection.execute(
                "INSERT INTO map_objections("
                "id, objection_type, related_node_ids, evidence, suggested_resolution, annotation_id, status"
                ") VALUES (?, 'semantic_annotation', '[]', '{}', '{}', ?, ?)",
                (objection_id, annotation_id, status),
            )

    result = store.rescan()

    assert result["scan_status"] == "structure_ready"
    with store._connect() as connection:
        objection_statuses = dict(
            connection.execute("SELECT id, status FROM map_objections").fetchall()
        )
        annotation_statuses = dict(
            connection.execute("SELECT id, status FROM semantic_annotations").fetchall()
        )
    assert objection_statuses["legacy-pending-objection"] == "superseded"
    assert annotation_statuses["legacy-pending-annotation"] == "stale"
    assert objection_statuses["legacy-resolved-objection"] == "resolved"
    assert objection_statuses["ai-pending-objection"] == "pending"


@pytest.mark.parametrize("blind_count", [100, 101])
def test_semantic_scan_cumulative_metadata_matches_blind_spot_count(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    blind_count: int,
) -> None:
    """Multi-batch runs report full cumulative processed/deferred totals."""
    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id=f"batch-{blind_count}")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    _seed_open_blind_spots(store, "a.py", blind_count)

    store.run_semantic_scan()

    assert int(store._metadata("semantic_scan_processed") or "0") == blind_count
    assert int(store._metadata("semantic_scan_routed") or "0") == 0
    assert int(store._metadata("semantic_scan_deferred") or "0") == blind_count
    assert store.list_arbitration_items()["items"] == []


def test_semantic_scan_batch_failure_retry_preserves_cumulative_totals(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed middle batch can retry without losing cumulative counters."""
    from bridle.features.project_map.semantic_scan_service import SemanticScanService

    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="batch-fail-mid")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    _seed_open_blind_spots(store, "a.py", 55)
    original_run = SemanticScanService.run
    calls = {"count": 0}

    def flaky_run(self, target_store: ProjectPlanStore) -> dict:
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("batch_two_failed")
        return original_run(self, target_store)

    monkeypatch.setattr(SemanticScanService, "run", flaky_run)

    with pytest.raises(RuntimeError):
        store.run_semantic_scan()

    assert int(store._metadata("semantic_scan_processed") or "0") == 50
    store.run_semantic_scan()
    assert int(store._metadata("semantic_scan_processed") or "0") == 55
    assert int(store._metadata("semantic_scan_routed") or "0") == 0
    assert int(store._metadata("semantic_scan_deferred") or "0") == 55
    assert store.list_arbitration_items()["items"] == []


def test_semantic_scan_logs_each_batch_progress(test_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Batch logs include per-batch and cumulative counters."""
    from .test_treesitter_indexer import _RecordingFacade

    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    facade = _RecordingFacade()
    store = ProjectPlanStore(test_workspace, project_id="batch-logs", facade=facade)
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    _seed_open_blind_spots(store, "a.py", 51)
    store.run_semantic_scan()

    batch_logs = [
        detail
        for action, status, detail in facade.events
        if action == "project_map_semantic_scan" and status == "batch" and detail is not None
    ]
    assert len(batch_logs) == 2
    assert batch_logs[-1]["cumulative_processed"] == 51
    assert batch_logs[-1]["cumulative_routed"] == 0
    assert batch_logs[-1]["cumulative_deferred"] == 51
    completed = next(
        detail
        for action, status, detail in facade.events
        if action == "project_map_semantic_scan" and status == "completed" and detail is not None
    )
    assert completed["cumulative_processed"] == 51


def test_semantic_scan_crash_recovery_preserves_cumulative_totals(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restarting after an interrupted run keeps cumulative processed/deferred totals."""
    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="batch-crash-recover")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    _seed_open_blind_spots(store, "a.py", 51)
    assert store._try_acquire_semantic_scan_lock()
    batch = store._run_semantic_batch()
    with store._connect() as connection:
        store._set_metadata(connection, "semantic_scan_processed", str(batch["processed"]))
        store._set_metadata(connection, "semantic_scan_routed", str(batch["routed"]))
        store._set_metadata(connection, "semantic_scan_deferred", str(batch["deferred"]))
        store._set_metadata(connection, "semantic_scan_remaining", str(batch["remaining"]))

    restarted = ProjectPlanStore.open_existing(test_workspace)
    restarted.initialize()

    assert int(restarted._metadata("semantic_scan_processed") or "0") == 51
    assert int(restarted._metadata("semantic_scan_routed") or "0") == 0
    assert int(restarted._metadata("semantic_scan_deferred") or "0") == 51
    assert _open_blind_count(restarted) == 0
    assert restarted.list_arbitration_items()["items"] == []


def test_semantic_scan_failed_log_includes_cumulative_fields(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failure logs expose cumulative progress fields."""
    from .test_treesitter_indexer import _RecordingFacade

    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    facade = _RecordingFacade()
    store = ProjectPlanStore(test_workspace, project_id="batch-fail-log", facade=facade)
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    _seed_open_blind_spots(store, "a.py", 55)

    def boom(_store: ProjectPlanStore) -> None:
        raise RuntimeError("semantic_failed")

    with pytest.raises(RuntimeError):
        store.run_semantic_scan(executor=boom)

    failed = next(
        detail
        for action, status, detail in facade.events
        if action == "project_map_semantic_scan" and status == "failed" and detail is not None
    )
    assert failed["error_code"] == "RuntimeError"
    assert failed["cumulative_processed"] == 0
    assert failed["cumulative_routed"] == 0
    assert failed["remaining"] == 55
    assert int(store._metadata("semantic_scan_remaining") or "0") == 55


def test_semantic_scan_failed_log_remaining_matches_open_count_after_partial_batch(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failure after the first batch reports remaining open blind spots accurately."""
    from bridle.features.project_map.semantic_scan_service import SemanticScanService

    from .test_treesitter_indexer import _RecordingFacade

    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    facade = _RecordingFacade()
    store = ProjectPlanStore(test_workspace, project_id="batch-fail-remaining", facade=facade)
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    _seed_open_blind_spots(store, "a.py", 55)
    original_run = SemanticScanService.run
    calls = {"count": 0}

    def flaky_run(self, target_store: ProjectPlanStore) -> dict:
        calls["count"] += 1
        if calls["count"] == 1:
            return original_run(self, target_store)
        raise RuntimeError("batch_two_failed")

    monkeypatch.setattr(SemanticScanService, "run", flaky_run)

    with pytest.raises(RuntimeError):
        store.run_semantic_scan()

    failed = next(
        detail
        for action, status, detail in facade.events
        if action == "project_map_semantic_scan" and status == "failed" and detail is not None
    )
    assert failed["remaining"] == 5
    assert int(store._metadata("semantic_scan_remaining") or "0") == 5
    assert _open_blind_count(store) == 5


def test_semantic_scan_failed_batch_retries_without_structure_rescan(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Semantic failure keeps structure and allows retry from failed state."""
    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="batch-retry")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    _seed_open_blind_spots(store, "a.py", 12)

    def boom(_store: ProjectPlanStore) -> None:
        raise RuntimeError("semantic_failed")

    with pytest.raises(RuntimeError):
        store.run_semantic_scan(executor=boom)

    assert store._metadata("semantic_scan_status") == "failed"
    assert store._metadata("scan_status") == "semantic_scanning"

    store.run_semantic_scan()
    assert _open_blind_count(store) == 0
    assert store.list_arbitration_items()["items"] == []


def test_maybe_run_semantic_scan_continues_from_semantic_scanning(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pending semantic work resumes when map is already semantic_scanning."""
    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="batch-continue")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    _seed_open_blind_spots(store, "a.py", 55)
    with store._connect() as connection:
        store._set_metadata(connection, "semantic_scan_status", "pending")
        store._set_map_status(connection, "semantic_scanning", reason="blind_spots_remaining")

    monkeypatch.setattr(
        store,
        "_maybe_run_semantic_scan",
        lambda: ProjectPlanStore._maybe_run_semantic_scan(store),
    )
    store._maybe_run_semantic_scan()

    assert _open_blind_count(store) == 0
    assert int(store._metadata("semantic_scan_remaining") or "0") == 0

