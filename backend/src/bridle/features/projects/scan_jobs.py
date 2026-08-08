"""Application-owned durable project-map scan job coordination."""
from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from bridle.api.errors import ConflictError
from bridle.features.project_map.store import MapScanCancelled, ProjectPlanStore
from bridle.logging.facade import LoggingFacade, get_logging_facade


class MapScanJobCoordinator:
    """Schedule durable user-triggered scans without blocking the API event loop."""

    def __init__(
        self,
        *,
        owner_instance_id: str,
        facade: LoggingFacade | None = None,
        mapping_runner: Callable[[Path, str], Awaitable[None]] | None = None,
    ) -> None:
        self.owner_instance_id = owner_instance_id
        self._facade = facade or get_logging_facade()
        self._mapping_runner = mapping_runner
        self._tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._cancel_events: dict[tuple[str, str], threading.Event] = {}
        self._projects: dict[tuple[str, str], tuple[Path, str]] = {}
        self._closing = False

    async def start(
        self,
        project_root: str | Path,
        project_id: str,
        *,
        attempt: int = 1,
        retry_of_job_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist a queued job, then schedule its blocking scan on a worker thread."""
        if self._closing:
            raise ConflictError(
                resource="map_scan_job",
                message="Map scan coordinator is shutting down",
                error_code="map_scan_coordinator_stopping",
            )
        root = Path(project_root).resolve()
        store = await asyncio.to_thread(
            self._store,
            root,
            project_id,
            ensure_schema=True,
        )
        job = await asyncio.to_thread(
            store.create_map_scan_job,
            owner_instance_id=self.owner_instance_id,
            attempt=attempt,
            retry_of_job_id=retry_of_job_id,
        )
        key = self._key(root, job["job_id"])
        cancel_event = threading.Event()
        self._cancel_events[key] = cancel_event
        self._projects[key] = (root, project_id)
        self._log("retried" if retry_of_job_id else "created", job)
        self._tasks[key] = asyncio.create_task(
            self._run(root, project_id, job["job_id"], cancel_event),
            name=f"map-scan:{project_id}:{job['job_id']}",
        )
        return job

    async def latest(
        self,
        project_root: str | Path,
        project_id: str,
    ) -> dict[str, Any] | None:
        """Return the latest durable job without mutating recovery state."""
        store = self._store(project_root, project_id)
        return await asyncio.to_thread(store.latest_map_scan_job)

    async def status(
        self,
        project_root: str | Path,
        project_id: str,
        job_id: str,
    ) -> dict[str, Any]:
        """Return one authoritative durable job without dispatching or retrying it."""
        store = self._store(project_root, project_id)
        return await asyncio.to_thread(store.get_map_scan_job, job_id)

    async def cancel(
        self,
        project_root: str | Path,
        project_id: str,
        job_id: str,
    ) -> dict[str, Any]:
        """Persist cancellation first, then notify only this process's worker."""
        root = Path(project_root).resolve()
        store = self._store(root, project_id)
        job = await asyncio.to_thread(store.request_map_scan_cancel, job_id)
        event = self._cancel_events.get(self._key(root, job_id))
        if event is not None:
            event.set()
        self._log("cancel_requested", job)
        if job["status"] == "cancelled":
            self._log("cancelled", job)
        return job

    async def retry(
        self,
        project_root: str | Path,
        project_id: str,
        job_id: str,
    ) -> dict[str, Any]:
        """Create a new attempt linked to a retryable terminal job."""
        root = Path(project_root).resolve()
        store = self._store(root, project_id)
        original = await asyncio.to_thread(store.get_map_scan_job, job_id)
        if not original["retryable"]:
            raise ConflictError(
                resource="map_scan_job",
                message="Map scan job is not retryable",
                error_code="map_scan_not_retryable",
                details={"job_id": job_id, "status": original["status"]},
            )
        return await self.start(
            root,
            project_id,
            attempt=int(original["attempt"]) + 1,
            retry_of_job_id=job_id,
        )

    async def recover_project(
        self,
        project_root: str | Path,
        project_id: str,
    ) -> list[dict[str, Any]]:
        """Interrupt active work owned by an earlier application instance at startup."""
        root = Path(project_root).resolve()
        if not root.is_dir():
            raise FileNotFoundError("project_path_unavailable")
        store = await asyncio.to_thread(
            self._store,
            root,
            project_id,
            ensure_schema=True,
        )
        recovered = await asyncio.to_thread(
            store.recover_map_scan_jobs,
            owner_instance_id=self.owner_instance_id,
        )
        for job in recovered:
            self._log("interrupted", job)
        return recovered

    async def shutdown(self) -> None:
        """Freeze owned active jobs as interrupted and stop local workers."""
        self._closing = True
        for key, (root, project_id) in tuple(self._projects.items()):
            store = self._store(root, project_id)
            interrupted = await asyncio.to_thread(
                store.interrupt_owned_map_scan_jobs,
                owner_instance_id=self.owner_instance_id,
                recovery_reason="app_shutdown",
            )
            for job in interrupted:
                self._log("interrupted", job)
            event = self._cancel_events.get(key)
            if event is not None:
                event.set()
        tasks = tuple(self._tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(
        self,
        root: Path,
        project_id: str,
        job_id: str,
        cancel_event: threading.Event,
    ) -> None:
        key = self._key(root, job_id)
        store = self._store(root, project_id)
        started = time.perf_counter()
        result: dict[str, Any] | None = None
        failure_phase = "failed"
        try:
            claimed = await asyncio.to_thread(
                store.claim_map_scan_job,
                job_id,
                owner_instance_id=self.owner_instance_id,
            )
            if claimed["status"] != "running":
                return
            self._log("started", claimed)
            try:
                result = await asyncio.to_thread(
                    self._execute_scan,
                    store,
                    job_id,
                    cancel_event,
                )
                if (
                    result.get("scan_status") == "structure_ready"
                    and self._mapping_runner is not None
                ):
                    ai_progress = {
                        **dict(result.get("progress") or {}),
                        "stage": "provider",
                    }
                    ai_job = await asyncio.to_thread(
                        store.update_map_scan_job_progress,
                        job_id,
                        owner_instance_id=self.owner_instance_id,
                        phase="ai_analysis",
                        progress=ai_progress,
                        scan_status=str(result.get("scan_status") or "ready"),
                        entity_count=int(result.get("entity_count") or 0),
                    )
                    failure_phase = "ai_analysis"
                    self._log("progress", ai_job)
                    await self._run_mapping(root, project_id, cancel_event)
                if result.get("scan_status") == "structure_ready":
                    failure_phase = "semantic"
                    result = await asyncio.to_thread(
                        self._execute_semantic_scan,
                        store,
                        job_id,
                        cancel_event,
                    )
            except MapScanCancelled:
                terminal = await asyncio.to_thread(
                    store.finish_map_scan_job,
                    job_id,
                    owner_instance_id=self.owner_instance_id,
                    status="cancelled",
                    phase="cancelled",
                    error_code="map_scan_cancelled",
                )
            except Exception as exc:
                api_error = getattr(exc, "api_error", None)
                upstream_error_code = getattr(api_error, "code", None)
                error_code = (
                    "ai_mapping_failed"
                    if failure_phase == "ai_analysis"
                    else upstream_error_code or "map_scan_failed"
                )
                self._facade.info_event(
                    "project_map_scan_job",
                    "exception",
                    project_id=project_id,
                    detail={
                        "job_id": job_id,
                        "phase": failure_phase,
                        "error_type": type(exc).__name__,
                        "upstream_error_code": upstream_error_code,
                    },
                )
                terminal = await asyncio.to_thread(
                    store.finish_map_scan_job,
                    job_id,
                    owner_instance_id=self.owner_instance_id,
                    status="failed",
                    phase=failure_phase,
                    scan_status=(
                        str(result.get("scan_status") or "ready")
                        if result is not None and failure_phase == "ai_analysis"
                        else None
                    ),
                    entity_count=(
                        int(result.get("entity_count") or 0)
                        if result is not None and failure_phase == "ai_analysis"
                        else None
                    ),
                    error_code=error_code,
                    progress=(
                        dict(result.get("progress") or {})
                        if result is not None and failure_phase == "ai_analysis"
                        else None
                    ),
                )
            else:
                assert result is not None
                failed = result.get("scan_status") == "failed"
                terminal = await asyncio.to_thread(
                    store.finish_map_scan_job,
                    job_id,
                    owner_instance_id=self.owner_instance_id,
                    status="failed" if failed else "completed",
                    phase="failed" if failed else "completed",
                    scan_status=str(result.get("scan_status") or "failed"),
                    entity_count=int(result.get("entity_count") or 0),
                    error_code=(str(result.get("error_code")) if failed else None),
                    progress=dict(result.get("progress") or {}),
                )
            self._log(
                terminal["status"],
                terminal,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
        finally:
            self._tasks.pop(key, None)
            self._cancel_events.pop(key, None)
            self._projects.pop(key, None)

    async def _run_mapping(
        self,
        root: Path,
        project_id: str,
        cancel_event: threading.Event,
    ) -> None:
        if self._mapping_runner is None:
            return
        if cancel_event.is_set():
            raise MapScanCancelled("map_scan_cancelled")
        task = asyncio.create_task(
            self._mapping_runner(root, project_id),
            name=f"project-map-ai:{project_id}",
        )
        try:
            while not task.done():
                if cancel_event.is_set():
                    raise MapScanCancelled("map_scan_cancelled")
                await asyncio.wait((task,), timeout=0.05)
            await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def _execute_scan(
        self,
        store: ProjectPlanStore,
        job_id: str,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        with store.map_scan_job_write_fence(
            job_id=job_id,
            owner_instance_id=self.owner_instance_id,
        ):
            return self._execute_owned_scan(store, job_id, cancel_event)

    def _execute_owned_scan(
        self,
        store: ProjectPlanStore,
        job_id: str,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        def update(phase: str, detail: dict[str, Any]) -> None:
            job = store.update_map_scan_job_progress(
                job_id,
                owner_instance_id=self.owner_instance_id,
                phase=phase,
                progress=detail,
                scan_status=store.readiness()["scan_status"],
                entity_count=store._count("code_entities"),
            )
            if job["status"] in {"running", "cancelling"}:
                self._log("progress", job)

        structure = store.rescan(
            cancel_requested=cancel_event.is_set,
            progress=lambda detail: update("structure", detail),
        )
        if structure.get("scan_status") != "structure_ready":
            return structure
        with store._connect() as connection:
            remaining = store._open_blind_spot_count(connection)
        return {
            **structure,
            "entity_count": store._count("code_entities"),
            "progress": {"processed": 0, "remaining": remaining},
        }

    def _execute_semantic_scan(
        self,
        store: ProjectPlanStore,
        job_id: str,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        with store.map_scan_job_write_fence(
            job_id=job_id,
            owner_instance_id=self.owner_instance_id,
        ):
            return self._execute_owned_semantic_scan(store, job_id, cancel_event)

    def _execute_owned_semantic_scan(
        self,
        store: ProjectPlanStore,
        job_id: str,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        def update(detail: dict[str, Any]) -> None:
            job = store.update_map_scan_job_progress(
                job_id,
                owner_instance_id=self.owner_instance_id,
                phase="semantic",
                progress=detail,
                scan_status=store.readiness()["scan_status"],
                entity_count=store._count("code_entities"),
            )
            if job["status"] in {"running", "cancelling"}:
                self._log("progress", job)

        store.update_map_scan_job_progress(
            job_id,
            owner_instance_id=self.owner_instance_id,
            phase="semantic",
            progress={"processed": 0},
            scan_status="structure_ready",
            entity_count=store._count("code_entities"),
        )
        semantic = store.run_semantic_scan(
            cancel_requested=cancel_event.is_set,
            progress=update,
        )
        return {
            **semantic,
            "entity_count": store._count("code_entities"),
            "progress": {
                "processed": int(store._metadata("semantic_scan_processed") or "0"),
                "remaining": int(store._metadata("semantic_scan_remaining") or "0"),
            },
        }

    def _store(
        self,
        project_root: str | Path,
        project_id: str,
        *,
        ensure_schema: bool = False,
    ) -> ProjectPlanStore:
        store = ProjectPlanStore(project_root, project_id=project_id, facade=self._facade)
        if ensure_schema:
            store.ensure_schema()
        return store

    @staticmethod
    def _key(root: Path, job_id: str) -> tuple[str, str]:
        return str(root.resolve()), job_id

    def _log(
        self,
        status: str,
        job: dict[str, Any],
        *,
        duration_ms: int | None = None,
    ) -> None:
        self._facade.info_event(
            "project_map_scan_job",
            status,
            project_id=str(job["project_id"]),
            duration_ms=duration_ms,
            detail={
                "job_id": str(job["job_id"]),
                "attempt": int(job["attempt"]),
                "phase": str(job["phase"]),
                "retry_of_job_id": job.get("retry_of_job_id"),
                "error_code": job.get("error_code"),
                "recovery_reason": job.get("recovery_reason"),
                "progress": dict(job.get("progress") or {}),
            },
        )
