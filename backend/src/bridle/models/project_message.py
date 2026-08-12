"""Unified project session message ORM model."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Index, Integer, String, Table, Text, event
from sqlalchemy.orm import Mapped, mapped_column, relationship

from bridle.models.base import Base, UUIDPrimaryKeyMixin
from bridle.utils.datetime_util import utc_now_naive

project_message_sequences = Table(
    "project_message_sequences",
    Base.metadata,
    Column(
        "session_id",
        String,
        ForeignKey("project_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column("next_sequence", Integer, nullable=False),
)


class ProjectMessageRecord(UUIDPrimaryKeyMixin, Base):
    """Persist one conversation message; session/message input exits as ordered history."""

    __tablename__ = "project_messages"
    __table_args__ = (
        Index(
            "uq_project_messages_session_sequence",
            "session_id",
            "sequence_no",
            unique=True,
        ),
        Index(
            "ix_project_messages_session_agent_sequence",
            "session_id",
            "agent_id",
            "sequence_no",
        ),
        Index(
            "ix_project_messages_attempt_sequence",
            "attempt_id",
            "sequence_no",
        ),
    )

    session_id: Mapped[str] = mapped_column(ForeignKey("project_sessions.id"), nullable=False, index=True)
    agent_id: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default="main",
        server_default="main",
    )
    agent_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempt_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sequence_no: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    tool_calls: Mapped[list[dict] | None] = mapped_column(JSON, nullable=True)
    tool_result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now_naive)

    session: Mapped[ProjectSessionRecord] = relationship(
        "ProjectSessionRecord",
        back_populates="messages",
    )


class AgentConversationReceiptRecord(UUIDPrimaryKeyMixin, Base):
    """Claim one child attempt transcript and retain only its canonical fingerprint."""

    __tablename__ = "agent_conversation_receipts"
    __table_args__ = (
        Index(
            "uq_agent_conversation_receipts_session_attempt",
            "session_id",
            "attempt_id",
            unique=True,
        ),
    )

    session_id: Mapped[str] = mapped_column(
        ForeignKey("project_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    attempt_id: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    transcript_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    message_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        default=utc_now_naive,
    )


@event.listens_for(ProjectMessageRecord, "before_insert")
def _assign_project_message_sequence(_mapper, connection, target: ProjectMessageRecord) -> None:
    """Allocate one monotonic sequence inside the message insert transaction."""
    target.agent_id = str(target.agent_id or "main")
    connection.exec_driver_sql(
        "CREATE TABLE IF NOT EXISTS project_message_sequences ("
        "session_id TEXT PRIMARY KEY, next_sequence INTEGER NOT NULL)"
    )
    if target.sequence_no is None:
        target.sequence_no = int(
            connection.exec_driver_sql(
                "INSERT INTO project_message_sequences(session_id, next_sequence) "
                "VALUES (?, 1) ON CONFLICT(session_id) DO UPDATE SET "
                "next_sequence = next_sequence + 1 RETURNING next_sequence",
                (target.session_id,),
            ).scalar_one()
        )
        return
    connection.exec_driver_sql(
        "INSERT INTO project_message_sequences(session_id, next_sequence) "
        "VALUES (?, ?) ON CONFLICT(session_id) DO UPDATE SET next_sequence = "
        "MAX(project_message_sequences.next_sequence, excluded.next_sequence)",
        (target.session_id, int(target.sequence_no)),
    )


from bridle.models.project_session import ProjectSessionRecord  # noqa: E402
