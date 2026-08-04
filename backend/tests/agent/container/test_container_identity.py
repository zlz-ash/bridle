"""Parametrized container identity validation tests."""
from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from bridle.agent.container.container_identity import (
    LABEL_SCHEMA,
    build_container_labels,
    owner_label,
    owner_scoped_project_id,
    project_label,
    validate_container_identity,
)
from bridle.agent.container.runner import ContainerMount, ContainerRequest

_KEEP_ALIVE = ["python", "-m", "bridle.agent.container.entrypoint", "--keep-alive"]
_OWNER_NAMESPACE = "app-instance-owner-1"


def _base_request(test_workspace: Path) -> ContainerRequest:
    mount_a = ContainerMount(
        source=test_workspace / "slot" / "project",
        target="/workspace/project",
        readonly=False,
    )
    mount_b = ContainerMount(
        source=test_workspace / "slot" / "baseline",
        target="/workspace/baseline",
        readonly=True,
    )
    labels = {
        "bridle.schema": "v2",
        "bridle.project": "proj",
        "bridle.owner": _OWNER_NAMESPACE,
        "bridle.module": "mod",
        "bridle.boundary_fp": "fp-1",
        "bridle.image_version": "sha256:abc",
        "bridle.mount_id": "mount1",
    }
    return ContainerRequest(
        name="n1",
        image="bridle-agent:review",
        image_id="sha256:deadbeef",
        run_user="1000",
        network_mode="none",
        mounts=[mount_a, mount_b],
        labels=labels,
        command=_KEEP_ALIVE,
        module_id="mod",
        boundary_fingerprint="fp-1",
        image_version="sha256:abc",
        keep_alive=True,
        read_only_root=True,
        cap_drop=("ALL",),
        security_opt=("no-new-privileges",),
        pids_limit=256,
        memory="512m",
        cpus="1.0",
    )


class TestOwnerScopedContainerIdentity:
    def test_owner_derivations_use_the_exact_namespace(
        self,
        test_workspace: Path,
    ) -> None:
        raw = "app-owner-with-exact-case"
        expected_owner_label = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        expected_project_id = hashlib.sha256(
            f"{test_workspace.resolve()}|{raw}".encode()
        ).hexdigest()

        assert owner_label(raw) == expected_owner_label
        assert owner_scoped_project_id(test_workspace, raw) == expected_project_id
        assert project_label(test_workspace, raw) == expected_project_id[:16]

    def test_project_label_is_isolated_by_owner_namespace(
        self,
        test_workspace: Path,
    ) -> None:
        assert project_label(test_workspace, "app-owner-a") != project_label(
            test_workspace,
            "app-owner-b",
        )

    def test_build_labels_preserves_raw_owner_namespace(
        self,
        test_workspace: Path,
    ) -> None:
        raw = "App-Instance-RAW-Value"
        labels = build_container_labels(
            project_root=test_workspace,
            owner_namespace=raw,
            module_id="mod",
            boundary_fingerprint="fp",
            image_version="sha256:image",
            mounts=[],
        )

        assert LABEL_SCHEMA == "v2"
        assert labels["bridle.schema"] == "v2"
        assert labels["bridle.project"] == project_label(test_workspace, raw)
        assert labels["bridle.owner"] == raw

    @pytest.mark.parametrize("raw", ["", "   "])
    def test_empty_owner_namespace_is_rejected(
        self,
        raw: str,
        test_workspace: Path,
    ) -> None:
        with pytest.raises(ValueError, match="owner_namespace_required"):
            owner_label(raw)
        with pytest.raises(ValueError, match="owner_namespace_required"):
            owner_scoped_project_id(test_workspace, raw)
        with pytest.raises(ValueError, match="owner_namespace_required"):
            project_label(test_workspace, raw)


class TestValidateContainerIdentity:
    def test_mount_order_independent(self, test_workspace: Path) -> None:
        expected = _base_request(test_workspace)
        actual = ContainerRequest(
            name=expected.name,
            image=expected.image,
            image_id=expected.image_id,
            run_user=expected.run_user,
            network_mode=expected.network_mode,
            mounts=list(reversed(expected.mounts)),
            labels=dict(expected.labels),
            command=list(expected.command),
            module_id=expected.module_id,
            boundary_fingerprint=expected.boundary_fingerprint,
            image_version=expected.image_version,
            keep_alive=True,
            read_only_root=True,
            cap_drop=expected.cap_drop,
            security_opt=expected.security_opt,
            pids_limit=expected.pids_limit,
            memory=expected.memory,
            cpus=expected.cpus,
        )
        assert validate_container_identity(expected, actual) == []

    @pytest.mark.parametrize(
        ("mutator", "expected_error"),
        [
            (lambda r: replace(r, image_id="sha256:other"), "image_id_mismatch"),
            (lambda r: replace(r, run_user="0"), "run_user_mismatch"),
            (lambda r: replace(r, read_only_root=False), "read_only_root_mismatch"),
            (lambda r: replace(r, command=["sleep", "9999"]), "command_mismatch"),
            (lambda r: replace(r, network_mode="bridge"), "network_mode_mismatch"),
            (lambda r: replace(r, name="other-name"), "name_mismatch"),
            (lambda r: replace(r, privileged=True), "privileged_mismatch"),
            (lambda r: replace(r, cap_drop=()), "cap_drop_mismatch"),
            (lambda r: replace(r, security_opt=()), "security_opt_mismatch"),
            (lambda r: replace(r, pids_limit=0), "pids_limit_mismatch"),
            (lambda r: replace(r, memory="256m"), "memory_mismatch"),
            (lambda r: replace(r, cpus="2.0"), "cpus_mismatch"),
        ],
    )
    def test_rejects_identity_field_mismatch(
        self,
        test_workspace: Path,
        mutator,
        expected_error: str,
    ) -> None:
        expected = _base_request(test_workspace)
        actual = mutator(expected)
        errors = validate_container_identity(expected, actual)
        assert expected_error in errors

    def test_rejects_duplicate_mount_targets(self, test_workspace: Path) -> None:
        expected = _base_request(test_workspace)
        dup = ContainerMount(source=expected.mounts[0].source, target="/workspace/project", readonly=False)
        actual = replace(expected, mounts=[expected.mounts[0], dup])
        assert "duplicate_mount" in validate_container_identity(expected, actual)

    def test_rejects_missing_image_id_on_inspect(self, test_workspace: Path) -> None:
        expected = _base_request(test_workspace)
        actual = replace(expected, image_id="")
        assert "image_id_missing" in validate_container_identity(expected, actual)

    def test_rejects_owner_namespace_mismatch(self, test_workspace: Path) -> None:
        expected = _base_request(test_workspace)
        actual = replace(
            expected,
            labels={**expected.labels, "bridle.owner": "another-app-owner"},
        )
        assert "label_mismatch:owner" in validate_container_identity(expected, actual)

    def test_rejects_legacy_identity_without_owner(
        self,
        test_workspace: Path,
    ) -> None:
        expected = _base_request(test_workspace)
        legacy_labels = {
            key: value
            for key, value in expected.labels.items()
            if key != "bridle.owner"
        }
        legacy = replace(expected, labels=legacy_labels)

        assert "label_mismatch:owner" in validate_container_identity(expected, legacy)
        assert "label_mismatch:owner" in validate_container_identity(legacy, legacy)
