"""B07 fail-closed container runtime contracts."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from bridle.agent.container import image_identity
from bridle.agent.container.lifecycle import ModuleContainerManager
from bridle.agent.container.runner import (
    ContainerOperationTimeoutError,
    ContainerRequest,
    LocalContainerRuntimeRunner,
)
from tests.agent.container import docker_evidence
from tests.agent.container import test_dind_boundary_isolation as dind_boundary
from tests.helpers.container_runner import FakeContainerRunner

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPT_DIR = REPO_ROOT / "scripts" / "ci"
IMAGE_ID = f"sha256:{'a' * 64}"
NAMED_DIGEST = f"example.invalid/bridle/worker@sha256:{'b' * 64}"


def _load_script(name: str, relative_path: str):
    path = SCRIPT_DIR / relative_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "reference",
    [
        "",
        "bridle-agent",
        "bridle-agent:local",
        "bridle-agent:latest",
        "python:3.12-slim-bookworm",
        "alpine:3.20",
        "docker:24-dind",
    ],
)
def test_image_identity_rejects_mutable_references(reference: str) -> None:
    with pytest.raises(ValueError, match="container_image_reference_not_immutable"):
        image_identity.require_immutable_image_reference(reference)


@pytest.mark.parametrize("reference", [IMAGE_ID, NAMED_DIGEST])
def test_image_identity_accepts_only_explicit_sha256_references(reference: str) -> None:
    assert image_identity.require_immutable_image_reference(reference) == reference


def test_image_identity_fails_closed_when_local_image_is_missing(monkeypatch) -> None:
    class Result:
        returncode = 1
        stdout = ""
        stderr = "No such image"

    monkeypatch.setattr(image_identity.subprocess, "run", lambda *_args, **_kwargs: Result())
    with pytest.raises(RuntimeError, match="container_image_identity_unresolved"):
        image_identity.resolve_image_identity(IMAGE_ID)


def test_local_runtime_uses_pinned_image_without_pull(tmp_path: Path) -> None:
    runner = LocalContainerRuntimeRunner(workspace_root=tmp_path, executable="docker")
    request = ContainerRequest(name="b07-agent", image=IMAGE_ID, role="service")

    command = runner.build_create_command(request)

    assert command[:3] == ["docker", "create", "--pull"]
    assert command[3] == "never"
    assert "--user" in command
    assert command[command.index("--user") + 1] == "1000:1000"
    assert command[-1] == IMAGE_ID


def test_local_runtime_final_layer_rejects_mutable_image_reference(tmp_path: Path) -> None:
    runner = LocalContainerRuntimeRunner(workspace_root=tmp_path, executable="docker")
    request = ContainerRequest(name="mutable-image", image="registry.invalid/agent:latest", role="service")

    with pytest.raises(ValueError, match="container_image_reference_not_immutable"):
        runner.build_create_command(request)


@pytest.mark.parametrize("reference", [IMAGE_ID, NAMED_DIGEST])
def test_local_runtime_final_layer_accepts_immutable_image_reference(
    tmp_path: Path,
    reference: str,
) -> None:
    runner = LocalContainerRuntimeRunner(workspace_root=tmp_path, executable="docker")
    request = ContainerRequest(name="immutable-image", image=reference, role="service")

    command = runner.build_create_command(request)

    assert command[:4] == ["docker", "create", "--pull", "never"]
    assert reference in command


def test_worker_image_requires_explicit_pinned_reference(monkeypatch) -> None:
    worker_sandbox = _load_script("b07_worker_image_contract", "worker_sandbox.py")
    monkeypatch.delenv("BRIDLE_WORKER_IMAGE_DIGEST", raising=False)
    monkeypatch.delenv("BRIDLE_WORKER_IMAGE", raising=False)
    with pytest.raises(RuntimeError, match="worker_image_reference_missing"):
        worker_sandbox.worker_image_ref()

    monkeypatch.setenv("BRIDLE_WORKER_IMAGE", "bridle-worker:latest")
    with pytest.raises(RuntimeError, match="worker_image_reference_not_immutable"):
        worker_sandbox.worker_image_ref()

    monkeypatch.setenv("BRIDLE_WORKER_IMAGE_DIGEST", NAMED_DIGEST)
    assert worker_sandbox.worker_image_ref() == NAMED_DIGEST


def test_production_and_gate_sources_have_no_mutable_image_fallbacks() -> None:
    sources = [
        REPO_ROOT / "backend/src/bridle/agent/container/active_slot.py",
        REPO_ROOT / "scripts/ci/isolated_docker.py",
        REPO_ROOT / "scripts/ci/worker_sandbox.py",
        REPO_ROOT / "backend/tests/agent/container/test_dind_boundary_isolation.py",
    ]
    forbidden = ("alpine:3.20", "python:3.12-slim-bookworm", "docker:24-dind")
    for path in sources:
        text = path.read_text(encoding="utf-8")
        assert not any(reference in text for reference in forbidden), path


def test_real_docker_execution_uses_verified_image_id_not_build_tag() -> None:
    source = (
        REPO_ROOT / "backend/tests/agent/container/test_docker_integration.py"
    ).read_text(encoding="utf-8")

    assert "image = review_agent_image.tag" not in source
    assert source.count("image = review_agent_image.image_digest") == 7


def test_protected_agent_image_declares_fixed_uid_and_gid() -> None:
    dockerfile = (SCRIPT_DIR / "protected" / "agent.Dockerfile").read_text(encoding="utf-8")
    assert "groupadd --gid 1000 bridle" in dockerfile
    assert "useradd" in dockerfile
    assert "--uid 1000" in dockerfile
    assert "--gid 1000" in dockerfile
    assert "USER 1000:1000" in dockerfile


def test_linux_probe_mounts_contracts_readonly() -> None:
    source = (REPO_ROOT / "scripts" / "ci" / "isolated_docker.py").read_text(encoding="utf-8")

    assert '("project", "baseline", "contracts", "output", "diagnostics")' in source
    assert "src={probe_base}/contracts,dst=/workspace/contracts,readonly" in source


def _timeout_manager(tmp_path: Path, runner: FakeContainerRunner):
    owner = "b07-timeout-owner"
    manager = ModuleContainerManager(runner, tmp_path, owner_namespace=owner)
    request = ContainerRequest(
        name="b07-timeout-agent",
        image=IMAGE_ID,
        image_id=IMAGE_ID,
        role="service",
        module_id="b07-module",
        boundary_fingerprint="b07-boundary",
        image_version=IMAGE_ID,
        labels={"bridle.owner": owner},
    )
    record = manager.acquire(request, registry_key="b07-timeout-key").record
    return manager, record


def test_exec_timeout_verifies_identity_then_removes_and_confirms_missing(tmp_path: Path) -> None:
    class TimeoutRunner(FakeContainerRunner):
        def __init__(self, workspace_root: Path) -> None:
            super().__init__(workspace_root=workspace_root)
            self.events: list[str] = []

        def rebuild_request_from_inspect(self, container_id: str):
            self.events.append("identity")
            return super().rebuild_request_from_inspect(container_id)

        def exec(self, container_id: str, command: list[str], *, timeout_seconds: int, environment=None):
            self.events.append("exec")
            raise ContainerOperationTimeoutError(
                "exec timed out",
                operation="exec",
                container_id=container_id,
                timed_out=True,
            )

        def stop(self, container_id: str):
            self.events.append("stop")
            return super().stop(container_id)

        def remove(self, container_id: str) -> None:
            self.events.append("remove")
            super().remove(container_id)

        def inspect(self, container_id: str):
            self.events.append("post_inspect")
            return super().inspect(container_id)

    runner = TimeoutRunner(tmp_path)
    manager, record = _timeout_manager(tmp_path, runner)

    with pytest.raises(ContainerOperationTimeoutError) as exc_info:
        manager.exec_task(
            record,
            command=["python", "-m", "pytest"],
            timeout_seconds=1,
            run_id="b07-timeout",
        )

    assert runner.events == [
        "identity",
        "exec",
        "identity",
        "stop",
        "remove",
        "post_inspect",
    ]
    assert not runner.exists(record.container_id)
    assert exc_info.value.cleanup_diagnostics["status"] == "completed"
    assert exc_info.value.cleanup_diagnostics["post_inspect"] == "not_found"


def test_exec_timeout_identity_mismatch_is_fail_closed_and_stably_reported(tmp_path: Path) -> None:
    class IdentityMismatchRunner(FakeContainerRunner):
        def __init__(self, workspace_root: Path) -> None:
            super().__init__(workspace_root=workspace_root)
            self.identity_reads = 0
            self.stop_calls = 0
            self.remove_calls = 0

        def rebuild_request_from_inspect(self, container_id: str):
            self.identity_reads += 1
            request = super().rebuild_request_from_inspect(container_id)
            if request is not None and self.identity_reads > 1:
                return replace(request, labels={**request.labels, "bridle.owner": "foreign-owner"})
            return request

        def exec(self, container_id: str, command: list[str], *, timeout_seconds: int, environment=None):
            raise ContainerOperationTimeoutError(
                "exec timed out",
                operation="exec",
                container_id=container_id,
                timed_out=True,
            )

        def stop(self, container_id: str):
            self.stop_calls += 1
            return super().stop(container_id)

        def remove(self, container_id: str) -> None:
            self.remove_calls += 1
            super().remove(container_id)

    runner = IdentityMismatchRunner(tmp_path)
    manager, record = _timeout_manager(tmp_path, runner)

    with pytest.raises(ContainerOperationTimeoutError) as exc_info:
        manager.exec_task(
            record,
            command=["python", "-m", "pytest"],
            timeout_seconds=1,
            run_id="b07-timeout-mismatch",
        )

    assert runner.exists(record.container_id)
    assert runner.stop_calls == 0
    assert runner.remove_calls == 0
    assert exc_info.value.cleanup_diagnostics["status"] == "failed"
    assert (
        exc_info.value.cleanup_diagnostics["error_code"]
        == "container_timeout_identity_mismatch"
    )


def test_worker_timeout_cleanup_verifies_label_force_removes_and_confirms_missing(
    monkeypatch,
) -> None:
    worker_sandbox = _load_script("b07_worker_timeout_cleanup", "worker_sandbox.py")
    container_id = "c" * 64
    calls: list[list[str]] = []

    class Result:
        def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    responses = iter(
        [
            Result(
                0,
                json.dumps(
                    {
                        "Id": container_id,
                        "Name": "/bridle-worker-run123",
                        "Config": {"Labels": {"bridle.worker_run_id": "run123"}},
                    }
                ),
            ),
            Result(0),
            Result(0),
            Result(1, stderr=f"No such object: {container_id}"),
        ]
    )

    def fake_run(command: list[str], **_kwargs):
        calls.append(command)
        return next(responses)

    monkeypatch.setattr(worker_sandbox.subprocess, "run", fake_run)
    diagnostics = worker_sandbox._cleanup_timed_out_worker(
        container_name="bridle-worker-run123",
        run_id="run123",
    )

    assert diagnostics["status"] == "completed"
    assert diagnostics["post_inspect"] == "not_found"
    assert calls[1] == ["docker", "stop", "-t", "5", container_id]
    assert calls[2] == ["docker", "rm", "-f", container_id]
    assert calls[3][-1] == container_id


def test_worker_timeout_cleanup_rejects_foreign_identity_without_deleting(monkeypatch) -> None:
    worker_sandbox = _load_script("b07_worker_timeout_mismatch", "worker_sandbox.py")
    calls: list[list[str]] = []

    class Result:
        returncode = 0
        stdout = json.dumps(
            {
                "Id": "d" * 64,
                "Name": "/bridle-worker-run123",
                "Config": {"Labels": {"bridle.worker_run_id": "foreign"}},
            }
        )
        stderr = ""

    def fake_run(command: list[str], **_kwargs):
        calls.append(command)
        return Result()

    monkeypatch.setattr(worker_sandbox.subprocess, "run", fake_run)
    diagnostics = worker_sandbox._cleanup_timed_out_worker(
        container_name="bridle-worker-run123",
        run_id="run123",
    )

    assert diagnostics["status"] == "failed"
    assert diagnostics["error_code"] == "worker_timeout_identity_mismatch"
    assert len(calls) == 1


def _runtime_ownership_primary() -> dict:
    return {
        "attack_uid": 1000,
        "attack_gid": 1000,
        "host_uid": 1001,
        "host_gid": 121,
        "attack_results": [
            {"uid": 1000, "gid": 1000},
            {"uid": 1000, "gid": 1000},
        ],
        "rw_host_ownership": {
            root: {"uid": 1001, "gid": 121}
            for root in ("project", "output", "diagnostics")
        },
    }


def test_evidence_runtime_identity_requires_uid_gid_and_host_rw_ownership() -> None:
    docker_evidence.validate_runtime_identity_and_rw_ownership(
        _runtime_ownership_primary(),
        results_field="attack_results",
    )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda primary: primary.pop("attack_gid"),
        lambda primary: primary["attack_results"][0].pop("gid"),
        lambda primary: primary["rw_host_ownership"]["output"].update({"gid": 999}),
    ],
)
def test_evidence_runtime_identity_rejects_missing_or_wrong_gid(mutate) -> None:
    primary = _runtime_ownership_primary()
    mutate(primary)
    with pytest.raises(docker_evidence.DockerEvidenceError) as exc_info:
        docker_evidence.validate_runtime_identity_and_rw_ownership(
            primary,
            results_field="attack_results",
        )
    assert exc_info.value.error_code == "docker_evidence_primary_invalid"


def test_review_metadata_container_create_paths_disable_implicit_pull() -> None:
    trusted_source = (SCRIPT_DIR / "trusted_harness.py").read_text(encoding="utf-8")
    review_source = (
        REPO_ROOT / "backend/src/bridle/agent/container/review_image.py"
    ).read_text(encoding="utf-8")

    assert (
        '["docker", "create", "--pull", "never", "--name", container_name, image]'
        in trusted_source
    )
    assert '["docker", "create", "--pull", "never", image]' in review_source


def test_dind_outer_and_inner_run_helpers_disable_implicit_pull(monkeypatch) -> None:
    outer_calls: list[list[str]] = []

    def fake_run(args: list[str], *, timeout: int = 60):
        outer_calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(dind_boundary, "_run", fake_run)
    dind_boundary._outer_docker_run(["-d", IMAGE_ID], timeout=12)

    assert outer_calls == [["docker", "run", "--pull", "never", "-d", IMAGE_ID]]

    inner_calls: list[tuple[str, list[str], int]] = []

    def fake_exec(dind_name: str, args: list[str], *, timeout: int = 120):
        inner_calls.append((dind_name, args, timeout))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(dind_boundary, "_docker_exec", fake_exec)
    dind_boundary._inner_docker("bridle-dind-run", ["run", "--rm", IMAGE_ID, "true"], timeout=34)

    assert inner_calls == [
        (
            "bridle-dind-run",
            ["docker", "run", "--pull", "never", "--rm", IMAGE_ID, "true"],
            34,
        )
    ]


def test_dind_cleanup_deletes_only_verified_full_container_id(monkeypatch) -> None:
    container_id = "c" * 64
    calls: list[list[str]] = []

    def fake_run(args: list[str], *, timeout: int = 60):
        calls.append(args)
        if args[:4] == ["docker", "inspect", "--type", "container"]:
            return subprocess.CompletedProcess(args, 0, f"{container_id}\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(dind_boundary, "_run", fake_run)
    dind_boundary._stop_dind_daemon("bridle-dind-run", container_id, "bridle-net-run")

    assert calls == [
        ["docker", "inspect", "--type", "container", "-f", "{{.Id}}", "bridle-dind-run"],
        ["docker", "stop", "-t", "5", container_id],
        ["docker", "rm", container_id],
        ["docker", "network", "rm", "bridle-net-run"],
    ]


@pytest.mark.parametrize(
    ("expected_id", "inspected_id", "message"),
    [
        ("", "d" * 64, "expected full container id unavailable"),
        ("c" * 64, "d" * 64, "container identity mismatch"),
    ],
)
def test_dind_cleanup_refuses_unresolved_or_mismatched_identity(
    monkeypatch,
    expected_id: str,
    inspected_id: str,
    message: str,
) -> None:
    calls: list[list[str]] = []

    def fake_run(args: list[str], *, timeout: int = 60):
        calls.append(args)
        if args[:4] == ["docker", "inspect", "--type", "container"]:
            return subprocess.CompletedProcess(args, 0, f"{inspected_id}\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(dind_boundary, "_run", fake_run)
    with pytest.raises(pytest.fail.Exception, match=message):
        dind_boundary._stop_dind_daemon("bridle-dind-run", expected_id, "bridle-net-run")

    assert calls[-1] == ["docker", "network", "rm", "bridle-net-run"]
    assert not any(command[1:2] in (["stop"], ["rm"]) for command in calls)


def test_dind_not_ready_cleanup_reinspects_then_uses_captured_full_id(monkeypatch, tmp_path: Path) -> None:
    container_id = "e" * 64
    calls: list[list[str]] = []

    monkeypatch.setattr(dind_boundary, "_DIND_BASE_IMAGE", IMAGE_ID)
    monkeypatch.setattr(dind_boundary, "_PROBE_IMAGE", NAMED_DIGEST)
    monkeypatch.setattr(dind_boundary, "_DIND_READY_TIMEOUT_S", 0)

    def fake_run(args: list[str], *, timeout: int = 60):
        calls.append(args)
        if args[:4] == ["docker", "run", "--pull", "never"]:
            return subprocess.CompletedProcess(args, 0, f"{container_id}\n", "")
        if args[:4] == ["docker", "inspect", "--type", "container"]:
            return subprocess.CompletedProcess(args, 0, f"{container_id}\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(dind_boundary, "_run", fake_run)
    with pytest.raises(pytest.fail.Exception, match="dind not ready"):
        dind_boundary._start_dind_daemon("run", tmp_path)

    assert ["docker", "stop", "-t", "5", container_id] in calls
    assert ["docker", "rm", container_id] in calls


def test_dind_start_refuses_deletion_when_run_does_not_return_full_id(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    monkeypatch.setattr(dind_boundary, "_DIND_BASE_IMAGE", IMAGE_ID)
    monkeypatch.setattr(dind_boundary, "_PROBE_IMAGE", NAMED_DIGEST)

    def fake_run(args: list[str], *, timeout: int = 60):
        calls.append(args)
        if args[:4] == ["docker", "run", "--pull", "never"]:
            return subprocess.CompletedProcess(args, 0, "short-id\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(dind_boundary, "_run", fake_run)
    with pytest.raises(pytest.fail.Exception, match="could not resolve full dind container id"):
        dind_boundary._start_dind_daemon("run", tmp_path)

    assert calls[-1] == ["docker", "network", "rm", "bridle-net-run"]
    assert not any(command[1:2] in (["stop"], ["rm"]) for command in calls)
