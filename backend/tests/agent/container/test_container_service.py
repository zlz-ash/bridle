from __future__ import annotations

import subprocess
from pathlib import Path
from typing import cast

import pytest

from bridle.agent.container.backend import AgentContainerBackend
from bridle.agent.container.container_service import (
    ContainerBackendRegistry,
    create_production_container_backend,
)
from bridle.agent.container.runner import ContainerRuntimeUnavailableError


def _backend_token() -> AgentContainerBackend:
    return cast(AgentContainerBackend, object())


def test_same_registry_reuses_backend_for_canonical_project_path(
    tmp_path: Path,
) -> None:
    created_for: list[tuple[Path, str]] = []

    def factory(
        project_root: Path,
        owner_namespace: str,
    ) -> AgentContainerBackend:
        created_for.append((project_root, owner_namespace))
        return _backend_token()

    registry = ContainerBackendRegistry(
        owner_namespace="app-one",
        backend_factory=factory,
    )

    first = registry.for_project(tmp_path)
    second = registry.for_project(tmp_path / ".")

    assert second is first
    assert created_for == [(tmp_path.resolve(), "app-one")]


def test_registry_instances_do_not_share_backends(tmp_path: Path) -> None:
    created_by_first: list[Path] = []
    created_by_second: list[Path] = []
    first = ContainerBackendRegistry(
        owner_namespace="app-first",
        backend_factory=lambda project_root, _owner_namespace: (
            created_by_first.append(project_root) or _backend_token()
        )
    )
    second = ContainerBackendRegistry(
        owner_namespace="app-second",
        backend_factory=lambda project_root, _owner_namespace: (
            created_by_second.append(project_root) or _backend_token()
        )
    )

    first_backend = first.for_project(tmp_path)
    second_backend = second.for_project(tmp_path)

    assert first_backend is not second_backend
    assert created_by_first == [tmp_path.resolve()]
    assert created_by_second == [tmp_path.resolve()]


def test_failed_backend_construction_is_not_cached(tmp_path: Path) -> None:
    attempts = 0
    expected = _backend_token()

    def factory(
        _project_root: Path,
        _owner_namespace: str,
    ) -> AgentContainerBackend:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("backend unavailable")
        return expected

    registry = ContainerBackendRegistry(
        owner_namespace="app-retry",
        backend_factory=factory,
    )

    with pytest.raises(RuntimeError, match="backend unavailable"):
        registry.for_project(tmp_path)

    assert registry.for_project(tmp_path) is expected
    assert attempts == 2


@pytest.mark.parametrize("owner_namespace", ["", " ", "\t"])
def test_registry_rejects_blank_owner_namespace(owner_namespace: str) -> None:
    with pytest.raises(ValueError, match="container_owner_namespace_required"):
        ContainerBackendRegistry(
            owner_namespace=owner_namespace,
            backend_factory=lambda _project_root, _owner: _backend_token(),
        )


@pytest.mark.parametrize(
    "failure_kind",
    ["missing_cli", "daemon_unavailable"],
)
def test_production_readiness_failure_is_typed_and_not_cached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
) -> None:
    subprocess_calls: list[list[str]] = []
    fail_next_readiness = True
    real_subprocess_run = subprocess.run

    def docker_boundary(
        command: list[str],
        **_kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal fail_next_readiness
        if not command or Path(str(command[0])).name.lower() not in {
            "docker",
            "docker.exe",
        }:
            return real_subprocess_run(command, **_kwargs)  # type: ignore[arg-type]
        subprocess_calls.append(command)
        if fail_next_readiness:
            fail_next_readiness = False
            if failure_kind == "missing_cli":
                raise FileNotFoundError("docker executable not found")
            return subprocess.CompletedProcess(
                command,
                1,
                stdout="",
                stderr=(
                    "Cannot connect to the Docker daemon at "
                    "npipe:////./pipe/docker_engine. Is the docker daemon running?"
                ),
            )
        return subprocess.CompletedProcess(
            command,
            0,
            stdout="27.0.0\n",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", docker_boundary)
    registry = ContainerBackendRegistry(
        owner_namespace="app-production",
        backend_factory=create_production_container_backend,
    )

    with pytest.raises(ContainerRuntimeUnavailableError) as exc_info:
        registry.for_project(tmp_path)

    failure_call_count = len(subprocess_calls)
    assert failure_call_count >= 1
    assert exc_info.value.error_code == "container_runtime_unavailable"
    assert exc_info.value.operation == "readiness"
    if failure_kind == "daemon_unavailable":
        assert exc_info.value.exit_code == 1
        assert "daemon" in exc_info.value.stderr.lower()
    else:
        assert exc_info.value.exit_code is None

    recovered = registry.for_project(tmp_path)
    recovery_call_count = len(subprocess_calls)
    assert recovery_call_count > failure_call_count

    assert registry.for_project(tmp_path) is recovered
    assert len(subprocess_calls) == recovery_call_count
