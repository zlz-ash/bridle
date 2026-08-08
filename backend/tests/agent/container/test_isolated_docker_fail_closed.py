"""Fail-closed cleanup and no-pull contracts for isolated Docker."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "isolated_docker.py"
DIND_HELPER_PATH = REPO_ROOT / "backend" / "tests" / "agent" / "container" / "test_dind_boundary_isolation.py"
EXPECTED_ID = "a" * 64
FOREIGN_ID = "b" * 64
IMAGE_REF = f"registry.invalid/dind@sha256:{'c' * 64}"


def _load_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load(name: str):
    return _load_path(name, SCRIPT_PATH)


def _result(argv: list[str], returncode: int = 0, *, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)


def test_cleanup_uses_verified_full_container_id(monkeypatch) -> None:
    isolated = _load("b07_isolated_cleanup_id")
    calls: list[list[str]] = []

    def fake_run(argv, *, timeout=60):
        del timeout
        command = list(argv)
        calls.append(command)
        if command[:3] == ["docker", "inspect", "--type"]:
            return _result(command, stdout=json.dumps([{"Id": EXPECTED_ID}]))
        return _result(command)

    monkeypatch.setattr(isolated, "_run", fake_run)
    result = isolated.stop_isolated_daemon(
        network="bridle-net-owned",
        dind_name="bridle-dind-owned",
        dind_container_id=EXPECTED_ID,
    )

    assert result.ok
    assert ["docker", "stop", "-t", "5", EXPECTED_ID] in calls
    assert ["docker", "rm", EXPECTED_ID] in calls
    assert ["docker", "stop", "-t", "5", "bridle-dind-owned"] not in calls
    assert ["docker", "rm", "bridle-dind-owned"] not in calls


def test_cleanup_refuses_container_delete_on_identity_mismatch(monkeypatch) -> None:
    isolated = _load("b07_isolated_cleanup_mismatch")
    calls: list[list[str]] = []

    def fake_run(argv, *, timeout=60):
        del timeout
        command = list(argv)
        calls.append(command)
        if command[:3] == ["docker", "inspect", "--type"]:
            return _result(command, stdout=json.dumps([{"Id": FOREIGN_ID}]))
        return _result(command)

    monkeypatch.setattr(isolated, "_run", fake_run)
    result = isolated.stop_isolated_daemon(
        network="bridle-net-owned",
        dind_name="bridle-dind-owned",
        dind_container_id=EXPECTED_ID,
    )

    assert not result.identity_verified
    assert not any(command[:2] in (["docker", "stop"], ["docker", "rm"]) for command in calls)


def test_not_ready_cleanup_uses_id_captured_from_docker_run(monkeypatch) -> None:
    isolated = _load("b07_isolated_not_ready_cleanup")
    calls: list[list[str]] = []
    monkeypatch.setenv("BRIDLE_DIND_IMAGE", IMAGE_REF)
    monkeypatch.setattr(isolated.time, "sleep", lambda _seconds: None)

    def fake_run(argv, *, timeout=60):
        del timeout
        command = list(argv)
        calls.append(command)
        if command[:3] == ["docker", "network", "create"]:
            return _result(command, stdout="bridle-net-owned\n")
        if command[:2] == ["docker", "run"]:
            return _result(command, stdout=EXPECTED_ID + "\n")
        if command[:3] == ["docker", "inspect", "--type"]:
            return _result(command, stdout=json.dumps([{"Id": EXPECTED_ID}]))
        if command[:3] == ["docker", "exec", EXPECTED_ID]:
            return _result(command, returncode=1, stderr="not ready")
        return _result(command)

    monkeypatch.setattr(isolated, "_run", fake_run)
    with pytest.raises(isolated.IsolatedDockerError) as exc_info:
        isolated.start_isolated_daemon(run_id="owned")

    assert exc_info.value.error_code == "isolated_docker_dind_not_ready"
    assert ["docker", "stop", "-t", "5", EXPECTED_ID] in calls
    assert ["docker", "rm", EXPECTED_ID] in calls


def test_worker_and_inner_probe_create_run_never_pull(monkeypatch, tmp_path: Path) -> None:
    isolated = _load("b07_isolated_probe_no_pull")
    calls: list[list[str]] = []
    candidate = tmp_path / "candidate"
    candidate.mkdir()

    def fake_run(argv, *, timeout=60):
        del timeout
        command = list(argv)
        calls.append(command)
        if "image" in command and "inspect" in command:
            return _result(command, stdout=f"sha256:{'d' * 64}\n")
        if "create" in command:
            return _result(command, stdout=EXPECTED_ID + "\n")
        return _result(command)

    monkeypatch.setattr(isolated, "_run", fake_run)
    isolated.verify_worker_docker_access(
        dind_name="bridle-dind-owned",
        network="bridle-net-owned",
        image_ref=f"registry.invalid/agent@sha256:{'d' * 64}",
        worker_image=f"registry.invalid/worker@sha256:{'e' * 64}",
        candidate_host_root=candidate,
    )

    create_or_run = [
        command
        for command in calls
        if command[:2] == ["docker", "run"]
        or ("docker" in command and "create" in command)
    ]
    assert len(create_or_run) == 3
    for command in create_or_run:
        action_index = command.index("run") if "run" in command else command.index("create")
        assert command[action_index + 1 : action_index + 3] == ["--pull", "never"]


def test_dind_test_helper_cleans_failed_start_by_captured_id(monkeypatch, tmp_path: Path) -> None:
    helper = _load_path("b07_dind_helper_failed_start", DIND_HELPER_PATH)
    calls: list[list[str]] = []
    helper._DIND_BASE_IMAGE = IMAGE_REF
    helper._PROBE_IMAGE = f"registry.invalid/probe@sha256:{'d' * 64}"

    def fail(message: str) -> None:
        raise RuntimeError(message)

    def fake_run(argv, *, timeout=60):
        del timeout
        command = list(argv)
        calls.append(command)
        if command[:3] == ["docker", "network", "create"]:
            return _result(command)
        if command[:2] == ["docker", "run"]:
            return _result(command, returncode=1, stdout=EXPECTED_ID + "\n", stderr="start failed")
        if command[:3] == ["docker", "inspect", "--type"]:
            return _result(command, stdout=EXPECTED_ID + "\n")
        return _result(command)

    monkeypatch.setattr(helper, "_run", fake_run)
    monkeypatch.setattr(helper.pytest, "fail", fail)
    candidate = tmp_path / "candidate"
    candidate.mkdir()

    with pytest.raises(RuntimeError, match="dind start failed"):
        helper._start_dind_daemon("failed", candidate)

    assert ["docker", "stop", "-t", "5", EXPECTED_ID] in calls
    assert ["docker", "rm", EXPECTED_ID] in calls
