"""Prepare candidate workspaces from authoritative map execution snapshots."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from bridle.agent.container.boundary import compute_boundary_fingerprint
from bridle.agent.container.candidate_contract import (
    CandidateExecutionRequest,
    CandidateSubmission,
    SubmissionValidation,
    compute_patches,
)
from bridle.agent.container.candidate_path_guard import (
    existing_candidate_root,
    module_execution_root,
    validate_candidate_rel,
    validate_safe_id,
)
from bridle.agent.container.image_identity import require_immutable_image_reference
from bridle.agent.container.workset import MapInterfaceContract, MapWorksetInput
from bridle.agent.container.workspace import ContainerWorkspaceBuilder, ContainerWorkspaceResult
from bridle.logging.facade import LoggingFacade, get_logging_facade


@dataclass(frozen=True)
class CandidateSetup:
    candidate_id: str
    request: CandidateExecutionRequest
    workspace: ContainerWorkspaceResult
    boundary_fingerprint: str
    module_id: str
    module_root: Path
    map_snapshot: dict[str, Any]


class CandidateExecutionService:
    """Build candidate directories and contracts from map execution snapshots."""

    def __init__(
        self,
        project_root: str | Path,
        *,
        image_ref: str | None = None,
        facade: LoggingFacade | None = None,
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self._image_ref = (
            (image_ref or "").strip()
            or os.environ.get("BRIDLE_AGENT_IMAGE_DIGEST", "").strip()
            or os.environ.get("BRIDLE_AGENT_IMAGE", "").strip()
        )
        self._facade = facade or get_logging_facade()

    def freeze_submission(self, setup: CandidateSetup) -> CandidateSubmission:
        """Freeze current baseline and candidate trees under a monotonic revision."""
        base_hashes = self._tree_hashes(setup.workspace.baseline_dir)
        candidate_hashes = self._tree_hashes(setup.workspace.project_dir)
        changed_paths, _ = compute_patches(
            base_hashes=base_hashes,
            candidate_hashes=candidate_hashes,
            write_set=list(setup.request.write_set),
        )
        directory = self._submission_directory(setup)
        directory.mkdir(parents=True, exist_ok=True)
        revision = self._next_revision(directory)
        base_tree_hash = self._tree_hash(base_hashes)
        candidate_tree_hash = self._tree_hash(candidate_hashes)
        identity = {
            "candidate_id": setup.candidate_id,
            "revision": revision,
            "base_tree_hash": base_tree_hash,
            "candidate_tree_hash": candidate_tree_hash,
        }
        identity_hash = hashlib.sha256(self._canonical_json(identity).encode("utf-8")).hexdigest()
        submission = CandidateSubmission(
            submission_id=f"submission-{revision}-{identity_hash[:16]}",
            candidate_id=setup.candidate_id,
            revision=revision,
            base_map_seq=setup.request.base_map_seq,
            boundary_fingerprint=setup.boundary_fingerprint,
            image_version=setup.request.image_version,
            base_tree_hash=base_tree_hash,
            candidate_tree_hash=candidate_tree_hash,
            changed_paths=tuple(changed_paths),
            base_hashes=tuple(sorted(base_hashes.items())),
            candidate_hashes=tuple(sorted(candidate_hashes.items())),
        )
        target = directory / f"{revision:08d}-{submission.submission_id}.json"
        temporary = target.with_name(f".{target.name}.tmp-{uuid.uuid4().hex}")
        try:
            temporary.write_text(
                json.dumps(submission.to_dict(), ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        self._log_submission("candidate_submission.freeze", "completed", setup, submission)
        return submission

    def validate_submission(
        self,
        setup: CandidateSetup,
        submission: CandidateSubmission,
    ) -> SubmissionValidation:
        """Recompute immutable identities before verification or publication."""
        if (
            submission.candidate_id != setup.candidate_id
            or submission.base_map_seq != setup.request.base_map_seq
            or submission.boundary_fingerprint != setup.boundary_fingerprint
            or submission.image_version != setup.request.image_version
        ):
            result = SubmissionValidation("invalid", "candidate_submission_identity_changed")
        elif self._tree_hash(self._tree_hashes(setup.workspace.baseline_dir)) != submission.base_tree_hash:
            result = SubmissionValidation("invalid", "candidate_baseline_changed")
        elif (
            self._tree_hash(self._tree_hashes(setup.workspace.project_dir))
            != submission.candidate_tree_hash
        ):
            result = SubmissionValidation("invalid", "candidate_submission_changed")
        else:
            result = SubmissionValidation("valid")
        self._log_submission(
            "candidate_submission.validate",
            "completed" if result.status == "valid" else "failed",
            setup,
            submission,
            error_code=result.error_code,
        )
        return result

    def load_submission(self, setup: CandidateSetup, submission_id: str) -> CandidateSubmission:
        validate_safe_id(submission_id, field="submission_id")
        for path in sorted(self._submission_directory(setup).glob("*.json")):
            payload = json.loads(path.read_text(encoding="utf-8"))
            if str(payload.get("submission_id")) != submission_id:
                continue
            submission = CandidateSubmission.from_dict(payload)
            self._log_submission("candidate_submission.load", "completed", setup, submission)
            return submission
        self._facade.info_event(
            "candidate_submission.load",
            "failed",
            trace_id=setup.request.run_id,
            project_id=str(self.project_root),
            error_code="candidate_submission_not_found",
            detail={"candidate_id": setup.candidate_id, "submission_id": submission_id},
        )
        raise FileNotFoundError("candidate_submission_not_found")

    @staticmethod
    def _tree_hashes(root: Path) -> dict[str, str]:
        if not root.is_dir():
            return {}
        return {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*"))
            if path.is_file()
        }

    @classmethod
    def _tree_hash(cls, hashes: dict[str, str]) -> str:
        return hashlib.sha256(cls._canonical_json(hashes).encode("utf-8")).hexdigest()

    @staticmethod
    def _canonical_json(payload: dict[str, Any]) -> str:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _next_revision(directory: Path) -> int:
        revisions: list[int] = []
        for path in directory.glob("*.json"):
            try:
                revisions.append(int(path.name.split("-", 1)[0]))
            except ValueError:
                continue
        return max(revisions, default=0) + 1

    def _submission_directory(self, setup: CandidateSetup) -> Path:
        return self.project_root / ".bridle" / "candidate-submissions" / setup.candidate_id

    def _log_submission(
        self,
        action: str,
        status: str,
        setup: CandidateSetup,
        submission: CandidateSubmission,
        *,
        error_code: str | None = None,
    ) -> None:
        self._facade.info_event(
            action,
            status,
            trace_id=setup.request.run_id,
            project_id=str(self.project_root),
            error_code=error_code,
            detail={
                "candidate_id": submission.candidate_id,
                "submission_id": submission.submission_id,
                "revision": submission.revision,
                "changed_path_count": len(submission.changed_paths),
            },
        )

    def prepare_from_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        run_id: str,
        readonly_files: list[str] | None = None,
        candidate_id: str | None = None,
        network_allowed: bool = False,
        timeout_seconds: int = 300,
        base_map_seq: int = 0,
    ) -> CandidateSetup:
        if snapshot.get("error_code"):
            raise ValueError(f"{snapshot['error_code']}: {snapshot.get('detail')}")

        module_id = str(snapshot["module_id"])
        node_id = str(snapshot["node_id"])
        image_version = require_immutable_image_reference(self._image_ref)
        fingerprint = compute_boundary_fingerprint(
            module_id=module_id,
            implementation_entities=list(snapshot.get("implementation_entities") or []),
            test_entities=list(snapshot.get("test_entities") or []),
            interfaces=list(snapshot.get("interfaces") or []),
            readonly_files=list(readonly_files or []),
            test_dir=snapshot.get("test_dir"),
        )
        identity = self._canonical_json(
            {
                "base_map_seq": int(base_map_seq),
                "boundary_fingerprint": fingerprint,
                "image_version": image_version,
                "node_id": node_id,
            }
        )
        stable_candidate_id = f"cand-{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:20]}"
        cid = validate_safe_id(
            candidate_id or stable_candidate_id,
            field="candidate_id",
        )

        impl_files = tuple(entity["path"] for entity in snapshot.get("implementation_entities") or [])
        test_files = tuple(entity["path"] for entity in snapshot.get("test_entities") or [])
        test_commands = tuple(str(item) for item in snapshot.get("test_commands") or [] if str(item).strip())

        contracts: tuple[MapInterfaceContract, ...] = tuple(
            MapInterfaceContract(
                interface_id=str(item["interface_id"]),
                from_module=str(item["from_module"]),
                to_module=str(item["to_module"]),
                file_path=str(item["file_path"]),
                contract_hash=str(item["contract_hash"]),
                entity_version=str(item.get("entity_version") or item["contract_hash"]),
            )
            for item in snapshot.get("interfaces") or []
        )

        workset = MapWorksetInput(
            module_id=module_id,
            node_id=node_id,
            implementation_files=impl_files,
            test_files=test_files,
            test_commands=test_commands,
            interface_contracts=contracts,
            readonly_context=tuple(readonly_files or []),
            test_dir=snapshot.get("test_dir"),
        )
        workspace_builder = ContainerWorkspaceBuilder(self.project_root)
        workspace = workspace_builder.build_candidate_workspace(
            candidate_id=cid,
            module_id=module_id,
            run_id=run_id,
            node_id=node_id,
            workset=workset,
        )
        request = CandidateExecutionRequest(
            candidate_id=cid,
            run_id=run_id,
            node_id=node_id,
            project_root=self.project_root,
            base_map_seq=base_map_seq,
            write_set=tuple(workspace.write_set),
            read_set=tuple(workspace.read_set),
            readonly_files=tuple(workspace.readonly_files),
            tests=tuple(test_commands),
            timeout_seconds=timeout_seconds,
            network_allowed=network_allowed,
            module_id=module_id,
            boundary_fingerprint=fingerprint,
            image_version=image_version,
        )
        request.validate()
        workspace_builder.persist_candidate_request(workspace, request)
        return CandidateSetup(
            candidate_id=cid,
            request=request,
            workspace=workspace,
            boundary_fingerprint=fingerprint,
            module_id=module_id,
            module_root=workspace.module_root,
            map_snapshot=snapshot,
        )

    @staticmethod
    def execution_spec(
        setup: CandidateSetup,
        *,
        materialized_at: str,
    ) -> dict[str, Any]:
        """Return the bounded node-owned reference needed to reuse one candidate."""
        return {
            "candidate_id": setup.candidate_id,
            "candidate_workspace_ref": setup.workspace.candidate_rel,
            "boundary_fingerprint": setup.boundary_fingerprint,
            "read_set": list(setup.request.read_set),
            "write_set": list(setup.request.write_set),
            "readonly_files": list(setup.request.readonly_files),
            "test_commands": list(setup.request.tests),
            "image_digest": setup.request.image_version,
            "materialized_at": materialized_at,
            "base_map_seq": setup.request.base_map_seq,
            "module_id": setup.module_id,
            "node_id": setup.request.node_id,
            "network_allowed": setup.request.network_allowed,
            "timeout_seconds": setup.request.timeout_seconds,
        }

    @staticmethod
    def _is_immutable_image_reference(value: str) -> bool:
        return bool(
            re.fullmatch(r"sha256:[0-9a-fA-F]{64}", value)
            or re.fullmatch(r"\S+@sha256:[0-9a-fA-F]{64}", value)
        )

    @staticmethod
    def candidate_id_from_execution_spec(
        spec: object,
        *,
        expected_node_id: str,
    ) -> str:
        """Validate the persisted identity without touching the candidate filesystem."""
        if not isinstance(spec, dict):
            raise ValueError("execution_spec_required")
        candidate_id = validate_safe_id(
            str(spec.get("candidate_id") or ""),
            field="candidate_id",
        )
        node_id = str(spec.get("node_id") or "")
        if node_id != expected_node_id:
            raise ValueError("execution_spec_node_mismatch")
        module_id = validate_safe_id(
            str(spec.get("module_id") or ""),
            field="module_id",
        )
        candidate_rel = validate_candidate_rel(
            str(spec.get("candidate_workspace_ref") or "")
        )
        if candidate_rel != f"candidates/{candidate_id}" or not module_id:
            raise ValueError("execution_spec_candidate_mismatch")
        if not CandidateExecutionService._is_immutable_image_reference(
            str(spec.get("image_digest") or "")
        ):
            raise ValueError("execution_spec_image_not_immutable")
        if not str(spec.get("boundary_fingerprint") or ""):
            raise ValueError("execution_spec_boundary_required")
        return candidate_id

    def load_execution_spec(
        self,
        spec: object,
        *,
        expected_node_id: str,
        run_id: str,
    ) -> CandidateSetup:
        """Load one pre-materialized candidate after validating its bounded manifest."""
        started = time.perf_counter()
        candidate_id = self.candidate_id_from_execution_spec(
            spec,
            expected_node_id=expected_node_id,
        )
        assert isinstance(spec, dict)
        module_id = str(spec["module_id"])
        root = existing_candidate_root(self.project_root, module_id, candidate_id)
        manifest_path = root / "workspace-manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (
                manifest.get("ready") is not True
                or manifest.get("candidate_id") != candidate_id
                or manifest.get("module_id") != module_id
                or manifest.get("node_id") != expected_node_id
                or not isinstance(manifest.get("candidate_request"), dict)
            ):
                raise ValueError("execution_spec_manifest_mismatch")
            persisted_request = CandidateExecutionRequest.from_dict(
                manifest["candidate_request"]
            )
            persisted_request.validate()
            configured_image = self._image_ref.strip()
            if not self._is_immutable_image_reference(configured_image):
                raise ValueError("execution_spec_image_configuration_invalid")
            expected = {
                "base_map_seq": int(spec.get("base_map_seq", -1)),
                "boundary_fingerprint": str(spec.get("boundary_fingerprint") or ""),
                "candidate_id": candidate_id,
                "image_version": str(spec.get("image_digest") or ""),
                "module_id": module_id,
                "node_id": expected_node_id,
                "read_set": tuple(str(item) for item in spec.get("read_set") or []),
                "readonly_files": tuple(
                    str(item) for item in spec.get("readonly_files") or []
                ),
                "tests": tuple(str(item) for item in spec.get("test_commands") or []),
                "write_set": tuple(str(item) for item in spec.get("write_set") or []),
            }
            actual = {
                key: getattr(persisted_request, key)
                for key in expected
            }
            if actual != expected or configured_image != expected["image_version"]:
                raise ValueError("execution_spec_manifest_mismatch")
            if persisted_request.project_root.resolve() != self.project_root:
                raise ValueError("execution_spec_project_mismatch")
            request = replace(persisted_request, run_id=run_id)
            request.validate()
            workspace = ContainerWorkspaceResult(
                root=root,
                manifest_path=manifest_path,
                project_dir=root / "project",
                baseline_dir=root / "baseline",
                output_dir=root / "output",
                diagnostics_dir=root / "diagnostics",
                module_root=module_execution_root(self.project_root, module_id),
                candidate_rel=f"candidates/{candidate_id}",
                write_set=list(request.write_set),
                read_set=list(request.read_set),
                readonly_files=list(request.readonly_files),
            )
            if not workspace.project_dir.is_dir() or not workspace.baseline_dir.is_dir():
                raise ValueError("execution_spec_workspace_missing")
        except Exception as exc:
            safe_spec = spec if isinstance(spec, dict) else {}
            self._facade.info_event(
                "candidate_execution_spec.load",
                "failed",
                trace_id=run_id,
                error_code=str(getattr(exc, "error_code", type(exc).__name__)),
                detail={
                    "candidate_id": candidate_id,
                    "boundary_fingerprint": str(
                        safe_spec.get("boundary_fingerprint") or ""
                    ),
                    "image_digest": str(safe_spec.get("image_digest") or ""),
                    "result": "failed",
                    "module_id": module_id,
                    "node_id": expected_node_id,
                },
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            raise
        setup = CandidateSetup(
            candidate_id=candidate_id,
            request=request,
            workspace=workspace,
            boundary_fingerprint=request.boundary_fingerprint,
            module_id=module_id,
            module_root=workspace.module_root,
            map_snapshot={},
        )
        self._facade.info_event(
            "candidate_execution_spec.load",
            "completed",
            trace_id=run_id,
            detail={
                "candidate_id": candidate_id,
                "boundary_fingerprint": setup.boundary_fingerprint,
                "image_digest": request.image_version,
                "result": "loaded",
                "module_id": module_id,
                "node_id": expected_node_id,
                "read_count": len(request.read_set),
                "write_count": len(request.write_set),
            },
            duration_ms=int((time.perf_counter() - started) * 1000),
        )
        return setup

    def prepare(
        self,
        *,
        run_id: str,
        node: dict[str, Any],
        base_map_seq: int,
        readonly_files: list[str],
        interface_rows: list[dict[str, Any]] | None = None,
        candidate_id: str | None = None,
        network_allowed: bool = False,
        timeout_seconds: int = 300,
        map_snapshot: dict[str, Any] | None = None,
    ) -> CandidateSetup:
        if candidate_id is not None:
            validate_safe_id(candidate_id, field="candidate_id")
        if map_snapshot is None:
            raise ValueError("module_execution_snapshot_required")
        return self.prepare_from_snapshot(
            map_snapshot,
            run_id=run_id,
            readonly_files=readonly_files,
            candidate_id=candidate_id,
            network_allowed=network_allowed,
            timeout_seconds=timeout_seconds,
            base_map_seq=base_map_seq,
        )
