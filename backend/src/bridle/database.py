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


def _migrate_project_message_schema(dbapi_connection) -> bool:
    """Upgrade legacy message history without reordering existing sequences."""
    cursor = dbapi_connection.cursor()
    changed = False
    try:
        cursor.execute(
            "CREATE TABLE IF NOT EXISTS project_message_sequences ("
            "session_id TEXT PRIMARY KEY, next_sequence INTEGER NOT NULL)"
        )
        cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_messages'"
        )
        if cursor.fetchone() is None:
            dbapi_connection.commit()
            return False
        cursor.execute("PRAGMA table_info(project_messages)")
        columns = {str(row[1]) for row in cursor.fetchall()}
        additions = (
            ("agent_id", "TEXT NOT NULL DEFAULT 'main'"),
            ("agent_generation", "INTEGER"),
            ("attempt_id", "TEXT"),
            ("sequence_no", "INTEGER"),
        )
        for column, declaration in additions:
            if column in columns:
                continue
            cursor.execute(
                f"ALTER TABLE project_messages ADD COLUMN {column} {declaration}"
            )
            changed = True
        cursor.execute(
            "SELECT session_id, COALESCE(MAX(sequence_no), 0) "
            "FROM project_messages GROUP BY session_id"
        )
        next_by_session = {
            str(session_id): int(maximum)
            for session_id, maximum in cursor.fetchall()
        }
        cursor.execute(
            "SELECT id, session_id FROM project_messages WHERE sequence_no IS NULL "
            "ORDER BY session_id, created_at, id"
        )
        for message_id, session_id_value in cursor.fetchall():
            session_id = str(session_id_value)
            next_sequence = next_by_session.get(session_id, 0) + 1
            next_by_session[session_id] = next_sequence
            cursor.execute(
                "UPDATE project_messages SET sequence_no=? WHERE id=?",
                (next_sequence, str(message_id)),
            )
            changed = True
        cursor.execute(
            "INSERT INTO project_message_sequences(session_id, next_sequence) "
            "SELECT session_id, MAX(sequence_no) FROM project_messages "
            "GROUP BY session_id ON CONFLICT(session_id) DO UPDATE SET "
            "next_sequence = MAX(project_message_sequences.next_sequence, "
            "excluded.next_sequence)"
        )
        cursor.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_project_messages_session_sequence "
            "ON project_messages(session_id, sequence_no)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS ix_project_messages_session_agent_sequence "
            "ON project_messages(session_id, agent_id, sequence_no)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS ix_project_messages_attempt_sequence "
            "ON project_messages(attempt_id, sequence_no)"
        )
        dbapi_connection.commit()
        return changed
    finally:
        cursor.close()


def configure_sqlite_engine(engine: AsyncEngine) -> AsyncEngine:
    """Configure SQLite for workspace-local environments with limited file locks."""
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=MEMORY")
        cursor.close()
        migrated = _migrate_project_message_schema(dbapi_connection)
        if migrated:
            from bridle.logging.facade import get_logging_facade

            get_logging_facade().info_event(
                "project_messages.schema_migration",
                "completed",
                detail={"legacy_rows_preserved": True},
            )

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
