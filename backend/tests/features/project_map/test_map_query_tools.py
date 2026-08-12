"""Task 3 — map query tools, mapping role isolation, semantic annotation validation."""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from bridle.agent.runtime.role_policy import RuntimeRolePolicy
from bridle.api.errors import ForbiddenError, ValidationError
from bridle.features.project_map.patch_schemas import PlanPatchSchema
from bridle.features.project_map.store import ProjectPlanStore
from bridle.features.workspace.overview_service import WorkspaceOverviewService

pytestmark = pytest.mark.usefixtures("test_workspace")


def _write(workspace: Path, rel: str, content: str) -> None:
    target = workspace / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _file_hash(workspace: Path, rel: str) -> str:
    return hashlib.sha256((workspace / rel).read_bytes()).hexdigest()


def _open_seed(store: ProjectPlanStore) -> str:
    spots = store.map_blind_spots(status="open", max_nodes=5)["items"]
    assert spots, "fixture should produce at least one open blind spot"
    return spots[0]["id"]


def test_mapping_role_rejects_execute_plan_node() -> None:
    with pytest.raises(ForbiddenError) as error:
        RuntimeRolePolicy.require("mapping", "execute_plan_node")
    assert error.value.api_error.code == "role_capability_denied"


def test_mapping_manifest_allows_annotation_not_code_patch() -> None:
    manifest = RuntimeRolePolicy.manifest("mapping")
    assert manifest["propose_semantic_annotation"]["allowed"] is True
    assert manifest["execute_plan_node"]["allowed"] is False
    assert manifest["read_project_map"]["allowed"] is True


