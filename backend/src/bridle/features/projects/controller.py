"""Project selection and registry API."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from bridle.api.deps import get_db, get_map_scan_job_coordinator
from bridle.api.errors import BridleError
from bridle.features.projects.directory_picker import pick_project_directory
from bridle.features.projects.scan_jobs import MapScanJobCoordinator
from bridle.features.projects.schemas import (
    MapScanJobSchema,
    ProjectDirectoryPickSchema,
    ProjectListSchema,
    ProjectOpenSchema,
)
from bridle.features.projects.service import ProjectService

router = APIRouter(prefix="/projects", tags=["projects"])


@router.get("")
async def list_projects(db: Annotated[AsyncSession, Depends(get_db)]) -> dict:
    """List project history; DB dependency input exits as a projects envelope."""
    projects = await ProjectService.list_projects(db)
    return ProjectListSchema(projects=projects).model_dump(mode="json")


@router.post("/open")
async def open_project(
    data: ProjectOpenSchema,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Open a selected directory; request path input exits as registered project/map state."""
    project = await ProjectService.open_project(db, data.path)
    return project.model_dump(mode="json")


@router.post("/pick-directory")
async def pick_directory() -> dict:
    """Open the local system picker; dialog output exits as an unpersisted preview."""
    try:
        selected = await pick_project_directory()
    except Exception as exc:
        raise BridleError(
            code="directory_picker_unavailable",
            message="Could not open the local folder picker",
            status_code=503,
            details={"error_type": type(exc).__name__},
            resource="project",
        ) from exc
    if selected is None:
        return ProjectDirectoryPickSchema(status="cancelled").model_dump(mode="json")
    return ProjectDirectoryPickSchema(
        status="picked",
        name=selected.name or selected.anchor,
        path=str(selected),
    ).model_dump(mode="json")


@router.post("/{project_id}/scan-jobs", status_code=202)
async def start_map_scan_job(
    project_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    coordinator: Annotated[MapScanJobCoordinator, Depends(get_map_scan_job_coordinator)],
) -> dict:
    """Persist and schedule one explicit user-triggered project-map scan."""
    root, durable_project_id = await ProjectService.get_scan_target(db, project_id)
    job = await coordinator.start(root, durable_project_id)
    return MapScanJobSchema.model_validate(job).model_dump(mode="json")


@router.get("/{project_id}/scan-jobs/latest")
async def get_latest_map_scan_job(
    project_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    coordinator: Annotated[MapScanJobCoordinator, Depends(get_map_scan_job_coordinator)],
) -> dict | None:
    """Read the latest durable scan job, or null when the user has never started one."""
    root, durable_project_id = await ProjectService.get_scan_target(db, project_id)
    job = await coordinator.latest(root, durable_project_id)
    if job is None:
        return None
    return MapScanJobSchema.model_validate(job).model_dump(mode="json")


@router.get("/{project_id}/scan-jobs/{job_id}")
async def get_map_scan_job(
    project_id: str,
    job_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    coordinator: Annotated[MapScanJobCoordinator, Depends(get_map_scan_job_coordinator)],
) -> dict:
    """Read one authoritative scan job without changing execution state."""
    root, durable_project_id = await ProjectService.get_scan_target(db, project_id)
    job = await coordinator.status(root, durable_project_id, job_id)
    return MapScanJobSchema.model_validate(job).model_dump(mode="json")


@router.post("/{project_id}/scan-jobs/{job_id}/cancel")
async def cancel_map_scan_job(
    project_id: str,
    job_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    coordinator: Annotated[MapScanJobCoordinator, Depends(get_map_scan_job_coordinator)],
) -> dict:
    """Persist a cancellation request and notify the owning local worker."""
    root, durable_project_id = await ProjectService.get_scan_target(db, project_id)
    job = await coordinator.cancel(root, durable_project_id, job_id)
    return MapScanJobSchema.model_validate(job).model_dump(mode="json")


@router.post("/{project_id}/scan-jobs/{job_id}/retry", status_code=202)
async def retry_map_scan_job(
    project_id: str,
    job_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    coordinator: Annotated[MapScanJobCoordinator, Depends(get_map_scan_job_coordinator)],
) -> dict:
    """Create and schedule a new attempt linked to one retryable terminal job."""
    root, durable_project_id = await ProjectService.get_scan_target(db, project_id)
    job = await coordinator.retry(root, durable_project_id, job_id)
    return MapScanJobSchema.model_validate(job).model_dump(mode="json")

