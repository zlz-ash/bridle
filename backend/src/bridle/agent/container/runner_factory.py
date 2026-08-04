"""Resolve container runner implementation."""
from __future__ import annotations

from pathlib import Path

from bridle.agent.container.runner import ContainerRunner, LocalContainerRuntimeRunner


def resolve_container_runner(
    workspace_root: str | Path,
    *,
    runner: ContainerRunner | None = None,
) -> ContainerRunner:
    """Return an explicit runner or construct the real local Docker runner."""
    if runner is not None:
        return runner
    return LocalContainerRuntimeRunner(workspace_root=workspace_root)
