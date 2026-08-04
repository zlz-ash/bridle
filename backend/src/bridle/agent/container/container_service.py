"""Application-scoped container backend registry."""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from bridle.agent.container.backend import AgentContainerBackend
from bridle.agent.container.container_identity import owner_label
from bridle.agent.container.runner_factory import resolve_container_runner

logger = logging.getLogger("bridle")

BackendFactory = Callable[[Path, str], AgentContainerBackend]


def create_production_container_backend(
    project_root: Path,
    owner_namespace: str,
) -> AgentContainerBackend:
    runner = resolve_container_runner(project_root)
    runner.readiness()
    return AgentContainerBackend(
        project_root,
        owner_namespace=owner_namespace,
        runner=runner,
    )


class ContainerBackendRegistry:
    """Cache one fully constructed backend per project within one application."""

    def __init__(
        self,
        *,
        owner_namespace: str,
        backend_factory: BackendFactory,
    ) -> None:
        normalized_owner = owner_namespace.strip()
        if not normalized_owner:
            raise ValueError("container_owner_namespace_required")
        self._owner_namespace = normalized_owner
        self._owner_label = owner_label(normalized_owner)
        self._backend_factory = backend_factory
        self._lock = threading.Lock()
        self._cache: dict[str, AgentContainerBackend] = {}

    @property
    def owner_namespace(self) -> str:
        return self._owner_namespace

    def for_project(self, project_root: str | Path) -> AgentContainerBackend:
        canonical = Path(project_root).resolve()
        key = str(canonical)
        with self._lock:
            existing = self._cache.get(key)
            if existing is not None:
                logger.info(
                    "container_backend_resolved",
                    extra={
                        "action": "container_backend_resolved",
                        "status": "reused",
                        "detail": {
                            "project_root": key,
                            "owner_label": self._owner_label,
                        },
                    },
                )
                return existing
            try:
                backend = self._backend_factory(canonical, self._owner_namespace)
            except Exception as exc:
                logger.exception(
                    "container_backend_resolution_failed",
                    extra={
                        "action": "container_backend_resolution_failed",
                        "status": "failed",
                        "error_code": "container_backend_construction_failed",
                        "detail": {
                            "project_root": key,
                            "owner_label": self._owner_label,
                            "error_type": type(exc).__name__,
                        },
                    },
                )
                raise
            self._cache[key] = backend
            logger.info(
                "container_backend_resolved",
                extra={
                    "action": "container_backend_resolved",
                    "status": "created",
                    "detail": {
                        "project_root": key,
                        "owner_label": self._owner_label,
                    },
                },
            )
            return backend
