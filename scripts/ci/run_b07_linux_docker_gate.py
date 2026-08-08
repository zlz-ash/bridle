#!/usr/bin/env python3
"""Fail-closed entry point for the B07 real Linux Docker gate."""
from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

LOGGER = logging.getLogger("bridle.b07_linux_docker_gate")

_IMMUTABLE_IMAGE_REF = re.compile(
    r"^(?:sha256:[0-9a-fA-F]{64}|\S+@sha256:[0-9a-fA-F]{64})$"
)
_IMAGE_ID = re.compile(r"^sha256:[0-9a-fA-F]{64}$")
_GITHUB_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_SESSION_ID = re.compile(r"^[A-Za-z0-9._-]+$")

_REQUIRED_IMAGE_ENV = (
    "BRIDLE_AGENT_IMAGE_DIGEST",
    "BRIDLE_WORKER_IMAGE_DIGEST",
    "BRIDLE_DIND_IMAGE",
    "BRIDLE_PROBE_IMAGE",
)
_REAL_DOCKER_TESTS = (
    "backend/tests/agent/container/test_docker_integration.py",
    "backend/tests/agent/container/test_dind_boundary_isolation.py",
)


class B07LinuxGateError(RuntimeError):
    """Raised when a mandatory B07 gate condition is not proven."""

    def __init__(self, error_code: str, *, detail: str = "") -> None:
        self.error_code = error_code
        self.detail = detail
        super().__init__(f"{error_code}: {detail}" if detail else error_code)


@dataclass(frozen=True)
class GateResult:
    evidence_dir: Path
    review_image_id: str


def _require_image_references(environ: Mapping[str, str]) -> dict[str, str]:
    references: dict[str, str] = {}
    for env_name in _REQUIRED_IMAGE_ENV:
        reference = str(environ.get(env_name, "")).strip()
        if not reference:
            raise B07LinuxGateError("b07_image_reference_required", detail=env_name)
        if not _IMMUTABLE_IMAGE_REF.fullmatch(reference):
            raise B07LinuxGateError(
                "b07_image_reference_not_immutable",
                detail=f"{env_name}={reference}",
            )
        references[env_name] = reference
    return references


def _require_identity_environment(environ: Mapping[str, str]) -> tuple[str, str]:
    source_digest = str(environ.get("BRIDLE_REVIEW_SOURCE_DIGEST", "")).strip()
    if not _IMAGE_ID.fullmatch(source_digest):
        raise B07LinuxGateError("b07_source_digest_required")
    github_sha = str(environ.get("GITHUB_SHA", "")).strip()
    if not _GITHUB_SHA.fullmatch(github_sha):
        raise B07LinuxGateError("b07_github_sha_required")
    return source_digest, github_sha


def _evidence_session_dir(repo_root: Path, evidence_root: Path, session_id: str) -> Path:
    runtime_root = (repo_root / ".ai-dev-runtime").resolve()
    resolved_evidence_root = evidence_root.resolve()
    try:
        resolved_evidence_root.relative_to(runtime_root)
    except ValueError as exc:
        raise B07LinuxGateError(
            "b07_evidence_path_outside_runtime",
            detail=str(resolved_evidence_root),
        ) from exc
    if not _SESSION_ID.fullmatch(session_id):
        raise B07LinuxGateError("b07_evidence_session_id_invalid", detail=session_id)
    session_dir = resolved_evidence_root / session_id
    try:
        session_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise B07LinuxGateError(
            "b07_evidence_session_exists",
            detail=str(session_dir),
        ) from exc
    return session_dir


