"""Durable asynchronous Turn persistence and lifecycle transitions."""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from bridle.api.errors import ConflictError, NotFoundError, ValidationError
from bridle.features.sessions.schemas import (
    ProjectMessageReadSchema,
    ProjectTurnReadSchema,
    TurnStatus,
)
from bridle.logging.facade import LoggingFacade, get_logging_facade
from bridle.models.agent_runtime import RuntimeInputDeliveryRecord, RuntimeInputResultRecord
from bridle.models.project_message import (
    AgentConversationReceiptRecord,
    ProjectMessageRecord,
)
from bridle.models.project_session import ProjectSessionRecord
from bridle.utils.datetime_util import utc_now_naive

TERMINAL_TURN_STATUSES: Final[frozenset[str]] = frozenset(
    {"completed", "blocked", "failed", "interrupted", "cancelled"}
)
NONTERMINAL_TURN_STATUSES: Final[frozenset[str]] = frozenset(
    {"queued", "running", "retrying", "waiting_child"}
)
_ALL_TURN_STATUSES: Final[frozenset[str]] = TERMINAL_TURN_STATUSES | NONTERMINAL_TURN_STATUSES
_ALLOWED_TRANSITIONS: Final[dict[str, frozenset[str]]] = {
    "queued": frozenset({"running", "failed", "interrupted", "cancelled"}),
    "running": frozenset(
        {"retrying", "waiting_child", "completed", "blocked", "failed", "interrupted", "cancelled"}
    ),
    "retrying": frozenset({"running", "failed", "interrupted", "cancelled"}),
    "waiting_child": frozenset(
        {"running", "completed", "blocked", "failed", "interrupted", "cancelled"}
    ),
    "completed": frozenset(),
    "blocked": frozenset(),
    "failed": frozenset(),
    "interrupted": frozenset(),
    "cancelled": frozenset(),
}
_SNAPSHOT_FIELDS: Final[tuple[str, ...]] = (
    "project_id",
    "session_id",
    "role",
    "node_id",
    "candidate_id",
    "map_revision",
    "content_digest",
)
_CONTEXT_SNAPSHOT_FIELDS: Final[tuple[str, ...]] = (
    "context_version",
    "context_message_id",
    "context_created_at",
    "context_message_ids",
)


