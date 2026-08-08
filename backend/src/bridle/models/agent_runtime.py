"""Persistent runtime facts owned by the application database."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from bridle.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class AgentRuntimeRecord(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Persist one agent runtime generation independently from conversation memory."""

    __tablename__ = "agent_runtimes"
    __table_args__ = (
        UniqueConstraint("agent_id", "generation", name="uq_agent_runtimes_agent_generation"),
    )

    runtime_type: Mapped[str] = mapped_column(String(50), nullable=False)
    owner_type: Mapped[str] = mapped_column(String(50), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(200), nullable=False)
    project_id: Mapped[str | None] = mapped_column(String(200), nullable=True, index=True)
    session_id: Mapped[str | None] = mapped_column(String(200), nullable=True, index=True)
    parent_agent_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    parent_runtime_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    agent_id: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    status_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    result_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)


class RuntimeInputDeliveryRecord(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Persist the atomic link from a session message to one runtime input delivery."""

    __tablename__ = "runtime_input_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "session_id",
            "idempotency_key",
            name="uq_runtime_input_deliveries_session_idempotency",
        ),
        UniqueConstraint(
            "active_session_id",
            name="uq_runtime_input_deliveries_active_session",
        ),
    )

    message_id: Mapped[str] = mapped_column(String(200), nullable=False, unique=True, index=True)
    session_message_id: Mapped[str] = mapped_column(String(200), nullable=False)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    target_address: Mapped[str] = mapped_column(String(1000), nullable=False)
    target_agent_id: Mapped[str] = mapped_column(String(200), nullable=False)
    target_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    mail_enqueued_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(500), nullable=False)
    client_request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    active_session_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    turn_status: Mapped[str] = mapped_column(String(50), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    execution_snapshot_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    execution_snapshot_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    context_version: Mapped[int] = mapped_column(Integer, nullable=False)
    context_message_id: Mapped[str] = mapped_column(String(200), nullable=False)
    context_created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    node_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    candidate_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    map_revision: Mapped[str | None] = mapped_column(String(200), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    provider_request_state: Mapped[str] = mapped_column(String(50), nullable=False)
    provider_request_id: Mapped[str | None] = mapped_column(String(500), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(200), nullable=True)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    retryable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    queued_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    provider_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    waiting_child_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class RuntimeInputResultRecord(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Persist one handled runtime-input result without changing the delivery schema."""

    __tablename__ = "runtime_input_results"

    message_id: Mapped[str] = mapped_column(String(200), nullable=False, unique=True, index=True)
    assistant_message_id: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    handled_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class RuntimeChildAttemptReceiptRecord(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Persist finalization of one child attempt across coordinator restarts."""

    __tablename__ = "runtime_child_attempt_receipts"

    attempt_id: Mapped[str] = mapped_column(
        String(200), nullable=False, unique=True, index=True
    )
    result_message_id: Mapped[str] = mapped_column(
        String(200), nullable=False, index=True
    )
    project_id: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    agent_id: Mapped[str] = mapped_column(String(200), nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    finalized_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
