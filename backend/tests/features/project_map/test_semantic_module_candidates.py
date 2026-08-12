"""Semantic-map module candidates and mock-backed interface candidates."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from bridle.agent.runtime.schemas import MappingProposalSchema
from bridle.features.project_map.semantic_context_service import SemanticCoverageError
from bridle.features.project_map.store import ProjectPlanStore


def _write(workspace: Path, rel: str, content: str) -> None:
    target = workspace / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _insert_execution_node(store: ProjectPlanStore, node_id: str, payload: dict) -> None:
    connection = sqlite3.connect(store.database_path)
    try:
        connection.execute(
            "INSERT INTO plan_nodes(id, node_type, title, goal, payload, status) VALUES (?, ?, ?, ?, ?, ?)",
            (node_id, "code_change", node_id, node_id, json.dumps(payload), "running"),
        )
        connection.commit()
    finally:
        connection.close()


def _all_code_entities(store: ProjectPlanStore, *, page_size: int = 7) -> list[dict]:
    items: list[dict] = []
    cursor: str | None = None
    while True:
        page = store.list_code_entities(cursor=cursor, limit=page_size)
        items.extend(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            return items


def _all_code_relations(store: ProjectPlanStore, *, page_size: int = 7) -> list[dict]:
    items: list[dict] = []
    cursor: str | None = None
    while True:
        page = store.list_code_relations(cursor=cursor, limit=page_size, kinds=None)
        items.extend(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            return items


def _insert_blind_spot(
    store: ProjectPlanStore,
    *,
    spot_id: str,
    file_path: str,
) -> None:
    connection = sqlite3.connect(store.database_path)
    try:
        connection.execute(
            "INSERT INTO map_blind_spots(id, kind, file_path, detail, source, status) "
            "VALUES (?, 'dynamic_dispatch', ?, '{}', 'static', 'open')",
            (spot_id, file_path),
        )
        connection.commit()
    finally:
        connection.close()


def _ai_group_proposal(entities: list[dict]) -> MappingProposalSchema:
    by_module: dict[str, list[str]] = {}
    for entity in entities:
        module = str(entity["path"]).replace("\\", "/").split("/", 1)[0]
        by_module.setdefault(module, []).append(str(entity["id"]))
    groups = [
        {
            "module_id": f"ai-{module}",
            "name": f"AI {module}",
            "member_ids": sorted(member_ids),
            "evidence_entity_ids": [sorted(member_ids)[0]],
            "confidence": 0.9,
        }
        for module, member_ids in sorted(by_module.items())
    ]
    first_id = str(entities[0]["id"])
    return MappingProposalSchema(
        role="mapping",
        terminal_status="completed",
        reason="",
        summary="Grouped every indexed fact into semantic modules.",
        module_groups=groups,
        inferences=[
            {
                "source_id": first_id,
                "summary": "The entrypoint belongs to the root semantic module.",
                "evidence_entity_ids": [first_id],
                "confidence": 0.88,
                "blind_spot_id": None,
            }
        ],
    )


def test_module_candidates_are_generated_from_structure(test_workspace: Path) -> None:
    _write(test_workspace, "core/lib.py", "def value():\n    return 1\n")
    _write(test_workspace, "svc/api.py", "from core.lib import value\n\n\ndef api():\n    return value()\n")

    store = ProjectPlanStore(test_workspace, project_id="semantic-candidates")
    store.initialize()

    candidates = store.list_module_candidates()["items"]
    by_module = {item["module_id"]: item for item in candidates}
    assert {"core", "svc"}.issubset(by_module)
    assert by_module["svc"]["status"] == "candidate"
    assert by_module["svc"]["is_execution_boundary"] is False
    assert {item["file_path"] for item in by_module["svc"]["files"]} == {"svc/api.py"}

    interfaces = store.list_module_interface_candidates()["items"]
    assert interfaces
    iface = interfaces[0]
    assert iface["from_module"] == "core"
    assert iface["to_module"] == "svc"
    assert iface["contract_file_path"].startswith(".bridle/semantic-map/contracts/")
    assert (test_workspace / Path(*iface["contract_file_path"].split("/"))).is_file()
    assert iface["contract_hash"]


def test_only_confirmed_module_candidates_drive_execution_boundary(test_workspace: Path) -> None:
    _write(test_workspace, "core/lib.py", "def value():\n    return 1\n")
    _write(test_workspace, "svc/api.py", "from core.lib import value\n\n\ndef api():\n    return value()\n")

    store = ProjectPlanStore(test_workspace, project_id="semantic-boundary")
    store.initialize()
    svc = next(item for item in store.list_module_candidates()["items"] if item["module_id"] == "svc")
    _insert_execution_node(store, "exec-svc", {"module_id": "svc", "tests": []})

    unconfirmed = store.module_execution_snapshot("exec-svc")
    assert unconfirmed["error_code"] == "module_boundary_unconfirmed"

    confirmed = store.set_module_candidate_status(svc["id"], status="confirmed")
    assert confirmed["is_execution_boundary"] is True

    snapshot = store.module_execution_snapshot("exec-svc")
    assert snapshot.get("error_code") is None
    assert snapshot["module_id"] == "svc"
    assert {item["path"] for item in snapshot["implementation_entities"]} == {"svc/api.py"}


def test_confirmed_interface_candidate_publishes_mock_for_snapshot(test_workspace: Path) -> None:
    _write(test_workspace, "core/lib.py", "def value():\n    return 1\n")
    _write(test_workspace, "svc/api.py", "from core.lib import value\n\n\ndef api():\n    return value()\n")

    store = ProjectPlanStore(test_workspace, project_id="semantic-interface")
    store.initialize()
    svc = next(item for item in store.list_module_candidates()["items"] if item["module_id"] == "svc")
    store.set_module_candidate_status(svc["id"], status="confirmed")
    iface = store.list_module_interface_candidates()["items"][0]

    confirmed = store.set_module_interface_candidate_status(iface["id"], status="confirmed")
    assert confirmed["status"] == "confirmed"

    _insert_execution_node(store, "exec-svc", {"module_id": "svc", "tests": []})
    snapshot = store.module_execution_snapshot("exec-svc")
    assert snapshot.get("error_code") is None
    assert len(snapshot["interfaces"]) == 1
    assert snapshot["interfaces"][0]["file_path"] == confirmed["contract_file_path"]
    assert snapshot["interfaces"][0]["contract_hash"] == confirmed["contract_hash"]


def test_confirmed_interface_candidate_survives_semantic_refresh(test_workspace: Path) -> None:
    _write(test_workspace, "core/lib.py", "def value():\n    return 1\n")
    _write(test_workspace, "svc/api.py", "from core.lib import value\n\n\ndef api():\n    return value()\n")

    store = ProjectPlanStore(test_workspace, project_id="semantic-interface-refresh")
    store.initialize()
    svc = next(item for item in store.list_module_candidates()["items"] if item["module_id"] == "svc")
    store.set_module_candidate_status(svc["id"], status="confirmed")
    iface = store.list_module_interface_candidates()["items"][0]
    confirmed = store.set_module_interface_candidate_status(iface["id"], status="confirmed")
    _insert_execution_node(store, "exec-svc", {"module_id": "svc", "tests": []})

    before_snapshot = store.module_execution_snapshot("exec-svc")
    store.refresh_semantic_map_candidates()
    refreshed = next(
        item for item in store.list_module_interface_candidates()["items"] if item["id"] == confirmed["id"]
    )
    after_snapshot = store.module_execution_snapshot("exec-svc")

    assert refreshed["status"] == "confirmed"
    assert refreshed["contract_hash"] == confirmed["contract_hash"]
    assert before_snapshot["interfaces"] == after_snapshot["interfaces"]
    assert after_snapshot["interfaces"][0]["contract_hash"] == confirmed["contract_hash"]


def test_rejected_interface_candidate_revokes_snapshot_interface(test_workspace: Path) -> None:
    _write(test_workspace, "core/lib.py", "def value():\n    return 1\n")
    _write(test_workspace, "svc/api.py", "from core.lib import value\n\n\ndef api():\n    return value()\n")

    store = ProjectPlanStore(test_workspace, project_id="semantic-interface-reject")
    store.initialize()
    svc = next(item for item in store.list_module_candidates()["items"] if item["module_id"] == "svc")
    store.set_module_candidate_status(svc["id"], status="confirmed")
    iface = store.list_module_interface_candidates()["items"][0]
    confirmed = store.set_module_interface_candidate_status(iface["id"], status="confirmed")
    contract_path = test_workspace / Path(*confirmed["contract_file_path"].split("/"))
    _insert_execution_node(store, "exec-svc", {"module_id": "svc", "tests": []})

    assert len(store.module_execution_snapshot("exec-svc")["interfaces"]) == 1
    rejected = store.set_module_interface_candidate_status(iface["id"], status="rejected")
    rejected_snapshot = store.module_execution_snapshot("exec-svc")
    assert rejected["status"] == "rejected"
    assert rejected_snapshot["interfaces"] == []
    assert contract_path.is_file()

    store.refresh_semantic_map_candidates()
    refreshed_rejected = next(
        item for item in store.list_module_interface_candidates()["items"] if item["id"] == iface["id"]
    )
    refreshed_artifact = next(
        item
        for item in store.list_interface_contract_artifacts()["items"]
        if item["interface_candidate_id"] == iface["id"]
    )
    assert refreshed_rejected["status"] == "rejected"
    assert refreshed_artifact["status"] == "rejected"
    assert store.module_execution_snapshot("exec-svc")["interfaces"] == []

    reconfirmed = store.set_module_interface_candidate_status(iface["id"], status="confirmed")
    reconfirmed_snapshot = store.module_execution_snapshot("exec-svc")
    assert reconfirmed["status"] == "confirmed"
    assert len(reconfirmed_snapshot["interfaces"]) == 1


def test_stale_interface_candidate_does_not_leak_to_snapshot(test_workspace: Path) -> None:
    _write(test_workspace, "core/lib.py", "def value():\n    return 1\n")
    _write(test_workspace, "svc/api.py", "from core.lib import value\n\n\ndef api():\n    return value()\n")

    store = ProjectPlanStore(test_workspace, project_id="semantic-interface-stale")
    store.initialize()
    svc = next(item for item in store.list_module_candidates()["items"] if item["module_id"] == "svc")
    store.set_module_candidate_status(svc["id"], status="confirmed")
    iface = store.list_module_interface_candidates()["items"][0]
    confirmed = store.set_module_interface_candidate_status(iface["id"], status="confirmed")
    _insert_execution_node(store, "exec-svc", {"module_id": "svc", "tests": []})
    assert len(store.module_execution_snapshot("exec-svc")["interfaces"]) == 1

    _write(test_workspace, "svc/api.py", "def api():\n    return 2\n")
    store.refresh_code_paths(["svc/api.py"])
    refreshed_svc = next(item for item in store.list_module_candidates()["items"] if item["module_id"] == "svc")
    store.set_module_candidate_status(refreshed_svc["id"], status="confirmed")
    stale = next(
        item for item in store.list_module_interface_candidates()["items"] if item["id"] == confirmed["id"]
    )
    snapshot = store.module_execution_snapshot("exec-svc")

    assert stale["status"] == "stale"
    assert snapshot["interfaces"] == []


def test_ai_semantic_map_persists_members_edges_and_inferences_without_mutating_facts(
    test_workspace: Path,
) -> None:
    _write(test_workspace, "core/lib.py", "def value():\n    return 1\n")
    _write(
        test_workspace,
        "svc/api.py",
        "from core.lib import value\n\n\ndef read():\n    return value()\n",
    )
    store = ProjectPlanStore(test_workspace, project_id="ai-semantic-persist")
    store.initialize()

    entities = _all_code_entities(store)
    expected_ids = [str(entity["id"]) for entity in entities]
    relations_before = _all_code_relations(store)
    proposal = _ai_group_proposal(entities)

    result = store.apply_ai_semantic_map(
        proposal.model_dump(mode="json"),
        expected_entity_ids=expected_ids,
        model="test-mapping",
        correlation_id="corr-ai-map",
        job_id="job-ai-map",
    )

    assert result["status"] == "ready"
    assert result["coverage"] == {
        "expected": len(expected_ids),
        "covered": len(expected_ids),
        "missing": [],
        "duplicates": [],
        "unexpected": [],
    }

    reopened = ProjectPlanStore(test_workspace, project_id="ai-semantic-persist")
    reopened.ensure_schema()
    candidate_envelope = reopened.list_module_candidates()
    ai_candidates = [
        candidate
        for candidate in candidate_envelope["items"]
        if candidate.get("source") == "ai"
    ]
    covered_ids = [
        entity_id
        for candidate in ai_candidates
        for entity_id in candidate["member_entity_ids"]
    ]
    assert sorted(covered_ids) == sorted(expected_ids)
    assert len(covered_ids) == len(set(covered_ids))
    assert candidate_envelope["edges"]

    annotations = reopened.list_semantic_annotations(limit=100)
    ai_annotations = [
        annotation
        for annotation in annotations["items"]
        if annotation.get("model") == "test-mapping"
    ]
    assert ai_annotations
    assert ai_annotations[0]["confidence"] > 0
    assert ai_annotations[0]["evidence"]["source"] == "ai"
    assert ai_annotations[0]["evidence"]["evidence_entity_ids"]
    assert _all_code_relations(reopened) == relations_before


def test_ai_semantic_map_coverage_mismatch_rolls_back_and_preserves_static_map(
    test_workspace: Path,
) -> None:
    _write(test_workspace, "core/a.py", "def first():\n    return 1\n")
    _write(test_workspace, "svc/b.py", "def second():\n    return 2\n")
    store = ProjectPlanStore(test_workspace, project_id="ai-semantic-rollback")
    store.initialize()

    entities = _all_code_entities(store)
    expected_ids = [str(entity["id"]) for entity in entities]
    baseline_candidates = store.list_module_candidates()
    baseline_relations = _all_code_relations(store)
    invalid = _ai_group_proposal(entities).model_dump(mode="json")
    invalid["module_groups"][0]["member_ids"] = invalid["module_groups"][0]["member_ids"][:-1]

    with pytest.raises(SemanticCoverageError):
        store.apply_ai_semantic_map(
            invalid,
            expected_entity_ids=expected_ids,
            model="test-mapping",
            correlation_id="corr-ai-map-invalid",
            job_id="job-ai-map-invalid",
        )

    assert store.list_module_candidates() == baseline_candidates
    assert _all_code_relations(store) == baseline_relations


def test_ai_semantic_map_normalizes_generated_blind_spot_source_to_planned_owner(
    test_workspace: Path,
) -> None:
    _write(test_workspace, "core/a.py", "def first():\n    return 1\n")
    _write(test_workspace, "svc/b.py", "def second():\n    return 2\n")
    store = ProjectPlanStore(test_workspace, project_id="ai-blind-spot-normalized")
    store.initialize()

    entities = _all_code_entities(store)
    owner_id = next(
        str(entity["id"])
        for entity in entities
        if str(entity["path"]).replace("\\", "/").split("::", 1)[0] == "core/a.py"
    )
    spot_id = "blind-spot-owned-by-core"
    _insert_blind_spot(store, spot_id=spot_id, file_path="core/a.py")
    proposal = _ai_group_proposal(entities).model_dump(mode="json")
    proposal["inferences"] = [
        {
            "source_id": "infer-blind-spot-owned-by-core",
            "summary": "Resolve the planned dynamic dispatch blind spot.",
            "evidence_entity_ids": [owner_id],
            "confidence": 0.9,
            "blind_spot_id": spot_id,
        }
    ]

    result = store.apply_ai_semantic_map(
        proposal,
        expected_entity_ids=[str(entity["id"]) for entity in entities],
        expected_blind_spot_owners={spot_id: owner_id},
        model="test-mapping",
        correlation_id="corr-normalized-source",
        job_id="job-normalized-source",
    )

    assert result["status"] == "ready"
    annotations = store.list_semantic_annotations(limit=100)["items"]
    ai_annotation = next(item for item in annotations if item.get("model") == "test-mapping")
    assert ai_annotation["source_id"] == owner_id
    connection = sqlite3.connect(store.database_path)
    try:
        status = connection.execute(
            "SELECT status FROM map_blind_spots WHERE id = ?",
            (spot_id,),
        ).fetchone()[0]
    finally:
        connection.close()
    assert status == "resolved"


def test_ai_semantic_map_rejects_missing_blind_spot_classification_atomically(
    test_workspace: Path,
) -> None:
    _write(test_workspace, "core/a.py", "def first():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="ai-blind-spot-missing-decision")
    store.initialize()

    entities = _all_code_entities(store)
    owner_id = str(entities[0]["id"])
    spot_id = "blind-spot-missing-decision"
    _insert_blind_spot(store, spot_id=spot_id, file_path="core/a.py")
    proposal = _ai_group_proposal(entities).model_dump(mode="json")

    with pytest.raises(ValueError, match="blind spot classification coverage mismatch"):
        store.apply_ai_semantic_map(
            proposal,
            expected_entity_ids=[str(entity["id"]) for entity in entities],
            expected_blind_spot_owners={spot_id: owner_id},
            model="test-mapping",
            correlation_id="corr-missing-decision",
            job_id="job-missing-decision",
        )

    with store._connect() as connection:
        assert connection.execute(
            "SELECT status FROM map_blind_spots WHERE id = ?", (spot_id,)
        ).fetchone()[0] == "open"
        assert connection.execute("SELECT COUNT(*) FROM map_objections").fetchone()[0] == 0


def test_ai_semantic_map_dismisses_not_map_relevant_blind_spot_without_arbitration(
    test_workspace: Path,
) -> None:
    _write(test_workspace, "core/a.py", "def first():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="ai-blind-spot-dismissed")
    store.initialize()

    entities = _all_code_entities(store)
    owner_id = str(entities[0]["id"])
    spot_id = "blind-spot-not-map-relevant"
    _insert_blind_spot(store, spot_id=spot_id, file_path="core/a.py")
    proposal = _ai_group_proposal(entities).model_dump(mode="json")
    proposal["blind_spot_decisions"] = [
        {
            "blind_spot_id": spot_id,
            "disposition": "not_map_relevant",
            "reason": "This dynamic detail does not change the project map.",
            "evidence_entity_ids": [owner_id],
            "confidence": 0.94,
        }
    ]

    result = store.apply_ai_semantic_map(
        proposal,
        expected_entity_ids=[str(entity["id"]) for entity in entities],
        expected_blind_spot_owners={spot_id: owner_id},
        model="test-mapping",
        correlation_id="corr-dismissed",
        job_id="job-dismissed",
    )

    assert result["dismissed_blind_spots"] == 1
    assert result["human_review_blind_spots"] == 0
    with store._connect() as connection:
        assert connection.execute(
            "SELECT status FROM map_blind_spots WHERE id = ?", (spot_id,)
        ).fetchone()[0] == "dismissed"
        assert connection.execute("SELECT COUNT(*) FROM map_objections").fetchone()[0] == 0


def test_ai_semantic_map_routes_only_explicit_needs_human_decision(
    test_workspace: Path,
) -> None:
    _write(test_workspace, "core/a.py", "def first():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="ai-blind-spot-needs-human")
    store.initialize()

    entities = _all_code_entities(store)
    owner_id = str(entities[0]["id"])
    spot_id = "blind-spot-needs-human"
    _insert_blind_spot(store, spot_id=spot_id, file_path="core/a.py")
    proposal = _ai_group_proposal(entities).model_dump(mode="json")
    proposal["blind_spot_decisions"] = [
        {
            "blind_spot_id": spot_id,
            "disposition": "needs_human",
            "reason": "Two map ownership interpretations remain equally supported.",
            "evidence_entity_ids": [owner_id],
            "confidence": 0.61,
        }
    ]

    result = store.apply_ai_semantic_map(
        proposal,
        expected_entity_ids=[str(entity["id"]) for entity in entities],
        expected_blind_spot_owners={spot_id: owner_id},
        model="test-mapping",
        correlation_id="corr-needs-human",
        job_id="job-needs-human",
    )

    assert result["dismissed_blind_spots"] == 0
    assert result["human_review_blind_spots"] == 1
    with store._connect() as connection:
        assert connection.execute(
            "SELECT status FROM map_blind_spots WHERE id = ?", (spot_id,)
        ).fetchone()[0] == "routed"
        objection = connection.execute(
            "SELECT evidence, suggested_resolution FROM map_objections WHERE status = 'pending'"
        ).fetchone()
        annotation = connection.execute(
            "SELECT model, confidence, summary FROM semantic_annotations WHERE status = 'pending'"
        ).fetchone()
    assert objection is not None
    assert json.loads(objection["evidence"])["blind_spot_id"] == spot_id
    assert json.loads(objection["suggested_resolution"])["summary"] == (
        "Two map ownership interpretations remain equally supported."
    )
    assert annotation["model"] == "test-mapping"
    assert annotation["confidence"] == pytest.approx(0.61)


def test_ai_semantic_map_rolls_back_candidate_writes_when_annotation_insert_fails(
    test_workspace: Path,
) -> None:
    _write(test_workspace, "core/a.py", "def first():\n    return 1\n")
    _write(test_workspace, "svc/b.py", "def second():\n    return 2\n")
    store = ProjectPlanStore(test_workspace, project_id="ai-semantic-write-rollback")
    store.initialize()

    entities = _all_code_entities(store)
    owner_id = str(entities[0]["id"])
    proposal = _ai_group_proposal(entities).model_dump(mode="json")
    proposal["inferences"] = [
        {
            "source_id": owner_id,
            "summary": "Trigger an injected annotation persistence failure.",
            "evidence_entity_ids": [owner_id],
            "confidence": 0.9,
            "blind_spot_id": None,
        }
    ]
    baseline_candidates = store.list_module_candidates()
    with store._connect() as connection:
        baseline_counts = {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in (
                "semantic_map_runs",
                "semantic_evidence_bundles",
                "semantic_module_members",
                "semantic_annotations",
            )
        }
        connection.execute(
            "CREATE TRIGGER fail_test_ai_annotation "
            "BEFORE INSERT ON semantic_annotations "
            "WHEN NEW.model = 'test-mapping-write-rollback' "
            "BEGIN SELECT RAISE(ABORT, 'injected annotation failure'); END"
        )

    with pytest.raises(sqlite3.IntegrityError, match="injected annotation failure"):
        store.apply_ai_semantic_map(
            proposal,
            expected_entity_ids=[str(entity["id"]) for entity in entities],
            model="test-mapping-write-rollback",
            correlation_id="corr-write-rollback",
            job_id="job-write-rollback",
        )

    assert store.list_module_candidates() == baseline_candidates
    with store._connect() as connection:
        after_counts = {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in baseline_counts
        }
    assert after_counts == baseline_counts


@pytest.mark.parametrize("failure_kind", ["unplanned_spot", "wrong_owner", "unknown_source"])
def test_ai_semantic_map_rejects_invalid_blind_spot_resolution_atomically(
    test_workspace: Path,
    failure_kind: str,
) -> None:
    _write(test_workspace, "core/a.py", "def first():\n    return 1\n")
    _write(test_workspace, "svc/b.py", "def second():\n    return 2\n")
    store = ProjectPlanStore(test_workspace, project_id=f"ai-blind-spot-{failure_kind}")
    store.initialize()

    entities = _all_code_entities(store)
    entity_by_file = {
        str(entity["path"]).replace("\\", "/").split("::", 1)[0]: str(entity["id"])
        for entity in entities
    }
    owner_id = entity_by_file["core/a.py"]
    other_id = entity_by_file["svc/b.py"]
    spot_id = "blind-spot-owned-by-core"
    _insert_blind_spot(store, spot_id=spot_id, file_path="core/a.py")
    proposal = _ai_group_proposal(entities).model_dump(mode="json")
    inference = {
        "source_id": owner_id,
        "summary": "Resolve the planned dynamic dispatch blind spot.",
        "evidence_entity_ids": [owner_id],
        "confidence": 0.9,
        "blind_spot_id": spot_id,
    }
    if failure_kind == "unplanned_spot":
        inference["blind_spot_id"] = "blind-spot-not-in-context"
    elif failure_kind == "wrong_owner":
        inference["source_id"] = other_id
        inference["evidence_entity_ids"] = [other_id]
    else:
        inference["source_id"] = "missing-entity"
    proposal["inferences"] = [inference]
    baseline_candidates = store.list_module_candidates()

    with pytest.raises((SemanticCoverageError, ValueError)):
        store.apply_ai_semantic_map(
            proposal,
            expected_entity_ids=[str(entity["id"]) for entity in entities],
            expected_blind_spot_owners={spot_id: owner_id},
            model="test-mapping",
            correlation_id=f"corr-{failure_kind}",
            job_id=f"job-{failure_kind}",
        )

    connection = sqlite3.connect(store.database_path)
    try:
        status = connection.execute(
            "SELECT status FROM map_blind_spots WHERE id = ?",
            (spot_id,),
        ).fetchone()[0]
    finally:
        connection.close()
    assert status == "open"
    assert store.list_module_candidates() == baseline_candidates
