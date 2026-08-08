"""Test-only container runner implementations."""
from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from bridle.agent.container.runner import (
    ContainerNotFoundError,
    ContainerOperationTimeoutError,
    ContainerRequest,
    ContainerResult,
    validate_container_request,
)

logger = logging.getLogger("bridle.test")


def _adapt_manifest_for_windows_host(slot_root: Path) -> tuple[Path, str] | None:
    if os.name != "nt":
        return None
    manifest_path = slot_root / "diagnostics" / "test-request.json"
    original = manifest_path.read_text(encoding="utf-8")
    payload = json.loads(original)
    changed = False
    for command in payload.get("commands") or []:
        argv = command.get("argv")
        if (
            isinstance(argv, list)
            and len(argv) == 3
            and argv[:2] == ["bash", "-lc"]
        ):
            command["argv"] = shlex.split(str(argv[2]), posix=True)
            changed = True
    if not changed:
        return None
    logger.info(
        "test_container_manifest_adaptation",
        extra={
            "action": "test_container_manifest_adaptation",
            "status": "started",
            "detail": {"operation": "adapt_windows_shell_argv"},
        },
    )
    temporary = manifest_path.with_suffix(".host-adapt.tmp")
    try:
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        temporary.replace(manifest_path)
    except Exception:
        logger.exception(
            "test_container_manifest_adaptation",
            extra={
                "action": "test_container_manifest_adaptation",
                "status": "failed",
                "detail": {"operation": "adapt_windows_shell_argv"},
            },
        )
        raise
    logger.info(
        "test_container_manifest_adaptation",
        extra={
            "action": "test_container_manifest_adaptation",
            "status": "completed",
            "detail": {"operation": "adapt_windows_shell_argv"},
        },
    )
    return manifest_path, original


def _restore_test_manifest(adapted: tuple[Path, str] | None) -> None:
    if adapted is None:
        return
    manifest_path, original = adapted
    temporary = manifest_path.with_suffix(".host-adapt.tmp")
    try:
        temporary.write_text(original, encoding="utf-8")
        temporary.replace(manifest_path)
    except Exception:
        logger.exception(
            "test_container_manifest_adaptation",
            extra={
                "action": "test_container_manifest_adaptation",
                "status": "failed",
                "detail": {"operation": "restore_windows_shell_argv"},
            },
        )
        raise
    logger.info(
        "test_container_manifest_adaptation",
        extra={
            "action": "test_container_manifest_adaptation",
            "status": "completed",
            "detail": {"operation": "restore_windows_shell_argv"},
        },
    )


