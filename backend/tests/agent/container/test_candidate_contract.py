"""Regression and contract tests for candidate execution isolation."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from bridle.agent.container.candidate_contract import (
    CandidateExecutionRequest,
    CandidateExecutionResult,
    compute_patches,
    persist_result,
    snapshot_directory_hashes,
    validate_candidate_request,
)
from bridle.agent.container.candidate_service import CandidateExecutionService
from bridle.agent.container.workspace import ContainerWorkspaceBuilder


def _formal_file_hashes(root: Path, rel_paths: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for rel in rel_paths:
        path = root / Path(*rel.split("/"))
        if path.is_file():
            out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def test_candidate_request_round_trips_through_existing_workspace_manifest(
    test_workspace: Path,
) -> None:
    source = test_workspace / "src" / "module.py"
    source.parent.mkdir(parents=True)
    source.write_text("VALUE = 1\n", encoding="utf-8")
    test_file = test_workspace / "tests" / "test_module.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_value():\n    assert True\n", encoding="utf-8")
    setup = CandidateExecutionService(
        test_workspace,
        image_ref=f"sha256:{'a' * 64}",
    ).prepare_from_snapshot(
        {
            "module_id": "mod-roundtrip",
            "node_id": "node-roundtrip",
            "implementation_entities": [
                {"entity_id": "entity-module", "path": "src/module.py"}
            ],
            "test_entities": [
                {"entity_id": "entity-test-module", "path": "tests/test_module.py"}
            ],
            "test_commands": ["python -m pytest tests/test_module.py -q"],
            "interfaces": [],
            "test_dir": "tests",
        },
        run_id="run-roundtrip",
        candidate_id="cand-roundtrip",
        base_map_seq=7,
    )

    manifest = json.loads(setup.workspace.manifest_path.read_text(encoding="utf-8"))
    restored = CandidateExecutionRequest.from_dict(manifest["candidate_request"])

    assert restored == setup.request
    assert restored.project_root == test_workspace.resolve()
    restored.validate()


def test_existing_candidate_execution_spec_loads_without_workspace_rebuild(
    test_workspace: Path,
    monkeypatch,
) -> None:
    source = test_workspace / "src" / "reuse.py"
    source.parent.mkdir(parents=True)
    source.write_text("VALUE = 1\n", encoding="utf-8")
    test_file = test_workspace / "tests" / "test_reuse.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_reuse():\n    assert True\n", encoding="utf-8")
    service = CandidateExecutionService(
        test_workspace,
        image_ref=f"sha256:{'b' * 64}",
    )
    setup = service.prepare_from_snapshot(
        {
            "module_id": "mod-reuse",
            "node_id": "node-reuse",
            "implementation_entities": [
                {"entity_id": "reuse-source", "path": "src/reuse.py"}
            ],
            "test_entities": [
                {"entity_id": "reuse-test", "path": "tests/test_reuse.py"}
            ],
            "test_commands": ["python -m pytest tests/test_reuse.py -q"],
            "interfaces": [],
            "test_dir": "tests",
        },
        run_id="materialize-reuse",
        base_map_seq=9,
    )
    execution_spec = service.execution_spec(
        setup,
        materialized_at="2030-01-01T00:00:00+00:00",
    )

    def fail_if_workspace_is_rebuilt(*_args, **_kwargs):
        raise AssertionError("candidate_workspace_rebuilt")

    monkeypatch.setattr(
        ContainerWorkspaceBuilder,
        "build_candidate_workspace",
        fail_if_workspace_is_rebuilt,
    )
    loaded = service.load_execution_spec(
        execution_spec,
        expected_node_id="node-reuse",
        run_id="attempt-reuse",
    )

    assert loaded.candidate_id == setup.candidate_id
    assert loaded.boundary_fingerprint == setup.boundary_fingerprint
    assert loaded.request.image_version == setup.request.image_version
    assert loaded.request.run_id == "attempt-reuse"
    assert loaded.workspace.project_dir == setup.workspace.project_dir

    tampered_specs = (
        ({"candidate_id": "candidate-tampered"}, "execution_spec_candidate_mismatch"),
        ({"boundary_fingerprint": "boundary-tampered"}, "execution_spec_manifest_mismatch"),
        ({"image_digest": f"sha256:{'c' * 64}"}, "execution_spec_manifest_mismatch"),
    )
    for overrides, error_code in tampered_specs:
        with pytest.raises(ValueError, match=error_code):
            service.load_execution_spec(
                {**execution_spec, **overrides},
                expected_node_id="node-reuse",
                run_id=f"attempt-reuse-{error_code}",
            )


def test_candidate_execution_spec_materializes_under_a_long_project_path(
    test_workspace: Path,
) -> None:
    project_root = test_workspace / "project-with-a-moderately-long-name"
    source = project_root / "src" / "atomic.py"
    source.parent.mkdir(parents=True)
    source.write_text("VALUE = 1\n", encoding="utf-8")
    test_file = project_root / "tests" / "test_atomic.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_atomic():\n    assert True\n", encoding="utf-8")

    setup = CandidateExecutionService(
        project_root,
        image_ref=f"sha256:{'c' * 64}",
    ).prepare_from_snapshot(
        {
            "module_id": "atomic-module",
            "node_id": "atomic-node",
            "implementation_entities": [
                {"entity_id": "atomic-source", "path": "src/atomic.py"}
            ],
            "test_entities": [
                {"entity_id": "atomic-test", "path": "tests/test_atomic.py"}
            ],
            "test_commands": ["python -m pytest tests/test_atomic.py -q"],
            "interfaces": [],
            "test_dir": "tests",
        },
        run_id="node-atomic",
        base_map_seq=1,
    )

    assert setup.workspace.manifest_path.is_file()
    assert setup.request.write_set == (
        "src/atomic.py",
        "tests/test_atomic.py",
    )


class TestCandidateRequestValidation:
    def test_rejects_absolute_paths(self, test_workspace: Path) -> None:
        req = CandidateExecutionRequest(
            candidate_id="cand-1",
            run_id="run-1",
            node_id="n1",
            project_root=test_workspace,
            base_map_seq=1,
            write_set=("/etc/passwd",),
            read_set=(),
            readonly_files=(),
            tests=(),
            timeout_seconds=60,
            network_allowed=False,
        )
        errors = validate_candidate_request(req)
        assert any("absolute" in e for e in errors)

    def test_rejects_parent_traversal(self, test_workspace: Path) -> None:
        req = CandidateExecutionRequest(
            candidate_id="cand-1",
            run_id="run-1",
            node_id="n1",
            project_root=test_workspace,
            base_map_seq=1,
            write_set=("../escape.py",),
            read_set=(),
            readonly_files=(),
            tests=(),
            timeout_seconds=60,
            network_allowed=False,
        )
        errors = validate_candidate_request(req)
        assert any("parent_traversal" in e for e in errors)

    def test_rejects_windows_drive_paths(self, test_workspace: Path) -> None:
        req = CandidateExecutionRequest(
            candidate_id="cand-1",
            run_id="run-1",
            node_id="n1",
            project_root=test_workspace,
            base_map_seq=1,
            write_set=("D:/secret.py",),
            read_set=(),
            readonly_files=(),
            tests=(),
            timeout_seconds=60,
            network_allowed=False,
        )
        errors = validate_candidate_request(req)
        assert any("windows_drive" in e for e in errors)

    def test_rejects_empty_candidate_id(self, test_workspace: Path) -> None:
        req = CandidateExecutionRequest(
            candidate_id="",
            run_id="run-1",
            node_id="n1",
            project_root=test_workspace,
            base_map_seq=1,
            write_set=("src/a.py",),
            read_set=(),
            readonly_files=(),
            tests=(),
            timeout_seconds=60,
            network_allowed=False,
        )
        assert "candidate_id_required" in validate_candidate_request(req)

    def test_rejects_invalid_timeout(self, test_workspace: Path) -> None:
        req = CandidateExecutionRequest(
            candidate_id="cand-1",
            run_id="run-1",
            node_id="n1",
            project_root=test_workspace,
            base_map_seq=1,
            write_set=("src/a.py",),
            read_set=(),
            readonly_files=(),
            tests=(),
            timeout_seconds=0,
            network_allowed=False,
        )
        assert "timeout_out_of_range" in validate_candidate_request(req)

    def test_same_candidate_id_resolves_to_one_root(self, test_workspace: Path) -> None:
        req_a = CandidateExecutionRequest(
            candidate_id="reuse-me",
            run_id="run-a",
            node_id="n1",
            project_root=test_workspace,
            base_map_seq=1,
            write_set=("src/a.py",),
            read_set=(),
            readonly_files=(),
            tests=(),
            timeout_seconds=60,
            network_allowed=False,
            module_id="mod-a",
        )
        req_b = CandidateExecutionRequest(
            candidate_id="reuse-me",
            run_id="run-b",
            node_id="n1",
            project_root=test_workspace,
            base_map_seq=2,
            write_set=("src/a.py",),
            read_set=(),
            readonly_files=(),
            tests=(),
            timeout_seconds=60,
            network_allowed=False,
            module_id="mod-a",
        )
        assert req_a.candidate_root == req_b.candidate_root
        candidate_key = hashlib.sha256(b"mod-a\0reuse-me").hexdigest()[:24]
        assert req_a.candidate_root == (
            test_workspace / ".bridle" / "runtime" / "c" / candidate_key
        )


class TestCandidateResultContract:
    def test_result_serializable_roundtrip(self, test_workspace: Path) -> None:
        result = CandidateExecutionResult(
            status="completed",
            changed_paths=("src/a.py",),
            patches=({"path": "src/a.py", "change_type": "modify"},),
            base_hashes={"src/a.py": "aaa"},
            candidate_hashes={"src/a.py": "bbb"},
            test_results=({"command": "echo ok", "exit_code": 0},),
            container={"container_id": "fake-1"},
            diagnostic_path=str(test_workspace / "diag"),
            candidate_id="cand-1",
            base_map_seq=3,
        )
        payload = result.to_dict()
        restored = CandidateExecutionResult.from_dict(payload)
        assert restored.status == "completed"
        assert restored.changed_paths == ("src/a.py",)
        assert json.loads(json.dumps(payload)) == payload

    def test_compute_patches_detects_modify_add_remove(self) -> None:
        base = {"src/old.py": "h1", "src/keep.py": "same"}
        cand = {"src/new.py": "h2", "src/keep.py": "same"}
        changed, patches = compute_patches(
            base_hashes=base,
            candidate_hashes=cand,
            write_set=["src/old.py", "src/new.py", "src/keep.py"],
        )
        assert "src/old.py" in changed
        assert "src/new.py" in changed
        assert "src/keep.py" not in changed
        types = {p["path"]: p["change_type"] for p in patches}
        assert types["src/old.py"] == "remove"
        assert types["src/new.py"] == "add"

    def test_persist_result_writes_under_candidate_root(self, test_workspace: Path) -> None:
        candidate_root = (
            test_workspace / ".bridle" / "runtime" / "modules" / "persist-mod" / "candidates" / "persist-1"
        )
        result = CandidateExecutionResult(
            status="blocked",
            changed_paths=(),
            patches=(),
            base_hashes={},
            candidate_hashes={},
            test_results=(),
            container={},
            diagnostic_path="",
            error_code="test_failed",
            candidate_id="persist-1",
        )
        path = persist_result(result, candidate_root)
        assert path == candidate_root / "result.json"
        loaded = json.loads(path.read_text(encoding="utf-8"))
        assert loaded["error_code"] == "test_failed"

    def test_snapshot_directory_hashes(self, test_workspace: Path) -> None:
        f = test_workspace / "src" / "x.py"
        f.parent.mkdir(parents=True)
        f.write_text("x\n", encoding="utf-8")
        hashes = snapshot_directory_hashes(test_workspace, ["src/x.py", "src/missing.py"])
        assert "src/x.py" in hashes
        assert "src/missing.py" not in hashes