def _invoke(
    run: Callable[..., subprocess.CompletedProcess[str]],
    argv: list[str],
    *,
    error_code: str,
    timeout: int,
    **kwargs,
) -> subprocess.CompletedProcess[str]:
    try:
        return run(argv, timeout=timeout, check=False, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise B07LinuxGateError(error_code, detail=type(exc).__name__) from exc


def _inspect_local_images(
    references: Mapping[str, str],
    *,
    run: Callable[..., subprocess.CompletedProcess[str]],
    repo_root: Path,
) -> dict[str, str]:
    image_ids: dict[str, str] = {}
    for env_name, reference in references.items():
        result = _invoke(
            run,
            ["docker", "image", "inspect", "--format", "{{.Id}}", reference],
            error_code="b07_local_image_unavailable",
            timeout=20,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
        )
        image_id = (result.stdout or "").strip()
        if result.returncode != 0:
            raise B07LinuxGateError(
                "b07_local_image_unavailable",
                detail=f"{env_name}={reference}",
            )
        if not _IMAGE_ID.fullmatch(image_id):
            raise B07LinuxGateError(
                "b07_local_image_identity_invalid",
                detail=f"{env_name}={reference}",
            )
        image_ids[env_name] = image_id
        LOGGER.info(
            "b07_local_image_verified env=%s reference=%s image_id=%s",
            env_name,
            reference,
            image_id,
        )
    return image_ids


def execute_gate(
    repo_root: Path,
    evidence_root: Path,
    *,
    environ: Mapping[str, str] | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    which: Callable[[str], str | None] | None = None,
    platform_name: str | None = None,
    python_executable: str | None = None,
    session_id: str | None = None,
) -> GateResult:
    """Run the mandatory Linux Docker tests and validate trusted evidence."""
    resolved_repo = repo_root.resolve()
    source_env = dict(os.environ if environ is None else environ)
    run_process = subprocess.run if run is None else run
    find_executable = shutil.which if which is None else which
    current_platform = sys.platform if platform_name is None else platform_name
    python = sys.executable if python_executable is None else python_executable

    if not current_platform.startswith("linux"):
        raise B07LinuxGateError("b07_linux_required", detail=current_platform)
    references = _require_image_references(source_env)
    source_digest, github_sha = _require_identity_environment(source_env)
    if find_executable("docker") is None:
        raise B07LinuxGateError("b07_docker_cli_unavailable")

    evidence_dir = _evidence_session_dir(
        resolved_repo,
        evidence_root,
        session_id or f"b07-{uuid.uuid4().hex}",
    )
    LOGGER.info("b07_gate_started repo=%s evidence_dir=%s", resolved_repo, evidence_dir)

    daemon = _invoke(
        run_process,
        ["docker", "info", "--format", "{{.ServerVersion}}"],
        error_code="b07_docker_daemon_unavailable",
        timeout=10,
        cwd=str(resolved_repo),
        capture_output=True,
        text=True,
    )
    if daemon.returncode != 0 or not (daemon.stdout or "").strip():
        raise B07LinuxGateError("b07_docker_daemon_unavailable")
    LOGGER.info("b07_docker_daemon_verified version=%s", (daemon.stdout or "").strip())

    image_ids = _inspect_local_images(references, run=run_process, repo_root=resolved_repo)
    review_image_id = image_ids["BRIDLE_AGENT_IMAGE_DIGEST"]

    gate_env = dict(source_env)
    gate_env.pop("BRIDLE_FORCE_SUBPROCESS_WORKER", None)
    gate_env.update(
        {
            "BRIDLE_RUN_DOCKER_TESTS": "1",
            "BRIDLE_WORKER_DOCKER_SANDBOX": "1",
            "BRIDLE_AGENT_IMAGE": references["BRIDLE_AGENT_IMAGE_DIGEST"],
            "BRIDLE_WORKER_IMAGE": references["BRIDLE_WORKER_IMAGE_DIGEST"],
            "BRIDLE_REVIEW_IMAGE_DIGEST": review_image_id,
            "BRIDLE_DOCKER_EVIDENCE_DIR": str(evidence_dir),
            "BRIDLE_CONTROLLER_IPC_DIR": str(evidence_dir / "controller-ipc"),
        }
    )

    test_command = [
        python,
        str(resolved_repo / "scripts" / "ci" / "trusted_test_runner.py"),
        str(resolved_repo),
        str(resolved_repo),
        "--",
        "-q",
        *_REAL_DOCKER_TESTS,
    ]
    LOGGER.info("b07_real_docker_tests_started targets=%s", ",".join(_REAL_DOCKER_TESTS))
    test_result = _invoke(
        run_process,
        test_command,
        error_code="b07_real_tests_failed",
        timeout=7200,
        cwd=str(resolved_repo),
        env=gate_env,
        text=True,
    )
    if test_result.returncode != 0:
        raise B07LinuxGateError(
            "b07_real_tests_failed",
            detail=f"exit_code={test_result.returncode}",
        )
    LOGGER.info("b07_real_docker_tests_finished exit_code=0")

    evidence_command = [
        python,
        str(resolved_repo / "scripts" / "ci" / "run_docker_gate.py"),
        str(resolved_repo),
        str(evidence_dir),
        "--source-digest",
        source_digest,
        "--image-digest",
        review_image_id,
        "--github-sha",
        github_sha,
    ]
    evidence_result = _invoke(
        run_process,
        evidence_command,
        error_code="b07_evidence_validation_failed",
        timeout=120,
        cwd=str(resolved_repo),
        env=gate_env,
        text=True,
    )
    if evidence_result.returncode != 0:
        raise B07LinuxGateError(
            "b07_evidence_validation_failed",
            detail=f"exit_code={evidence_result.returncode}",
        )
    LOGGER.info(
        "b07_gate_passed evidence_dir=%s review_image_id=%s",
        evidence_dir,
        review_image_id,
    )
    return GateResult(evidence_dir=evidence_dir, review_image_id=review_image_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo_root", type=Path)
    parser.add_argument("evidence_root", type=Path)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        execute_gate(args.repo_root, args.evidence_root)
    except B07LinuxGateError as exc:
        LOGGER.error("b07_gate_failed error_code=%s detail=%s", exc.error_code, exc.detail)
        return 1
    except Exception:
        LOGGER.exception("b07_gate_failed error_code=b07_gate_unexpected")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
