from __future__ import annotations

from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bridle.agent.runtime.mailbox import AgentAddress
from bridle.features.sessions.schemas import ProjectMessageReadSchema
from bridle.features.sessions.service import ProjectSessionService
from bridle.features.sessions.turn_service import ProjectTurnService
from bridle.logging.facade import LoggingFacade
from bridle.models.agent_runtime import RuntimeInputDeliveryRecord
from bridle.models.project_message import ProjectMessageRecord
from bridle.models.project_session import ProjectSessionRecord
from bridle.utils.datetime_util import utc_now_naive


async def add_queued_turn_records(
    db: AsyncSession,
    session_id: str,
    *,
    content: str,
    target: AgentAddress,
    message_id: str | None = None,
    idempotency_key: str | None = None,
    trace_id: str | None = None,
) -> tuple[ProjectMessageRecord, RuntimeInputDeliveryRecord]:
    """Flush one complete production-shaped queued Turn without committing the test transaction."""
    session = await db.get(ProjectSessionRecord, session_id)
    if session is None:
        raise AssertionError("test Turn session does not exist")
    message = ProjectMessageRecord(
        id=message_id or str(uuid4()),
        session_id=session.id,
        role="user",
        content=content,
    )
    db.add(message)
    await db.flush()
    if message.created_at is None:
        await db.refresh(message)
    context_message_ids = list(
        (
            await db.execute(
                select(ProjectMessageRecord.id)
                .where(ProjectMessageRecord.session_id == session.id)
                .order_by(ProjectMessageRecord.created_at, ProjectMessageRecord.id)
            )
        ).scalars()
    )
    snapshot = ProjectTurnService.build_snapshot(
        project_id=session.project_id,
        session_id=session.id,
        role=session.role,
        node_id=None,
        candidate_id=None,
        map_revision=None,
        content=content,
    )
    frozen_snapshot = {
        **snapshot,
        "context_version": len(context_message_ids),
        "context_message_id": message.id,
        "context_created_at": message.created_at.isoformat(),
        "context_message_ids": context_message_ids,
    }
    delivery = RuntimeInputDeliveryRecord(
        message_id=message.id,
        session_message_id=message.id,
        project_id=session.project_id,
        session_id=session.id,
        target_address=target.to_uri(),
        target_agent_id=target.agent_id,
        target_generation=target.generation,
        status="pending",
        attempt=0,
        idempotency_key=idempotency_key or f"test-turn-{uuid4().hex}",
        client_request_fingerprint=ProjectTurnService.client_request_fingerprint(
            session_id=session.id,
            content=content,
            node_id=None,
        ),
        active_session_id=session.id,
        turn_status="queued",
        version=1,
        execution_snapshot_json=frozen_snapshot,
        execution_snapshot_hash=ProjectTurnService.snapshot_hash(frozen_snapshot),
        context_version=len(context_message_ids),
        context_message_id=message.id,
        context_created_at=message.created_at,
        role=session.role,
        node_id=None,
        candidate_id=None,
        map_revision=None,
        trace_id=trace_id,
        provider_request_state="not_started",
        retryable=False,
        queued_at=utc_now_naive(),
    )
    db.add(delivery)
    await db.flush()
    return message, delivery


async def create_queued_turn(
    db: AsyncSession,
    session_id: str,
    *,
    content: str,
    target: AgentAddress,
    idempotency_key: str | None = None,
    node_id: str | None = None,
    candidate_id: str | None = None,
    map_revision: str | None = None,
    facade: LoggingFacade | None = None,
    trace_id: str | None = None,
) -> ProjectMessageReadSchema:
    """Create one production-valid queued Turn and return its persisted user message."""
    session = await ProjectSessionService.get(db, session_id)
    snapshot = ProjectTurnService.build_snapshot(
        project_id=session.project_id,
        session_id=session.id,
        role=session.role,
        node_id=node_id,
        candidate_id=candidate_id,
        map_revision=map_revision,
        content=content,
    )
    turn, created = await ProjectTurnService.create_or_get(
        db,
        session_id=session.id,
        content=content,
        idempotency_key=idempotency_key or f"test-turn-{uuid4().hex}",
        execution_snapshot=snapshot,
        target_address=target.to_uri(),
        target_agent_id=target.agent_id,
        target_generation=target.generation,
        trace_id=trace_id,
        facade=facade,
    )
    if not created:
        raise AssertionError("test Turn unexpectedly replayed")
    message = await db.get(ProjectMessageRecord, turn.user_message_id)
    if message is None:
        raise AssertionError("test Turn user message was not persisted")
    return ProjectMessageReadSchema.model_validate(message)