class ProjectTurnService:
    """Keep user messages and durable Turn state in one database transaction."""

    @staticmethod
    def build_snapshot(
        *,
        project_id: str,
        session_id: str,
        role: str,
        node_id: str | None,
        candidate_id: str | None,
        map_revision: str | None,
        content: str,
    ) -> dict[str, str | None]:
        """Freeze all execution identity fields and only a digest of user content."""
        return {
            "project_id": project_id,
            "session_id": session_id,
            "role": role,
            "node_id": ProjectTurnService._normalize_node_id(node_id),
            "candidate_id": candidate_id,
            "map_revision": map_revision,
            "content_digest": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        }

    @staticmethod
    def client_request_fingerprint(
        *,
        session_id: str,
        content: str,
        node_id: str | None,
    ) -> str:
        """Bind one client retry key to stable request input, not mutable server context."""
        request = {
            "session_id": session_id,
            "content_digest": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "node_id": ProjectTurnService._normalize_node_id(node_id),
        }
        return ProjectTurnService.snapshot_hash(request)

    @staticmethod
    def snapshot_hash(snapshot: Mapping[str, Any]) -> str:
        """Hash canonical JSON so a persisted execution snapshot cannot drift silently."""
        payload = json.dumps(
            dict(snapshot),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    @staticmethod
    async def create_or_get(
        db: AsyncSession,
        *,
        session_id: str,
        content: str,
        idempotency_key: str,
        execution_snapshot: Mapping[str, Any],
        target_address: str,
        target_agent_id: str,
        target_generation: int,
        trace_id: str | None = None,
        facade: LoggingFacade | None = None,
    ) -> tuple[ProjectTurnReadSchema, bool]:
        """Atomically create one user message and queued Turn, or return its idempotent replay."""
        logging = facade or get_logging_facade()
        request_fingerprint = ProjectTurnService.client_request_fingerprint(
            session_id=session_id,
            content=content,
            node_id=ProjectTurnService._optional_text(execution_snapshot.get("node_id")),
        )
        existing = await ProjectTurnService._find_by_idempotency(db, session_id, idempotency_key)
        if existing is not None:
            ProjectTurnService._verify_idempotent_replay(existing, request_fingerprint)
            ProjectTurnService._log_replay(logging, existing)
            return await ProjectTurnService._to_read(db, existing), False

        session = await ProjectTurnService._load_session(db, session_id)
        ProjectTurnService._validate_writable_session(session)
        snapshot = ProjectTurnService._validated_snapshot(
            execution_snapshot,
            session=session,
            content=content,
        )
        active = await ProjectTurnService._find_active(db, session_id)
        if active is not None:
            raise ProjectTurnService._active_turn_conflict(active)
        if not idempotency_key or not content:
            raise ValidationError(resource="turn", message="Turn content and idempotency key are required")
        if target_generation < 1 or not target_address or not target_agent_id:
            raise ValidationError(resource="turn", message="Turn runtime target is invalid")

        message = ProjectMessageRecord(session_id=session.id, role="user", content=content)
        db.add(message)
        project_id = session.project_id
        try:
            await db.flush()
            if message.created_at is None:
                await db.refresh(message)
            context_created_at = message.created_at
            visible_message_ids = list(
                (
                    await db.execute(
                        select(ProjectMessageRecord.id)
                        .where(ProjectMessageRecord.session_id == session.id)
                        .order_by(ProjectMessageRecord.created_at, ProjectMessageRecord.id)
                    )
                ).scalars()
            )
            context_message_ids = [
                visible_id for visible_id in visible_message_ids if visible_id != message.id
            ]
            context_message_ids.append(message.id)
            context_version = len(context_message_ids)
            frozen_snapshot = {
                **snapshot,
                "context_version": context_version,
                "context_message_id": message.id,
                "context_created_at": context_created_at.isoformat(),
                "context_message_ids": context_message_ids,
            }
            record = RuntimeInputDeliveryRecord(
                message_id=message.id,
                session_message_id=message.id,
                project_id=project_id,
                session_id=session.id,
                target_address=target_address,
                target_agent_id=target_agent_id,
                target_generation=target_generation,
                status="pending",
                attempt=0,
                idempotency_key=idempotency_key,
                client_request_fingerprint=request_fingerprint,
                active_session_id=session.id,
                turn_status="queued",
                version=1,
                execution_snapshot_json=frozen_snapshot,
                execution_snapshot_hash=ProjectTurnService.snapshot_hash(frozen_snapshot),
                context_version=context_version,
                context_message_id=message.id,
                context_created_at=context_created_at,
                role=str(snapshot["role"]),
                node_id=ProjectTurnService._optional_text(snapshot["node_id"]),
                candidate_id=ProjectTurnService._optional_text(snapshot["candidate_id"]),
                map_revision=ProjectTurnService._optional_text(snapshot["map_revision"]),
                trace_id=trace_id,
                provider_request_state="not_started",
                retryable=False,
                queued_at=utc_now_naive(),
            )
            db.add(record)
            await db.flush()
            await db.commit()
        except IntegrityError:
            await db.rollback()
            existing = await ProjectTurnService._find_by_idempotency(
                db,
                session_id,
                idempotency_key,
            )
            if existing is not None:
                ProjectTurnService._verify_idempotent_replay(existing, request_fingerprint)
                ProjectTurnService._log_replay(logging, existing)
                return await ProjectTurnService._to_read(db, existing), False
            active = await ProjectTurnService._find_active(db, session_id)
            if active is not None:
                raise ProjectTurnService._active_turn_conflict(active) from None
            ProjectTurnService._log_submission_failure(
                logging,
                session_id=session_id,
                project_id=project_id,
                trace_id=trace_id,
                error_code="IntegrityError",
            )
            raise
        except BaseException as exc:
            await db.rollback()
            ProjectTurnService._log_submission_failure(
                logging,
                session_id=session_id,
                project_id=project_id,
                trace_id=trace_id,
                error_code=type(exc).__name__,
            )
            raise
        await db.refresh(record)
        ProjectTurnService._log(
            logging,
            "turn.submitted",
            "completed",
            record,
            detail=ProjectTurnService._lifecycle_detail(record, from_status=None),
        )
        return await ProjectTurnService._to_read(db, record), True

    @staticmethod
    async def get(
        db: AsyncSession,
        turn_id: str,
        *,
        session_id: str | None = None,
    ) -> ProjectTurnReadSchema:
        record = await ProjectTurnService.get_record(db, turn_id)
        if session_id is not None and record.session_id != session_id:
            raise NotFoundError(resource="turn", details={"turn_id": turn_id})
        return await ProjectTurnService._to_read(db, record)

    @staticmethod
    async def get_record(db: AsyncSession, turn_id: str) -> RuntimeInputDeliveryRecord:
        record = (
            await db.execute(
                select(RuntimeInputDeliveryRecord).where(
                    RuntimeInputDeliveryRecord.message_id == turn_id
                )
            )
        ).scalar_one_or_none()
        if record is None:
            raise NotFoundError(resource="turn", details={"turn_id": turn_id})
        ProjectTurnService.verify_snapshot(record)
        return record

    @staticmethod
    async def list(
        db: AsyncSession,
        *,
        session_id: str,
    ) -> list[ProjectTurnReadSchema]:
        await ProjectTurnService._load_session(db, session_id)
        records = (
            await db.execute(
                select(RuntimeInputDeliveryRecord)
                .where(RuntimeInputDeliveryRecord.session_id == session_id)
                .order_by(
                    RuntimeInputDeliveryRecord.queued_at.desc(),
                    RuntimeInputDeliveryRecord.id.desc(),
                )
            )
        ).scalars().all()
        return [await ProjectTurnService._to_read(db, record) for record in records]

    @staticmethod
    async def list_context_messages(
        db: AsyncSession,
        turn_id: str,
    ) -> list[ProjectMessageReadSchema]:
        """Read only messages at or before the Turn's immutable submission boundary."""
        record = await ProjectTurnService.get_record(db, turn_id)
        ProjectTurnService.verify_snapshot(record)
        if record.context_message_id is None or record.context_created_at is None:
            raise ConflictError(
                resource="turn",
                message="Turn context boundary is missing",
                error_code="turn_snapshot_mismatch",
            )
        frozen_ids = list(record.execution_snapshot_json["context_message_ids"])
        messages = (
            await db.execute(
                select(ProjectMessageRecord)
                .where(ProjectMessageRecord.session_id == record.session_id)
            )
        ).scalars().all()
        messages_by_id = {message.id: message for message in messages}
        if any(message_id not in messages_by_id for message_id in frozen_ids):
            raise ConflictError(
                resource="turn",
                message="Turn context references a missing message",
                error_code="turn_snapshot_mismatch",
            )
        return [
            ProjectMessageReadSchema.model_validate(messages_by_id[message_id])
            for message_id in frozen_ids
        ]

    @staticmethod
    async def list_nonterminal(
        db: AsyncSession,
        *,
        session_id: str | None = None,
    ) -> list[ProjectTurnReadSchema]:
        statement = select(RuntimeInputDeliveryRecord).where(
            RuntimeInputDeliveryRecord.turn_status.in_(NONTERMINAL_TURN_STATUSES)
        )
        if session_id is not None:
            statement = statement.where(RuntimeInputDeliveryRecord.session_id == session_id)
        records = (
            await db.execute(
                statement.order_by(
                    RuntimeInputDeliveryRecord.queued_at,
                    RuntimeInputDeliveryRecord.id,
                )
            )
        ).scalars().all()
        return [await ProjectTurnService._to_read(db, record) for record in records]

    @staticmethod
    async def transition(
        db: AsyncSession,
        turn_id: str,
        target_status: TurnStatus,
        *,
        expected_version: int | None = None,
        attempt: int | None = None,
        provider_request_state: str | None = None,
        provider_request_id: str | None = None,
        error_code: str | None = None,
        error_summary: str | None = None,
        retryable: bool | None = None,
        facade: LoggingFacade | None = None,
    ) -> ProjectTurnReadSchema:
        record = await ProjectTurnService.get_record(db, turn_id)
        ProjectTurnService.verify_snapshot(record)
        source = record.turn_status
        if source in TERMINAL_TURN_STATUSES:
            if target_status == source:
                return await ProjectTurnService._to_read(db, record)
            raise ProjectTurnService._invalid_transition(turn_id, source, target_status)
        if (
            source not in _ALLOWED_TRANSITIONS
            or target_status not in _ALL_TURN_STATUSES
            or (target_status != source and target_status not in _ALLOWED_TRANSITIONS[source])
        ):
            raise ProjectTurnService._invalid_transition(turn_id, source, target_status)
        if expected_version is not None and record.version != expected_version:
            raise ProjectTurnService._version_conflict(turn_id, expected_version)
        changed_metadata = any(
            value is not None
            for value in (
                attempt,
                provider_request_state,
                provider_request_id,
                error_code,
                error_summary,
                retryable,
            )
        )
        if target_status == source and not changed_metadata:
            return await ProjectTurnService._to_read(db, record)

        logging = facade or get_logging_facade()
        values = ProjectTurnService._transition_values(
            record,
            target_status=target_status,
            attempt=attempt,
            provider_request_state=provider_request_state,
            provider_request_id=provider_request_id,
            error_code=error_code,
            error_summary=error_summary,
            retryable=retryable,
        )
        updated = await ProjectTurnService._cas_update(
            db,
            record,
            values,
            facade=logging,
            action="turn.lifecycle",
            from_status=source,
        )
        if updated is None:
            current = await ProjectTurnService._load_fresh(db, turn_id)
            ProjectTurnService.verify_snapshot(current)
            if (
                current.turn_status == target_status
                and current.turn_status in TERMINAL_TURN_STATUSES
            ):
                return await ProjectTurnService._to_read(db, current)
            if current.turn_status in TERMINAL_TURN_STATUSES:
                raise ProjectTurnService._invalid_transition(
                    turn_id,
                    current.turn_status,
                    target_status,
                )
            raise ProjectTurnService._version_conflict(turn_id, record.version)
        ProjectTurnService._log(
            logging,
            "turn.lifecycle",
            "completed",
            updated,
            detail=ProjectTurnService._lifecycle_detail(updated, from_status=source),
        )
        return await ProjectTurnService._to_read(db, updated)

    @staticmethod
    async def mark_provider_started(
        db: AsyncSession,
        turn_id: str,
        *,
        provider_request_id: str | None = None,
        facade: LoggingFacade | None = None,
    ) -> ProjectTurnReadSchema:
        record = await ProjectTurnService.get_record(db, turn_id)
        ProjectTurnService.verify_snapshot(record)
        if record.turn_status not in {"running", "retrying"}:
            raise ConflictError(
                resource="turn",
                message="Provider can only start for a running Turn",
                error_code="turn_invalid_transition",
            )
        if record.provider_request_state == "started":
            return await ProjectTurnService._to_read(db, record)
        logging = facade or get_logging_facade()
        values: dict[str, Any] = {
            "provider_request_state": "started",
            "provider_started_at": utc_now_naive(),
            "version": record.version + 1,
            "active_session_id": record.session_id,
            "finished_at": None,
            "updated_at": utc_now_naive(),
        }
        if provider_request_id is not None:
            values["provider_request_id"] = provider_request_id
        updated = await ProjectTurnService._cas_update(
            db,
            record,
            values,
            facade=logging,
            action="turn.provider_started",
            from_status=record.turn_status,
        )
        if updated is None:
            current = await ProjectTurnService._load_fresh(db, turn_id)
            if current.provider_request_state == "started":
                return await ProjectTurnService._to_read(db, current)
            if current.turn_status in TERMINAL_TURN_STATUSES:
                raise ProjectTurnService._invalid_transition(
                    turn_id,
                    current.turn_status,
                    current.turn_status,
                )
            raise ProjectTurnService._version_conflict(turn_id, record.version)
        ProjectTurnService._log(
            logging,
            "turn.provider_started",
            "completed",
            updated,
            detail=ProjectTurnService._lifecycle_detail(
                updated,
                from_status=record.turn_status,
            ),
        )
        return await ProjectTurnService._to_read(db, updated)

    @staticmethod
    async def persist_terminal_result(
        db: AsyncSession,
        turn_id: str,
        *,
        content: str,
        target_status: TurnStatus,
        conversation_events: Sequence[Mapping[str, Any]] = (),
        facade: LoggingFacade | None = None,
    ) -> tuple[ProjectMessageReadSchema, ProjectTurnReadSchema]:
        """Atomically fence cancellation and persist the assistant plus terminal Turn."""
        if target_status not in {"completed", "blocked"}:
            raise ValidationError(
                resource="turn",
                message="A provider result must complete or block its Turn",
            )
        logging = facade or get_logging_facade()
        record = await ProjectTurnService.get_record(db, turn_id)
        ProjectTurnService.verify_snapshot(record)
        correlation = ProjectTurnService._correlation(record)
        detail = ProjectTurnService._lifecycle_detail(
            record,
            from_status=record.turn_status,
        )
        detail["to"] = target_status
        normalized_events = ProjectTurnService._normalize_conversation_events(
            conversation_events,
            resource="turn_conversation_event",
        )
        detail["conversation_event_count"] = len(normalized_events)
        logging.info_event(
            "turn.result_commit",
            "started",
            detail=detail,
            **correlation,
        )
        try:
            existing = (
                await db.execute(
                    select(RuntimeInputResultRecord).where(
                        RuntimeInputResultRecord.message_id == turn_id
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                if record.turn_status != target_status:
                    raise ConflictError(
                        resource="turn",
                        message="Turn result conflicts with its terminal state",
                        error_code="turn_result_state_mismatch",
                        details={"turn_id": turn_id},
                    )
                assistant = await db.get(
                    ProjectMessageRecord,
                    existing.assistant_message_id,
                )
                if assistant is None:
                    raise ConflictError(
                        resource="turn",
                        message="Turn result references a missing assistant message",
                        error_code="turn_result_state_mismatch",
                        details={"turn_id": turn_id},
                    )
                return (
                    ProjectMessageReadSchema.model_validate(assistant),
                    await ProjectTurnService._to_read(db, record),
                )
            if record.turn_status not in {"running", "waiting_child"}:
                raise ProjectTurnService._invalid_transition(
                    turn_id,
                    record.turn_status,
                    target_status,
                )
            if record.provider_request_state != "started":
                raise ConflictError(
                    resource="turn",
                    message="Provider result arrived before its durable start barrier",
                    error_code="turn_provider_not_started",
                    details={"turn_id": turn_id},
                )

            values = ProjectTurnService._transition_values(
                record,
                target_status=target_status,
                attempt=None,
                provider_request_state="finished",
                provider_request_id=None,
                error_code=None,
                error_summary=None,
                retryable=None,
            )
            result = await db.execute(
                update(RuntimeInputDeliveryRecord)
                .where(
                    RuntimeInputDeliveryRecord.message_id == turn_id,
                    RuntimeInputDeliveryRecord.version == record.version,
                    RuntimeInputDeliveryRecord.turn_status == record.turn_status,
                    RuntimeInputDeliveryRecord.provider_request_state == "started",
                    RuntimeInputDeliveryRecord.cancel_requested_at.is_(None),
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await db.rollback()
                current = await ProjectTurnService._load_fresh(db, turn_id)
                if current.turn_status in TERMINAL_TURN_STATUSES:
                    raise ProjectTurnService._invalid_transition(
                        turn_id,
                        current.turn_status,
                        target_status,
                    )
                raise ProjectTurnService._version_conflict(turn_id, record.version)

            for event in normalized_events:
                db.add(ProjectMessageRecord(
                    session_id=record.session_id,
                    role=event["role"],
                    content=event["content"],
                    tool_calls=event["tool_calls"],
                    tool_result=event["tool_result"],
                ))
            if normalized_events:
                await db.flush()

            assistant = ProjectMessageRecord(
                session_id=record.session_id,
                role="assistant",
                content=content,
            )
            db.add(assistant)
            await db.flush()
            db.add(
                RuntimeInputResultRecord(
                    message_id=turn_id,
                    assistant_message_id=assistant.id,
                    status="handled",
                    handled_at=utc_now_naive(),
                )
            )
            await db.flush()
            await db.commit()
        except BaseException as exc:
            await db.rollback()
            logging.error_event(
                "turn.result_commit",
                "failed",
                error_code=type(exc).__name__,
                detail=detail,
                **correlation,
            )
            raise

        await db.refresh(assistant)
        updated = await ProjectTurnService._load_fresh(db, turn_id)
        ProjectTurnService._log(
            logging,
            "turn.result_commit",
            "completed",
            updated,
            detail=ProjectTurnService._lifecycle_detail(
                updated,
                from_status=record.turn_status,
            ),
        )
        return (
            ProjectMessageReadSchema.model_validate(assistant),
            await ProjectTurnService._to_read(db, updated),
        )

    @staticmethod
    async def cancel(
        db: AsyncSession,
        turn_id: str,
        *,
        facade: LoggingFacade | None = None,
    ) -> ProjectTurnReadSchema:
        return await ProjectTurnService._cancel_with_cas(
            db,
            turn_id,
            finalize=True,
            facade=facade,
        )

    @staticmethod
    async def request_cancel(
        db: AsyncSession,
        turn_id: str,
        *,
        facade: LoggingFacade | None = None,
    ) -> ProjectTurnReadSchema:
        return await ProjectTurnService._cancel_with_cas(
            db,
            turn_id,
            finalize=False,
            facade=facade,
        )

    @staticmethod
    def verify_snapshot(record: RuntimeInputDeliveryRecord) -> None:
        snapshot = record.execution_snapshot_json
        if not isinstance(snapshot, dict):
            raise ProjectTurnService._snapshot_mismatch(record)
        frozen_ids = snapshot.get("context_message_ids")
        boundary_matches = (
            all(field in snapshot for field in _CONTEXT_SNAPSHOT_FIELDS)
            and isinstance(frozen_ids, list)
            and all(isinstance(message_id, str) for message_id in frozen_ids)
            and len(frozen_ids) == len(set(frozen_ids))
            and len(frozen_ids) == record.context_version
            and bool(frozen_ids)
            and frozen_ids[-1] == record.context_message_id
            and snapshot["context_version"] == record.context_version
            and snapshot["context_message_id"] == record.context_message_id
            and snapshot["context_created_at"]
            == (
                record.context_created_at.isoformat()
                if record.context_created_at is not None
                else None
            )
        )
        identity_matches = (
            snapshot.get("project_id") == record.project_id
            and snapshot.get("session_id") == record.session_id
            and snapshot.get("role") == record.role
            and snapshot.get("node_id") == record.node_id
            and snapshot.get("candidate_id") == record.candidate_id
            and snapshot.get("map_revision") == record.map_revision
        )
        if (
            ProjectTurnService.snapshot_hash(snapshot) != record.execution_snapshot_hash
            or not boundary_matches
            or not identity_matches
        ):
            raise ProjectTurnService._snapshot_mismatch(record)

    @staticmethod
    def _snapshot_mismatch(record: RuntimeInputDeliveryRecord) -> ConflictError:
        return ConflictError(
            resource="turn",
            message="Turn execution snapshot does not match its durable hash",
            details={"turn_id": record.message_id},
            error_code="turn_snapshot_mismatch",
        )

    @staticmethod
    def verify_submission_content(
        record: RuntimeInputDeliveryRecord,
        content: str,
    ) -> None:
        """Verify persisted message content without rebuilding mutable server snapshot fields."""
        ProjectTurnService.verify_snapshot(record)
        snapshot = record.execution_snapshot_json
        fingerprint = ProjectTurnService.client_request_fingerprint(
            session_id=record.session_id,
            content=content,
            node_id=ProjectTurnService._optional_text(snapshot.get("node_id")),
        )
        if fingerprint != record.client_request_fingerprint:
            raise ConflictError(
                resource="turn",
                message="Turn persisted input does not match its client request fingerprint",
                details={"turn_id": record.message_id},
                error_code="turn_snapshot_mismatch",
            )

    @staticmethod
    async def _load_session(db: AsyncSession, session_id: str) -> ProjectSessionRecord:
        record = (
            await db.execute(
                select(ProjectSessionRecord).where(ProjectSessionRecord.id == session_id)
            )
        ).scalar_one_or_none()
        if record is None:
            raise NotFoundError(resource="project_session", details={"session_id": session_id})
        return record

    @staticmethod
    def _validate_writable_session(session: ProjectSessionRecord) -> None:
        if session.status != "active":
            raise ConflictError(
                resource="project_session",
                message="Closed sessions cannot accept new Turns",
                error_code="project_session_closed",
            )
        if not Path(session.project_path_snapshot).is_dir():
            raise ConflictError(
                resource="project_session",
                message="Project path is unavailable; history is read-only",
                error_code="project_unavailable_read_only",
            )

    @staticmethod
    def _validated_snapshot(
        snapshot: Mapping[str, Any],
        *,
        session: ProjectSessionRecord,
        content: str,
    ) -> dict[str, Any]:
        if any(field not in snapshot for field in _SNAPSHOT_FIELDS):
            raise ValidationError(resource="turn", message="Turn execution snapshot is incomplete")
        frozen = {
            "project_id": str(snapshot["project_id"]),
            "session_id": str(snapshot["session_id"]),
            "role": str(snapshot["role"]),
            "node_id": ProjectTurnService._normalize_node_id(
                ProjectTurnService._optional_text(snapshot["node_id"])
            ),
            "candidate_id": ProjectTurnService._optional_text(snapshot["candidate_id"]),
            "map_revision": ProjectTurnService._optional_text(snapshot["map_revision"]),
            "content_digest": str(snapshot["content_digest"]),
        }
        expected = ProjectTurnService.build_snapshot(
            project_id=session.project_id,
            session_id=session.id,
            role=session.role,
            node_id=ProjectTurnService._optional_text(frozen["node_id"]),
            candidate_id=ProjectTurnService._optional_text(frozen["candidate_id"]),
            map_revision=ProjectTurnService._optional_text(frozen["map_revision"]),
            content=content,
        )
        if frozen != expected:
            raise ConflictError(
                resource="turn",
                message="Turn execution snapshot does not match submission context",
                error_code="turn_snapshot_mismatch",
            )
        return frozen

    @staticmethod
    async def _find_by_idempotency(
        db: AsyncSession,
        session_id: str,
        idempotency_key: str,
    ) -> RuntimeInputDeliveryRecord | None:
        return (
            await db.execute(
                select(RuntimeInputDeliveryRecord).where(
                    RuntimeInputDeliveryRecord.session_id == session_id,
                    RuntimeInputDeliveryRecord.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()

    @staticmethod
    async def _find_active(
        db: AsyncSession,
        session_id: str,
    ) -> RuntimeInputDeliveryRecord | None:
        return (
            await db.execute(
                select(RuntimeInputDeliveryRecord).where(
                    RuntimeInputDeliveryRecord.active_session_id == session_id
                )
            )
        ).scalar_one_or_none()

    @staticmethod
    def _active_turn_conflict(record: RuntimeInputDeliveryRecord) -> ConflictError:
        return ConflictError(
            resource="turn",
            message="The session already has an active Turn",
            details={"turn_id": record.message_id, "status": record.turn_status},
            error_code="session_turn_in_progress",
        )

    @staticmethod
    def _verify_idempotent_replay(
        record: RuntimeInputDeliveryRecord,
        request_fingerprint: str,
    ) -> None:
        ProjectTurnService.verify_snapshot(record)
        if record.client_request_fingerprint != request_fingerprint:
            raise ConflictError(
                resource="turn",
                message="Idempotency key was already used for a different Turn request",
                details={"turn_id": record.message_id},
                error_code="turn_idempotency_conflict",
            )

    @staticmethod
    def _transition_values(
        record: RuntimeInputDeliveryRecord,
        *,
        target_status: TurnStatus,
        attempt: int | None,
        provider_request_state: str | None,
        provider_request_id: str | None,
        error_code: str | None,
        error_summary: str | None,
        retryable: bool | None,
    ) -> dict[str, Any]:
        now = utc_now_naive()
        values: dict[str, Any] = {
            "turn_status": target_status,
            "version": record.version + 1,
            "updated_at": now,
        }
        if attempt is not None:
            values["attempt"] = attempt
        if provider_request_state is not None:
            values["provider_request_state"] = provider_request_state
        if provider_request_id is not None:
            values["provider_request_id"] = provider_request_id
        if error_code is not None:
            values["error_code"] = error_code
        if error_summary is not None:
            values["error_summary"] = error_summary
        if retryable is not None:
            values["retryable"] = retryable
        if target_status == "running" and record.started_at is None:
            values["started_at"] = now
        if target_status == "waiting_child":
            values["waiting_child_at"] = now
        if target_status in TERMINAL_TURN_STATUSES:
            values["active_session_id"] = None
            values["finished_at"] = now
            if target_status in {"completed", "blocked"}:
                values["provider_request_state"] = "finished"
            elif target_status == "interrupted":
                values["provider_request_state"] = "interrupted"
            elif target_status == "cancelled":
                values["provider_request_state"] = "cancelled"
                values["cancel_requested_at"] = now
            elif target_status == "failed" and record.provider_request_state == "started":
                values["provider_request_state"] = "finished"
        else:
            values["active_session_id"] = record.session_id
            values["finished_at"] = None
        return values

    @staticmethod
    async def _cas_update(
        db: AsyncSession,
        record: RuntimeInputDeliveryRecord,
        values: Mapping[str, Any],
        *,
        facade: LoggingFacade,
        action: str,
        from_status: str,
    ) -> RuntimeInputDeliveryRecord | None:
        correlation = ProjectTurnService._correlation(record)
        detail = {
            "turn_id": record.message_id,
            "version": values.get("version", record.version),
            "from": from_status,
            "to": values.get("turn_status", record.turn_status),
            "attempt": values.get("attempt", record.attempt),
            "provider_state": values.get(
                "provider_request_state",
                record.provider_request_state,
            ),
        }
        try:
            result = await db.execute(
                update(RuntimeInputDeliveryRecord)
                .where(
                    RuntimeInputDeliveryRecord.message_id == record.message_id,
                    RuntimeInputDeliveryRecord.version == record.version,
                    RuntimeInputDeliveryRecord.turn_status == record.turn_status,
                )
                .values(**dict(values))
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                await db.rollback()
                return None
            await db.commit()
        except BaseException as exc:
            await db.rollback()
            facade.error_event(
                action,
                "failed",
                error_code=type(exc).__name__,
                detail=detail,
                **correlation,
            )
            raise
        return await ProjectTurnService._load_fresh(db, record.message_id)

    @staticmethod
    async def _cancel_with_cas(
        db: AsyncSession,
        turn_id: str,
        *,
        finalize: bool,
        facade: LoggingFacade | None,
    ) -> ProjectTurnReadSchema:
        logging = facade or get_logging_facade()
        for _ in range(8):
            record = await ProjectTurnService._load_fresh(db, turn_id)
            ProjectTurnService.verify_snapshot(record)
            if record.turn_status in TERMINAL_TURN_STATUSES:
                return await ProjectTurnService._to_read(db, record)
            if not finalize and record.cancel_requested_at is not None:
                return await ProjectTurnService._to_read(db, record)
            source = record.turn_status
            now = utc_now_naive()
            values: dict[str, Any] = {
                "version": record.version + 1,
                "cancel_requested_at": now,
                "updated_at": now,
            }
            action = "turn.cancel_requested"
            if finalize:
                values.update(
                    {
                        "turn_status": "cancelled",
                        "active_session_id": None,
                        "finished_at": now,
                        "provider_request_state": "cancelled",
                    }
                )
                action = "turn.cancelled"
            else:
                values.update(
                    {
                        "turn_status": source,
                        "active_session_id": record.session_id,
                        "finished_at": None,
                    }
                )
            updated = await ProjectTurnService._cas_update(
                db,
                record,
                values,
                facade=logging,
                action=action,
                from_status=source,
            )
            if updated is None:
                continue
            if finalize:
                ProjectTurnService._log(
                    logging,
                    "turn.lifecycle",
                    "completed",
                    updated,
                    detail=ProjectTurnService._lifecycle_detail(
                        updated,
                        from_status=source,
                    ),
                )
            ProjectTurnService._log(
                logging,
                action,
                "completed",
                updated,
                detail=ProjectTurnService._lifecycle_detail(
                    updated,
                    from_status=source,
                ),
            )
            return await ProjectTurnService._to_read(db, updated)
        raise ProjectTurnService._version_conflict(turn_id, None)

    @staticmethod
    async def _load_fresh(
        db: AsyncSession,
        turn_id: str,
    ) -> RuntimeInputDeliveryRecord:
        record = (
            await db.execute(
                select(RuntimeInputDeliveryRecord)
                .where(RuntimeInputDeliveryRecord.message_id == turn_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if record is None:
            raise NotFoundError(resource="turn", details={"turn_id": turn_id})
        return record

    @staticmethod
    def _invalid_transition(
        turn_id: str,
        source: str,
        target: str,
    ) -> ConflictError:
        return ConflictError(
            resource="turn",
            message="Turn state transition is not allowed",
            details={"turn_id": turn_id, "from": source, "to": target},
            error_code="turn_invalid_transition",
        )

    @staticmethod
    def _version_conflict(
        turn_id: str,
        expected_version: int | None,
    ) -> ConflictError:
        details: dict[str, Any] = {"turn_id": turn_id}
        if expected_version is not None:
            details["expected_version"] = expected_version
        return ConflictError(
            resource="turn",
            message="Turn version changed",
            details=details,
            error_code="turn_version_conflict",
        )

    @staticmethod
    async def _to_read(
        db: AsyncSession,
        record: RuntimeInputDeliveryRecord,
    ) -> ProjectTurnReadSchema:
        ProjectTurnService.verify_snapshot(record)
        result = (
            await db.execute(
                select(RuntimeInputResultRecord).where(
                    RuntimeInputResultRecord.message_id == record.message_id
                )
            )
        ).scalar_one_or_none()
        return ProjectTurnReadSchema(
            turn_id=record.message_id,
            session_id=record.session_id,
            project_id=record.project_id,
            user_message_id=record.session_message_id,
            status=record.turn_status,
            attempt=record.attempt,
            version=record.version,
            snapshot_hash=record.execution_snapshot_hash,
            context_version=record.context_version,
            context_message_id=record.context_message_id,
            context_created_at=record.context_created_at,
            role=record.role,
            node_id=record.node_id,
            candidate_id=record.candidate_id,
            map_revision=record.map_revision,
            provider_request_state=record.provider_request_state,
            result_message_id=result.assistant_message_id if result is not None else None,
            error_code=record.error_code,
            error_summary=record.error_summary,
            retryable=record.retryable,
            cancel_requested_at=record.cancel_requested_at,
            queued_at=record.queued_at,
            started_at=record.started_at,
            provider_started_at=record.provider_started_at,
            waiting_child_at=record.waiting_child_at,
            finished_at=record.finished_at,
            created_at=record.created_at,
            updated_at=record.updated_at,
        )

    @staticmethod
    def _optional_text(value: Any) -> str | None:
        if value is None:
            return None
        return str(value)

    @staticmethod
    def _normalize_node_id(node_id: str | None) -> str | None:
        if node_id is None:
            return None
        normalized = node_id.strip()
        return normalized or None

    @staticmethod
    def _correlation(record: RuntimeInputDeliveryRecord) -> dict[str, Any]:
        return {
            "trace_id": record.trace_id,
            "message_id": record.message_id,
            "project_id": record.project_id,
            "session_id": record.session_id,
            "agent_id": record.target_agent_id,
            "generation": record.target_generation,
            "node_id": record.node_id,
        }

    @staticmethod
    def _lifecycle_detail(
        record: RuntimeInputDeliveryRecord,
        *,
        from_status: str | None,
    ) -> dict[str, Any]:
        return {
            "turn_id": record.message_id,
            "version": record.version,
            "from": from_status,
            "to": record.turn_status,
            "attempt": record.attempt,
            "provider_state": record.provider_request_state,
        }

    @staticmethod
    def _log(
        facade: LoggingFacade,
        action: str,
        status: str,
        record: RuntimeInputDeliveryRecord,
        *,
        detail: dict[str, Any],
    ) -> None:
        facade.info_event(
            action,
            status,
            detail=detail,
            **ProjectTurnService._correlation(record),
        )

    @staticmethod
    def _log_replay(facade: LoggingFacade, record: RuntimeInputDeliveryRecord) -> None:
        ProjectTurnService._log(
            facade,
            "turn.idempotency_replayed",
            "completed",
            record,
            detail=ProjectTurnService._lifecycle_detail(
                record,
                from_status=record.turn_status,
            ),
        )

    @staticmethod
    def _log_submission_failure(
        facade: LoggingFacade,
        *,
        session_id: str,
        project_id: str,
        trace_id: str | None,
        error_code: str,
    ) -> None:
        facade.error_event(
            "turn.submission",
            "failed",
            trace_id=trace_id,
            session_id=session_id,
            project_id=project_id,
            error_code=error_code,
            detail={"phase": "database_commit"},
        )
    @staticmethod
    def _normalize_conversation_events(
        conversation_events: Sequence[Mapping[str, Any]],
        *,
        resource: str,
    ) -> list[dict[str, Any]]:
        normalized_events: list[dict[str, Any]] = []
        for index, event in enumerate(conversation_events):
            role = str(event.get("role") or "")
            event_content = event.get("content")
            if not isinstance(event_content, str):
                raise ValidationError(
                    resource=resource,
                    message=f"Conversation event {index} requires string content",
                )
            if role == "assistant":
                tool_calls = event.get("tool_calls")
                if not isinstance(tool_calls, list) or not tool_calls:
                    raise ValidationError(
                        resource=resource,
                        message=f"Assistant event {index} requires tool calls",
                    )
                normalized_events.append(
                    {
                        "role": role,
                        "content": event_content,
                        "tool_calls": tool_calls,
                        "tool_result": None,
                    }
                )
            elif role == "tool":
                tool_result = event.get("tool_result")
                if not isinstance(tool_result, Mapping):
                    raise ValidationError(
                        resource=resource,
                        message=f"Tool event {index} requires a structured result",
                    )
                normalized_events.append(
                    {
                        "role": role,
                        "content": event_content,
                        "tool_calls": None,
                        "tool_result": dict(tool_result),
                    }
                )
            else:
                raise ValidationError(
                    resource=resource,
                    message=f"Conversation event {index} has unsupported role",
                )
        return normalized_events

    @staticmethod
    async def persist_agent_conversation_events(
        db: AsyncSession,
        *,
        session_id: str,
        agent_id: str,
        agent_generation: int,
        attempt_id: str,
        final_content: str,
        conversation_events: Sequence[Mapping[str, Any]] = (),
        trace_id: str | None = None,
        message_id: str | None = None,
        facade: LoggingFacade | None = None,
    ) -> int:
        """Persist one child attempt's tool transcript and final response exactly once."""
        started = time.perf_counter()
        logging = facade or get_logging_facade()
        normalized_agent_id = str(agent_id).strip()
        normalized_attempt_id = str(attempt_id).strip()
        if not normalized_agent_id or not normalized_attempt_id or agent_generation < 1:
            raise ValidationError(
                resource="agent_conversation",
                message="Agent conversation identity is invalid",
            )
        if not isinstance(final_content, str):
            raise ValidationError(
                resource="agent_conversation",
                message="Agent conversation final content must be a string",
            )
        events = ProjectTurnService._normalize_conversation_events(
            conversation_events,
            resource="agent_conversation_event",
        )
        final_event = {
            "role": "assistant",
            "content": final_content,
            "tool_calls": None,
            "tool_result": None,
        }
        transcript = [*events, final_event]
        transcript_fingerprint = hashlib.sha256(
            json.dumps(
                transcript,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        message_count = len(transcript)
        session = await ProjectTurnService._load_session(db, session_id)
        correlation = {
            "trace_id": trace_id,
            "message_id": message_id,
            "project_id": session.project_id,
            "session_id": session_id,
            "agent_id": normalized_agent_id,
            "generation": agent_generation,
        }
        detail = {
            "attempt_id": normalized_attempt_id,
            "conversation_event_count": len(events),
        }
        logging.info_event(
            "agent_conversation.commit",
            "started",
            detail=detail,
            **correlation,
        )
        try:
            claim = await db.execute(
                sqlite_insert(AgentConversationReceiptRecord)
                .values(
                    session_id=session_id,
                    attempt_id=normalized_attempt_id,
                    agent_id=normalized_agent_id,
                    agent_generation=agent_generation,
                    transcript_fingerprint=transcript_fingerprint,
                    message_count=message_count,
                )
                .on_conflict_do_nothing(
                    index_elements=["session_id", "attempt_id"]
                )
            )
            claimed = claim.rowcount == 1
            if not claimed:
                receipt = await db.scalar(
                    select(AgentConversationReceiptRecord).where(
                        AgentConversationReceiptRecord.session_id == session_id,
                        AgentConversationReceiptRecord.attempt_id
                        == normalized_attempt_id,
                    )
                )
                if (
                    receipt is None
                    or receipt.agent_id != normalized_agent_id
                    or receipt.agent_generation != agent_generation
                    or receipt.transcript_fingerprint != transcript_fingerprint
                    or receipt.message_count != message_count
                ):
                    raise ConflictError(
                        resource="agent_conversation",
                        message="Attempt history is bound to another transcript",
                        error_code="agent_conversation_identity_conflict",
                        details={"attempt_id": normalized_attempt_id},
                    )
                await db.commit()
                logging.info_event(
                    "agent_conversation.commit",
                    "completed",
                    duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
                    detail={**detail, "idempotent_replay": True},
                    **correlation,
                )
                return receipt.message_count

            existing = (
                await db.execute(
                    select(ProjectMessageRecord)
                    .where(
                        ProjectMessageRecord.session_id == session_id,
                        ProjectMessageRecord.attempt_id == normalized_attempt_id,
                    )
                    .order_by(ProjectMessageRecord.sequence_no)
                )
            ).scalars().all()
            if existing:
                existing_transcript = [
                    {
                        "role": row.role,
                        "content": row.content,
                        "tool_calls": row.tool_calls,
                        "tool_result": row.tool_result,
                    }
                    for row in existing
                ]
                existing_fingerprint = hashlib.sha256(
                    json.dumps(
                        existing_transcript,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                if (
                    len(existing) != message_count
                    or existing_fingerprint != transcript_fingerprint
                    or any(
                        row.agent_id != normalized_agent_id
                        or row.agent_generation != agent_generation
                        for row in existing
                    )
                ):
                    raise ConflictError(
                        resource="agent_conversation",
                        message="Attempt history is bound to another transcript",
                        error_code="agent_conversation_identity_conflict",
                        details={"attempt_id": normalized_attempt_id},
                    )
                await db.commit()
                logging.info_event(
                    "agent_conversation.commit",
                    "completed",
                    duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
                    detail={**detail, "idempotent_replay": True},
                    **correlation,
                )
                return len(existing)

            for event in transcript:
                db.add(
                    ProjectMessageRecord(
                        session_id=session_id,
                        agent_id=normalized_agent_id,
                        agent_generation=agent_generation,
                        attempt_id=normalized_attempt_id,
                        role=event["role"],
                        content=event["content"],
                        tool_calls=event["tool_calls"],
                        tool_result=event["tool_result"],
                    )
                )
            await db.flush()
            await db.commit()
        except BaseException as exc:
            await db.rollback()
            if isinstance(exc, (ConflictError, ValidationError, NotFoundError)):
                error_code = exc.api_error.code
            elif isinstance(exc, IntegrityError):
                error_code = "agent_conversation_storage_conflict"
            else:
                error_code = "agent_conversation_persistence_failed"
            logging.error_event(
                "agent_conversation.commit",
                "failed",
                duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
                error_code=error_code,
                detail=detail,
                **correlation,
            )
            raise
        logging.info_event(
            "agent_conversation.commit",
            "completed",
            duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
            detail={**detail, "idempotent_replay": False},
            **correlation,
        )
        return message_count
