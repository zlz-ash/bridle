"""Fail-closed contracts for the B07 real Linux Docker gate wrapper."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "run_b07_linux_docker_gate.py"
IMAGE_REFS = {
    "BRIDLE_AGENT_IMAGE_DIGEST": f"registry.invalid/bridle-agent@sha256:{'a' * 64}",
    "BRIDLE_WORKER_IMAGE_DIGEST": f"registry.invalid/bridle-worker@sha256:{'b' * 64}",
    "BRIDLE_DIND_IMAGE": f"docker.invalid/dind@sha256:{'c' * 64}",
    "BRIDLE_PROBE_IMAGE": f"docker.invalid/probe@sha256:{'d' * 64}",
}
IMAGE_IDS = {
    value: f"sha256:{character * 64}"
    for value, character in zip(IMAGE_REFS.values(), "1234", strict=True)
}


def _load_gate():
    spec = importlib.util.spec_from_file_location("bridle_b07_linux_gate", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = _load_gate()


def _env() -> dict[str, str]:
    return {
        **IMAGE_REFS,
        "BRIDLE_REVIEW_SOURCE_DIGEST": f"sha256:{'e' * 64}",
        "GITHUB_SHA": "f" * 40,
    }


class FakeRun:
    def __init__(
        self,
        *,
        trusted_exit: int = 0,
        evidence_exit: int = 0,
        missing_image: str | None = None,
    ) -> None:
        self.trusted_exit = trusted_exit
        self.evidence_exit = evidence_exit
        self.missing_image = missing_image
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(self, argv, **kwargs):
        command = [str(value) for value in argv]
        self.calls.append((command, dict(kwargs)))
        if command[:3] == ["docker", "image", "inspect"]:
            if command[-1] == self.missing_image:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="No such image")
            return subprocess.CompletedProcess(command, 0, stdout=IMAGE_IDS[command[-1]] + "\n", stderr="")
        if command[:2] == ["docker", "info"]:
            return subprocess.CompletedProcess(command, 0, stdout="27.5.1\n", stderr="")
        if any(value.endswith("trusted_test_runner.py") for value in command):
            return subprocess.CompletedProcess(command, self.trusted_exit, stdout="", stderr="")
        if any(value.endswith("run_docker_gate.py") for value in command):
            return subprocess.CompletedProcess(command, self.evidence_exit, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {command}")


def _execute(
    tmp_path: Path,
    *,
    environ: dict[str, str] | None = None,
    run: FakeRun | None = None,
    platform_name: str = "linux",
):
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    evidence_root = repo_root / ".ai-dev-runtime" / "b07-linux-docker-gate"
    fake_run = run or FakeRun()
    result = gate.execute_gate(
        repo_root,
        evidence_root,
        environ=environ or _env(),
        run=fake_run,
        which=lambda executable: f"/usr/bin/{executable}",
        platform_name=platform_name,
        python_executable="python",
        session_id="contract-run",
    )
    return result, fake_run, evidence_root / "contract-run"


def test_gate_rejects_non_linux_before_docker(tmp_path: Path) -> None:
    fake_run = FakeRun()
    with pytest.raises(gate.B07LinuxGateError, match="b07_linux_required"):
        _execute(tmp_path, run=fake_run, platform_name="win32")
    assert fake_run.calls == []


@pytest.mark.parametrize("env_name", sorted(IMAGE_REFS))
def test_gate_requires_each_immutable_local_image(tmp_path: Path, env_name: str) -> None:
    environ = _env()
    environ[env_name] = "mutable:latest"
    with pytest.raises(gate.B07LinuxGateError, match="b07_image_reference_not_immutable"):
        _execute(tmp_path, environ=environ)


@pytest.mark.parametrize("env_name", sorted(IMAGE_REFS))
def test_gate_rejects_missing_image_environment(tmp_path: Path, env_name: str) -> None:
    environ = _env()
    del environ[env_name]
    with pytest.raises(gate.B07LinuxGateError, match="b07_image_reference_required"):
        _execute(tmp_path, environ=environ)


def test_gate_rejects_immutable_image_that_is_not_local(tmp_path: Path) -> None:
    missing = IMAGE_REFS["BRIDLE_PROBE_IMAGE"]
    with pytest.raises(gate.B07LinuxGateError, match="b07_local_image_unavailable"):
        _execute(tmp_path, run=FakeRun(missing_image=missing))


def test_gate_rejects_evidence_outside_ai_dev_runtime(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    with pytest.raises(gate.B07LinuxGateError, match="b07_evidence_path_outside_runtime"):
        gate.execute_gate(
            repo_root,
            tmp_path / "evidence",
            environ=_env(),
            run=FakeRun(),
            which=lambda executable: f"/usr/bin/{executable}",
            platform_name="linux",
            python_executable="python",
            session_id="contract-run",
        )


def test_gate_requires_live_docker_daemon(tmp_path: Path) -> None:
    fake_run = FakeRun()

    def unavailable(argv, **kwargs):
        command = [str(value) for value in argv]
        fake_run.calls.append((command, dict(kwargs)))
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="daemon unavailable")

    with pytest.raises(gate.B07LinuxGateError, match="b07_docker_daemon_unavailable"):
        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        gate.execute_gate(
            repo_root,
            repo_root / ".ai-dev-runtime" / "b07",
            environ=_env(),
            run=unavailable,
            which=lambda executable: f"/usr/bin/{executable}",
            platform_name="linux",
            python_executable="python",
            session_id="contract-run",
        )
    assert len(fake_run.calls) == 1
    assert fake_run.calls[0][0][:2] == ["docker", "info"]


def test_gate_sets_real_test_env_runs_targets_without_pull_and_validates_evidence(tmp_path: Path) -> None:
    result, fake_run, evidence_dir = _execute(tmp_path)
    assert result.evidence_dir == evidence_dir

    trusted_call = next(
        call
        for call in fake_run.calls
        if any(arg.endswith("trusted_test_runner.py") for arg in call[0])
    )
    trusted_argv, trusted_kwargs = trusted_call
    trusted_env = trusted_kwargs["env"]
    assert trusted_env["BRIDLE_RUN_DOCKER_TESTS"] == "1"
    assert trusted_env["BRIDLE_WORKER_DOCKER_SANDBOX"] == "1"
    assert trusted_env["BRIDLE_AGENT_IMAGE"] == IMAGE_REFS["BRIDLE_AGENT_IMAGE_DIGEST"]
    assert trusted_env["BRIDLE_REVIEW_IMAGE_DIGEST"] == IMAGE_IDS[IMAGE_REFS["BRIDLE_AGENT_IMAGE_DIGEST"]]
    assert Path(trusted_env["BRIDLE_DOCKER_EVIDENCE_DIR"]) == evidence_dir
    assert "backend/tests/agent/container/test_docker_integration.py" in trusted_argv
    assert "backend/tests/agent/container/test_dind_boundary_isolation.py" in trusted_argv

    evidence_argv = next(
        call[0]
        for call in fake_run.calls
        if any(arg.endswith("run_docker_gate.py") for arg in call[0])
    )
    assert "--source-digest" in evidence_argv
    assert "--image-digest" in evidence_argv
    assert "--github-sha" in evidence_argv
    assert all(call[:2] != ["docker", "pull"] for call, _kwargs in fake_run.calls)


def test_all_skipped_zero_exit_cannot_pass_without_valid_evidence(tmp_path: Path) -> None:
    with pytest.raises(gate.B07LinuxGateError, match="b07_evidence_validation_failed"):
        _execute(tmp_path, run=FakeRun(trusted_exit=0, evidence_exit=1))


def test_pipeline_invokes_fail_closed_wrapper() -> None:
    payload = json.loads((REPO_ROOT / "pipeline-commands.json").read_text(encoding="utf-8"))
    argv = payload["commands"]["b07-linux-docker-gate"]["argv"]
    assert "scripts/ci/run_b07_linux_docker_gate.py" in argv
    assert "scripts/ci/trusted_test_runner.py" not in argv
    assert ".ai-dev-runtime/b07-linux-docker-gate" in argv
