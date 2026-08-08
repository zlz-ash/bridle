"""Database engine and session factory — workspace-anchored."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from bridle.config import WorkspaceConfig


@dataclass(frozen=True, slots=True)
class DatabaseResources:
    """Application-local database resources owned by one lifecycle."""

    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]


def configure_sqlite_engine(engine: AsyncEngine) -> AsyncEngine:
    """Configure SQLite for workspace-local environments with limited file locks."""
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=MEMORY")
        cursor.close()

    return engine


def create_database_resources(config: WorkspaceConfig) -> DatabaseResources:
    """Create an engine and session factory owned by the caller."""
    engine = configure_sqlite_engine(
        create_async_engine(config.database_url, echo=False)
    )
    return DatabaseResources(
        engine=engine,
        session_factory=async_sessionmaker(
            engine,
            class_=AsyncSession,
            expire_on_commit=False,
        ),
    )
