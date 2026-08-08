"""Explicit application database schema bootstrap and destructive migrations."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine


async def ensure_application_schema(engine: AsyncEngine) -> None:
    """Drop unsupported legacy tables, then create the current ORM schema."""
    import bridle.models  # noqa: F401 - register all ORM tables
    from bridle.models.base import Base

    async with engine.begin() as connection:
        await connection.exec_driver_sql(
            "DROP TABLE IF EXISTS runtime_child_result_receipts"
        )
        await connection.run_sync(Base.metadata.create_all)
