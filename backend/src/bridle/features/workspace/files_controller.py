"""Workspace file read API."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from bridle.api.deps import get_workspace_config
from bridle.config import WorkspaceConfig
from bridle.features.workspace.file_service import WorkspaceFileService

router = APIRouter(prefix="/workspace", tags=["workspace"])


@router.get("/files")
async def read_workspace_file(
    path: Annotated[str, Query(min_length=1)],
    workspace_config: Annotated[WorkspaceConfig, Depends(get_workspace_config)],
) -> dict:
    result = WorkspaceFileService.read_text(workspace_config.workspace, path)
    return result.model_dump()


@router.get("/overview")
async def workspace_overview(
    workspace_config: Annotated[WorkspaceConfig, Depends(get_workspace_config)],
) -> dict:
    from bridle.features.workspace.overview_service import WorkspaceOverviewService

    return WorkspaceOverviewService.summarize(workspace_config.workspace)