class FakeContainerRunner:
    """Deterministic in-memory runner for tests."""

    def __init__(self, workspace_root: str | Path | None = None) -> None:
        self.workspace_root = Path(workspace_root).resolve() if workspace_root is not None else None
        self._containers: dict[str, tuple[ContainerRequest, ContainerResult]] = {}
        self._logs: dict[str, list[str]] = {}
        self._next_id = 1

    def create(self, request: ContainerRequest) -> ContainerResult:
        network_mode = validate_container_request(request, workspace_root=self.workspace_root)
        container_id = f"fake-container-{self._next_id}"
        self._next_id += 1
        result = ContainerResult(
            container_id=container_id,
            name=request.name,
            status="created",
            network_mode=network_mode,
            health="starting",
        )
        self._containers[container_id] = (request, result)
        self._logs[container_id] = [f"created {request.name}"]
        return result

    def start(self, container_id: str) -> ContainerResult:
        request, current = self._load(container_id, operation="start")
        result = ContainerResult(
            container_id=container_id,
            name=current.name,
            status="running",
            network_mode=current.network_mode,
            health="healthy",
            started_at=datetime.now(UTC),
        )
        self._containers[container_id] = (request, result)
        self._logs[container_id].append(f"started {container_id}")
        return result

    def stop(self, container_id: str) -> ContainerResult:
        request, current = self._load(container_id, operation="stop")
        result = ContainerResult(
            container_id=container_id,
            name=current.name,
            status="stopped",
            network_mode=current.network_mode,
            health="stopped",
            finished_at=datetime.now(UTC),
            exit_code=0,
        )
        self._containers[container_id] = (request, result)
        self._logs[container_id].append(f"stopped {container_id}")
        return result

    def wait(self, container_id: str, timeout_seconds: int) -> ContainerResult:
        if timeout_seconds <= 0:
            raise ContainerOperationTimeoutError(
                operation="wait",
                container_id=container_id,
                timed_out=True,
            )
        request, current = self._load(container_id, operation="wait")
        result = ContainerResult(
            container_id=container_id,
            name=current.name,
            status="stopped",
            network_mode=current.network_mode,
            health="healthy",
            finished_at=datetime.now(UTC),
            exit_code=0,
        )
        self._containers[container_id] = (request, result)
        self._logs[container_id].append(f"waited {container_id} exit_code=0")
        return result

    def inspect(self, container_id: str) -> ContainerResult:
        _, result = self._load(container_id, operation="inspect")
        return result

    def remove(self, container_id: str) -> None:
        self._load(container_id, operation="remove")
        self._containers.pop(container_id)
        self._logs.pop(container_id, None)

    def find_by_name(self, name: str) -> ContainerResult | None:
        for _, (_, result) in self._containers.items():
            if result.name == name and result.status == "running":
                return result
        return None

    def get_stored_request(self, container_id: str) -> ContainerRequest | None:
        stored = self._containers.get(container_id)
        return stored[0] if stored is not None else None

    def rebuild_request_from_inspect(self, container_id: str) -> ContainerRequest | None:
        return self.get_stored_request(container_id)

    def list_by_module_labels(
        self,
        project_label: str,
        module_id: str,
        owner_namespace: str,
    ) -> list[tuple[str, ContainerRequest, ContainerResult]]:
        if not owner_namespace.strip():
            raise ValueError("owner_namespace_required")
        return [
            (container_id, request, result)
            for container_id, (request, result) in self._containers.items()
            if request.labels.get("bridle.project") == project_label
            and request.labels.get("bridle.module") == module_id
            and request.labels.get("bridle.owner") == owner_namespace
        ]

    def exists(self, container_id: str) -> bool:
        return container_id in self._containers

    def collect_logs(self, container_id: str) -> list[str]:
        self._load(container_id, operation="logs")
        return list(self._logs[container_id])

    def exec(
        self,
        container_id: str,
        command: list[str],
        *,
        timeout_seconds: int,
        environment: dict[str, str] | None = None,
    ) -> ContainerResult:
        if timeout_seconds <= 0:
            raise ContainerOperationTimeoutError(
                operation="exec",
                container_id=container_id,
                timed_out=True,
            )
        request, current = self._load(container_id, operation="exec")
        command_text = " ".join(command)
        exit_code = 0
        stdout = f"exec:{command_text}"
        stderr = ""
        if "--run-task" in command and request.module_mount_root:
            child_environment = dict(os.environ)
            child_environment.update(
                {key: str(value) for key, value in (environment or {}).items()}
            )
            child_environment["BRIDLE_SLOT_ROOT"] = str(request.module_mount_root)
            child_environment["BRIDLE_TASK_TIMEOUT"] = str(timeout_seconds)
            child_environment["PYTHONIOENCODING"] = "utf-8"
            adapted_manifest = _adapt_manifest_for_windows_host(
                Path(request.module_mount_root)
            )
            try:
                process = subprocess.run(
                    [sys.executable, "-m", "bridle.agent.container.entrypoint", "--run-task"],
                    env=child_environment,
                    capture_output=True,
                    timeout=timeout_seconds,
                    check=False,
                )
            finally:
                _restore_test_manifest(adapted_manifest)
            exit_code = int(process.returncode)
            stdout = process.stdout.decode("utf-8", errors="replace")
            stderr = process.stderr.decode("utf-8", errors="replace")
        self._logs[container_id].append(stdout or f"exec:{command_text} exit={exit_code}")
        result = ContainerResult(
            container_id=container_id,
            name=current.name,
            status="running" if current.status == "running" else "stopped",
            network_mode=current.network_mode,
            health="healthy" if exit_code == 0 else "failed",
            finished_at=datetime.now(UTC),
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
        )
        self._containers[container_id] = (request, result)
        return result

    def _load(
        self,
        container_id: str,
        *,
        operation: str,
    ) -> tuple[ContainerRequest, ContainerResult]:
        if container_id not in self._containers:
            raise ContainerNotFoundError(
                operation=operation,
                container_id=container_id,
            )
        return self._containers[container_id]