def test_read_map_layer_routes_isolated_plan_semantic_and_code_queries(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(
        test_workspace,
        "alpha/stream.py",
        "from beta.helper import frame_limit\n\ndef max_incomplete_event_size():\n    return frame_limit()\n",
    )
    _write(
        test_workspace,
        "beta/helper.py",
        "def frame_limit():\n    return 1024\n",
    )
    store = ProjectPlanStore(test_workspace, project_id="layer-query")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    with store._connect() as connection:
        store._set_map_status(connection, "ready", reason="test_ready")
    store.patch(
        PlanPatchSchema.model_validate(
            {
                "add_nodes": [
                    {
                        "id": "plan-stream",
                        "title": "Handle stream framing",
                        "goal": "Implement bounded event framing",
                    }
                ]
            }
        )
    )
    store.refresh_semantic_map_candidates()

    source_id = WorkspaceOverviewService._entity_id(
        "function",
        "alpha/stream.py",
        symbol="max_incomplete_event_size",
    )
    candidate = store.list_module_candidates(status="candidate")["items"][0]
    with store._connect() as connection:
        connection.execute(
            "INSERT OR REPLACE INTO semantic_module_members(candidate_id, entity_id, evidence) "
            "VALUES (?, ?, ?)",
            (candidate["id"], source_id, '{"source":"contract-test"}'),
        )
    plan_overview = store.read_map_layer(layer="plan", mode="overview")
    assert plan_overview["layer"] == "plan"
    assert plan_overview["plan_node_count"] == 1
    assert "code_entity_count" not in plan_overview
    assert "semantic_module_count" not in plan_overview
    assert store.read_map_layer(
        layer="plan",
        mode="node",
        node_id="plan-stream",
    )["id"] == "plan-stream"
    assert [
        item["id"]
        for item in store.read_map_layer(
            layer="plan",
            mode="search",
            query="stream framing",
        )["items"]
    ] == ["plan-stream"]

    code_overview = store.read_map_layer(layer="code", mode="overview")
    assert code_overview["layer"] == "code"
    assert code_overview["code_entity_count"] >= 2
    assert "plan_node_count" not in code_overview
    assert "semantic_module_count" not in code_overview
    code_search = store.read_map_layer(
        layer="code",
        mode="search",
        query="max_incomplete_event_size",
    )
    assert code_search["layer"] == "code"
    assert [item["id"] for item in code_search["items"]] == [source_id]
    assert store.read_map_layer(
        layer="code",
        mode="node",
        node_id=source_id,
    )["id"] == source_id

    semantic_overview = store.read_map_layer(layer="semantic", mode="overview")
    assert semantic_overview["layer"] == "semantic"
    assert semantic_overview["semantic_module_count"] >= 2
    assert "plan_node_count" not in semantic_overview
    assert "code_entity_count" not in semantic_overview
    modules = [
        item for item in semantic_overview["items"] if item["node_type"] == "module"
    ]
    assert modules
    module = next(item for item in modules if item["id"] == candidate["id"])
    assert module["member_count"] == 1
    assert semantic_overview["edges"]
    semantic_node = store.read_map_layer(
        layer="semantic",
        mode="node",
        node_id=module["id"],
    )
    assert semantic_node["id"] == module["id"]
    assert semantic_node["edges"]
    detail_edge_ids: list[str] = []
    detail_member_ids: list[str] = []
    detail_cursor = None
    while True:
        detail_page = store.read_map_layer(
            layer="semantic",
            mode="node",
            node_id=module["id"],
            cursor=detail_cursor,
            limit=1,
        )
        detail_size = (
            len(detail_page["members"])
            + len(detail_page["files"])
            + len(detail_page["edges"])
        )
        assert detail_size <= 1
        detail_member_ids.extend(item["entity_id"] for item in detail_page["members"])
        detail_edge_ids.extend(item["id"] for item in detail_page["edges"])
        detail_cursor = detail_page["next_cursor"]
        if detail_cursor is None:
            break
    assert source_id in detail_member_ids
    assert {edge["id"] for edge in semantic_node["edges"]} <= set(detail_edge_ids)
    semantic_module_search = store.read_map_layer(
        layer="semantic",
        mode="search",
        query=module["name"],
    )
    assert module["id"] in {item["id"] for item in semantic_module_search["items"]}
    semantic_member_search = store.read_map_layer(
        layer="semantic",
        mode="search",
        query=source_id,
    )
    assert module["id"] in {item["id"] for item in semantic_member_search["items"]}

    store.propose_semantic_annotation(
        source_id=source_id,
        summary="controls incomplete network event framing",
        evidence={"path": "alpha/stream.py"},
        model="test",
        confidence=0.95,
        file_hash=_file_hash(test_workspace, "alpha/stream.py"),
        risk="low",
    )
    semantic_search = store.read_map_layer(
        layer="semantic",
        mode="search",
        query="network event",
    )
    assert semantic_search["layer"] == "semantic"
    annotations = [
        item for item in semantic_search["items"] if item["node_type"] == "annotation"
    ]
    assert len(annotations) == 1
    annotation_id = annotations[0]["id"]
    assert store.read_map_layer(
        layer="semantic",
        mode="node",
        node_id=annotation_id,
    )["id"] == annotation_id

    semantic_ids: list[str] = []
    semantic_edge_ids: list[str] = []
    cursor = None
    while True:
        page = store.read_map_layer(
            layer="semantic",
            mode="overview",
            cursor=cursor,
            limit=1,
        )
        assert len(page["items"]) + len(page["edges"]) <= 1
        semantic_ids.extend(item["id"] for item in page["items"])
        semantic_edge_ids.extend(item["id"] for item in page["edges"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(semantic_ids) == len(set(semantic_ids))
    assert module["id"] in semantic_ids
    assert annotation_id in semantic_ids
    assert {edge["id"] for edge in semantic_overview["edges"]} <= set(semantic_edge_ids)

def test_read_map_layer_rejects_plan_only_modes(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ProjectPlanStore(test_workspace, project_id="invalid-layer-mode")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()

    for layer in ("semantic", "code"):
        for mode in ("children", "subgraph", "execution"):
            with pytest.raises(ValidationError, match="plan layer"):
                store.read_map_layer(layer=layer, mode=mode, node_id="node-1")


def test_map_query_requires_blind_spot_seed_for_mapping(test_workspace: Path) -> None:
    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="map-query")
    store.initialize()

    file_id = WorkspaceOverviewService._entity_id("file", "a.py")
    store.map_neighbors(file_id, max_nodes=5)

    with pytest.raises(ValidationError):
        store.map_blind_spots(require_seed=True)


def test_mapping_rejects_fake_and_resolved_seed(test_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(test_workspace, "a.py", "from missing import x\n\ndef g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="mapping-seed")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    seed_id = _open_seed(store)
    file_id = WorkspaceOverviewService._entity_id("file", "a.py")

    with pytest.raises(ValidationError):
        store.map_get_node(file_id, mapping_seed="fake-seed")

    connection = sqlite3.connect(store.database_path)
    try:
        connection.execute(
            "UPDATE map_blind_spots SET status = 'resolved' WHERE id = ?", (seed_id,)
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(ValidationError):
        store.map_get_node(file_id, mapping_seed=seed_id)


def test_mapping_neighbors_outside_seed_neighborhood_rejected(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(test_workspace, "a.py", "from missing import x\n\ndef g():\n    return 1\n")
    _write(test_workspace, "far.py", "def far():\n    return 2\n")
    store = ProjectPlanStore(test_workspace, project_id="mapping-scope")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    seed_id = _open_seed(store)
    far_id = WorkspaceOverviewService._entity_id("function", "far.py", symbol="far")

    with pytest.raises(ValidationError):
        store.map_neighbors(far_id, max_nodes=5, mapping_seed=seed_id)


def test_mapping_progressive_read_within_seed_neighborhood(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(test_workspace, "a.py", "from missing import x\n\ndef g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="mapping-ok")
    monkeypatch.setattr(store, "_maybe_run_semantic_scan", lambda: None)
    store.initialize()
    seed_id = _open_seed(store)
    fn_id = WorkspaceOverviewService._entity_id("function", "a.py", symbol="g")

    node = store.map_get_node(fn_id, mapping_seed=seed_id)
    assert node["id"] == fn_id
    neighbors = store.map_neighbors(fn_id, max_nodes=10, mapping_seed=seed_id)
    assert all(item["id"] for item in neighbors["items"])


def test_high_confidence_annotation_auto_adopts(test_workspace: Path) -> None:
    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="anno-high")
    store.initialize()
    source = WorkspaceOverviewService._entity_id("function", "a.py", symbol="g")

    result = store.propose_semantic_annotation(
        source_id=source,
        summary="handles increment",
        evidence={"line": 1},
        model="test",
        confidence=0.95,
        file_hash=_file_hash(test_workspace, "a.py"),
        risk="low",
    )
    assert result["decision"] == "auto_adopt"
    assert result["status"] == "active"
    assert "objection_id" not in result


def test_annotation_rejects_bad_hash_and_confidence(test_workspace: Path) -> None:
    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="anno-bad")
    store.initialize()
    source = WorkspaceOverviewService._entity_id("function", "a.py", symbol="g")

    with pytest.raises(ValidationError):
        store.propose_semantic_annotation(
            source_id=source,
            summary="bad hash",
            evidence={},
            model="test",
            confidence=0.5,
            file_hash="stale",
            risk="low",
        )

    with pytest.raises(ValidationError):
        store.propose_semantic_annotation(
            source_id=source,
            summary="bad confidence",
            evidence={},
            model="test",
            confidence=1.5,
            file_hash=_file_hash(test_workspace, "a.py"),
            risk="low",
        )


def test_low_confidence_annotation_goes_to_objection_queue(test_workspace: Path) -> None:
    _write(test_workspace, "a.py", "def g():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="anno-low")
    store.initialize()
    source = WorkspaceOverviewService._entity_id("function", "a.py", symbol="g")

    result = store.propose_semantic_annotation(
        source_id=source,
        summary="maybe side effect",
        evidence={"guess": True},
        model="test",
        confidence=0.5,
        file_hash=_file_hash(test_workspace, "a.py"),
        risk="high",
    )
    assert result["decision"] == "objection"
    assert result["status"] == "pending"
    assert result["objection_id"]

    connection = sqlite3.connect(store.database_path)
    try:
        pending = connection.execute(
            "SELECT COUNT(*) FROM map_objections WHERE status = 'pending'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert int(pending) >= 1
