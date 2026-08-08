"""Contracts for explicitly scoped database resources."""
from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from bridle.config import WorkspaceConfig
from bridle.database import create_database_resources


@pytest.mark.asyncio
async def test_database_resources_are_scoped_to_the_supplied_workspace(
    tmp_path,
) -> None:
    first_workspace = tmp_path / "first"
    second_workspace = tmp_path / "second"
    first_workspace.mkdir()
    second_workspace.mkdir()

    first = create_database_resources(WorkspaceConfig(first_workspace))
    second = create_database_resources(WorkspaceConfig(second_workspace))
    try:
        assert first.engine is not second.engine
        assert first.session_factory is not second.session_factory
        assert first_workspace.as_posix() in str(first.engine.url)
        assert second_workspace.as_posix() in str(second.engine.url)

        async with first.session_factory() as session:
            assert isinstance(session, AsyncSession)
            assert session.bind is first.engine
    finally:
        await first.engine.dispose()
        await second.engine.dispose()
