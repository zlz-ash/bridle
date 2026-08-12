"""Parent input and child-result coordination over durable application and Mail stores."""
from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bridle.agent.runtime.mailbox import AgentAddress, MailEnvelope
from bridle.agent.runtime.persistent_mailbox import PersistentMailbox
from bridle.api.errors import ConflictError
from bridle.features.sessions.schemas import ProjectMessageReadSchema
from bridle.logging.facade import LoggingFacade, get_logging_facade
from bridle.models.agent_runtime import (
    RuntimeChildAttemptReceiptRecord,
    RuntimeInputDeliveryRecord,
    RuntimeInputResultRecord,
)
from bridle.models.project_message import ProjectMessageRecord

Provider = Callable[[str], Awaitable[str]]
DestroyCallback = Callable[[], Awaitable[None]]
MailboxFactory = Callable[[str], PersistentMailbox]
ChildResultApplier = Callable[[str, dict], object]
ChildResultResolutionProbe = Callable[[str], bool]


@dataclass(frozen=True)
class PreparedInputResult:
    """Keep one provider reply process-local until all Turn post-work succeeds."""

    message_id: str
    session_id: str
    content: str


class ParentChildRuntimeCoordinator:
    """Serialize each durable input and publish child results before destruction."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession] | None,
        *,
        mailbox_for_project: MailboxFactory | None = None,
        facade: LoggingFacade | None = None,
        trace_id: str | None = None,
    ) -> None:
        self._sessions = sessions
        self._mailbox_for_project = mailbox_for_project
        self._logging = facade or get_logging_facade()
        self._trace_id = trace_id
        self._input_locks: dict[str, asyncio.Lock] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._child_result_locks: dict[str, asyncio.Lock] = {}
        self._applied_child_attempts: set[str] = set()
        self._destroyed_child_attempts: set[str] = set()
        self._lock = asyncio.Lock()

    async def handle_input(
        self,
        message_id: str,
        provider: Provider,
        *,
        trace_id: str | None = None,
        defer_result: bool = False,
    ) -> ProjectMessageReadSchema | PreparedInputResult:
        """Wait for and persist one provider reply, deduplicated by input message ID."""
        if self._sessions is None:
            raise RuntimeError("runtime_sessions_required")
        async with self._lock:
            message_lock = self._input_locks.setdefault(message_id, asyncio.Lock())
        async with message_lock:
            async with self._sessions() as session:
                delivery = await self._delivery(session, message_id)
                result = await self._result(session, message_id)
                if result is not None:
                    assistant = await session.get(
                        ProjectMessageRecord, result.assistant_message_id
                    )
                    if assistant is not None:
                        reused = ProjectMessageReadSchema.model_validate(assistant)
                        object.__setattr__(reused, "_runtime_result_reused", True)
                        return reused
                user_message = await session.get(
                    ProjectMessageRecord, delivery.session_message_id
                )
                if user_message is None:
                    raise RuntimeError("runtime_input_message_missing")
                content = user_message.content
                session_id = delivery.session_id

            async with self._lock:
                session_lock = self._session_locks.setdefault(session_id, asyncio.Lock())
            async with session_lock:
                return await self._run_provider_and_persist(
                    message_id,
                    content,
                    provider,
                    trace_id=trace_id,
                    defer_result=defer_result,
                )

    async def _run_provider_and_persist(
        self,
        message_id: str,
        content: str,
        provider: Provider,
        *,
        trace_id: str | None = None,
        defer_result: bool = False,
    ) -> ProjectMessageReadSchema | PreparedInputResult:
        if self._sessions is None:
            raise RuntimeError("runtime_sessions_required")
        async with self._sessions() as session:
            delivery = await self._delivery(session, message_id)
            result = await self._result(session, message_id)
            if result is not None:
                assistant = await session.get(ProjectMessageRecord, result.assistant_message_id)
                if assistant is not None:
                    reused = ProjectMessageReadSchema.model_validate(assistant)
                    object.__setattr__(reused, "_runtime_result_reused", True)
                    return reused
        try:
            reply_content = await provider(content)
        except Exception as exc:
            self._logging.error_event(
                "runtime_parent.input_failed",
                "failed",
                trace_id=trace_id or self._trace_id,
                message_id=message_id,
                project_id=delivery.project_id,
                agent_id=delivery.target_agent_id,
                generation=delivery.target_generation,
                session_id=delivery.session_id,
                error_code=type(exc).__name__,
                detail={"attempt": delivery.attempt},
            )
            raise

        if defer_result:
            return PreparedInputResult(
                message_id=message_id,
                session_id=delivery.session_id,
                content=reply_content,
            )

        async with self._sessions() as session:
            delivery = await self._delivery(session, message_id)
            result = await self._result(session, message_id)
            if result is not None:
                assistant = await session.get(ProjectMessageRecord, result.assistant_message_id)
                if assistant is not None:
                    reused = ProjectMessageReadSchema.model_validate(assistant)
                    object.__setattr__(reused, "_runtime_result_reused", True)
                    return reused
            assistant = ProjectMessageRecord(
                session_id=delivery.session_id,
                agent_id=delivery.target_agent_id,
                agent_generation=delivery.target_generation,
                role="assistant",
                content=reply_content,
            )
            session.add(assistant)
            await session.flush()
            session.add(
                RuntimeInputResultRecord(
                    message_id=message_id,
                    assistant_message_id=assistant.id,
                    status="handled",
                    handled_at=datetime.now(UTC).replace(tzinfo=None),
                )
            )
            await session.commit()
            await session.refresh(assistant)
            self._logging.info_event(
                "runtime_parent.input_handled",
                "completed",
                trace_id=trace_id or self._trace_id,
                message_id=message_id,
                project_id=delivery.project_id,
                agent_id=delivery.target_agent_id,
                generation=delivery.target_generation,
                session_id=delivery.session_id,
                detail={
                    "attempt": delivery.attempt,
                    "message_sequence": assistant.sequence_no,
                },
            )
            return ProjectMessageReadSchema.model_validate(assistant)

    async def deliver_child_result(
        self,
        *,
        attempt_id: str,
        result_message_id: str,
        source: AgentAddress,
        target: AgentAddress,
        payload: dict,
        destroy: DestroyCallback,
        destroy_required: bool = True,
        apply_result: ChildResultApplier | None = None,
        result_is_resolved: ChildResultResolutionProbe | None = None,
        mailbox: PersistentMailbox | None = None,
        trace_id: str | None = None,
    ) -> bool:
        """Finalize one child attempt after Mail ack, apply, and Host destroy."""
        async with self._lock:
            attempt_lock = self._child_result_locks.setdefault(
                attempt_id,
                asyncio.Lock(),
            )
        async with attempt_lock:
            return await self._deliver_child_result_locked(
                attempt_id=attempt_id,
                result_message_id=result_message_id,
                source=source,
                target=target,
                payload=payload,
                destroy=destroy,
                destroy_required=destroy_required,
                apply_result=apply_result,
                result_is_resolved=result_is_resolved,
                mailbox=mailbox,
                trace_id=trace_id,
            )

    async def _deliver_child_result_locked(
        self,
        *,
        attempt_id: str,
        result_message_id: str,
        source: AgentAddress,
        target: AgentAddress,
        payload: dict,
        destroy: DestroyCallback,
        destroy_required: bool,
        apply_result: ChildResultApplier | None,
        result_is_resolved: ChildResultResolutionProbe | None,
        mailbox: PersistentMailbox | None,
        trace_id: str | None,
    ) -> bool:
        log_trace_id = trace_id or self._trace_id
        detail = {
            "attempt_id": attempt_id,
            "result_message_id": result_message_id,
        }
        self._logging.info_event(
            "runtime_child.result_delivery",
            "started",
            trace_id=log_trace_id,
            message_id=result_message_id,
            project_id=target.project_id,
            agent_id=source.agent_id,
            generation=source.generation,
            detail=detail,
        )
        completed_receipt = await self._child_result_receipt(attempt_id)
        if completed_receipt is not None:
            try:
                self._validate_child_result_receipt(
                    completed_receipt,
                    attempt_id=attempt_id,
                    result_message_id=result_message_id,
                    source=source,
                )
            except ConflictError as exc:
                self._logging.error_event(
                    "runtime_child.result_delivery",
                    "failed",
                    trace_id=log_trace_id,
                    message_id=result_message_id,
                    project_id=target.project_id,
                    agent_id=source.agent_id,
                    generation=source.generation,
                    error_code=exc.api_error.code,
                    detail={
                        **detail,
                        "phase": "receipt_identity",
                        "mismatched_fields": exc.api_error.details[
                            "mismatched_fields"
                        ],
                    },
                )
                raise
            self._logging.info_event(
                "runtime_child.result_delivered",
                "existing",
                trace_id=log_trace_id,
                message_id=result_message_id,
                project_id=target.project_id,
                agent_id=source.agent_id,
                generation=source.generation,
                detail=detail,
            )
            return True
        if mailbox is None and self._mailbox_for_project is None:
            raise RuntimeError("runtime_mailbox_required")
        target_mailbox = (
            mailbox
            if mailbox is not None
            else self._mailbox_for_project(target.project_id)  # type: ignore[misc]
        )
        phase = "mail_enqueue"
        try:
            result = target_mailbox.enqueue(
                MailEnvelope(
                    message_id=result_message_id,
                    message_type="child-result",
                    source=source,
                    target=target,
                    payload=payload,
                )
            )
            if result.status not in {"inserted", "existing"}:
                self._logging.warn_event(
                    "runtime_child.result_retry",
                    "retry",
                    trace_id=log_trace_id,
                    message_id=result_message_id,
                    project_id=target.project_id,
                    agent_id=source.agent_id,
                    generation=source.generation,
                    error_code=f"mail_{result.status}",
                    detail={
                        **detail,
                        "phase": phase,
                        "mail_attempt": max(1, result.attempt),
                    },
                )
                return False

            phase = "mail_ack"
            mail_acked = self._mail_result_is_delivered(
                target_mailbox,
                result_message_id,
            )
            mail_acked_now = False
            if not mail_acked:
                claimed = target_mailbox.claim(target)
                while (
                    claimed.status == "claimed"
                    and claimed.message_id != result_message_id
                ):
                    if claimed.lease_token is None or claimed.message_id is None:
                        return False
                    target_mailbox.nack(
                        claimed.message_id,
                        claimed.lease_token,
                        target=target,
                    )
                    claimed = target_mailbox.claim(target)
                if (
                    claimed.status != "claimed"
                    or claimed.message_id != result_message_id
                    or claimed.lease_token is None
                ):
                    self._logging.warn_event(
                        "runtime_child.result_retry",
                        "retry",
                        trace_id=log_trace_id,
                        message_id=result_message_id,
                        project_id=target.project_id,
                        agent_id=source.agent_id,
                        generation=source.generation,
                        error_code=f"mail_{claimed.status}",
                        detail={**detail, "phase": "mail_claim"},
                    )
                    return False
                phase = "mail_ack"
                acknowledged = target_mailbox.ack(
                    result_message_id,
                    claimed.lease_token,
                    target=target,
                )
                if acknowledged.status != "acked":
                    self._logging.warn_event(
                        "runtime_child.result_retry",
                        "retry",
                        trace_id=log_trace_id,
                        message_id=result_message_id,
                        project_id=target.project_id,
                        agent_id=source.agent_id,
                        generation=source.generation,
                        error_code=f"mail_{acknowledged.status}",
                        detail={**detail, "phase": phase},
                    )
                    return False
                mail_acked_now = True
                self._logging.info_event(
                    "runtime_child.result_acked",
                    "completed",
                    trace_id=log_trace_id,
                    message_id=result_message_id,
                    project_id=target.project_id,
                    agent_id=source.agent_id,
                    generation=source.generation,
                    detail=detail,
                )
            else:
                self._logging.info_event(
                    "runtime_child.result_acked",
                    "existing",
                    trace_id=log_trace_id,
                    message_id=result_message_id,
                    project_id=target.project_id,
                    agent_id=source.agent_id,
                    generation=source.generation,
                    detail=detail,
                )

            if (
                apply_result is not None
                and attempt_id not in self._applied_child_attempts
            ):
                should_apply = mail_acked_now
                if not should_apply and result_is_resolved is not None:
                    phase = "result_resolution_probe"
                    should_apply = not result_is_resolved(attempt_id)
                if should_apply:
                    phase = "result_apply"
                    apply_result(attempt_id, payload)
                    self._logging.info_event(
                        "runtime_child.result_applied",
                        "completed",
                        trace_id=log_trace_id,
                        message_id=result_message_id,
                        project_id=target.project_id,
                        agent_id=source.agent_id,
                        generation=source.generation,
                        detail=detail,
                    )
                self._applied_child_attempts.add(attempt_id)

            phase = "destroy"
            if attempt_id not in self._destroyed_child_attempts:
                await destroy()
                self._destroyed_child_attempts.add(attempt_id)
                self._logging.info_event(
                    "runtime_child.destroyed",
                    "completed" if destroy_required else "not_required",
                    trace_id=log_trace_id,
                    message_id=result_message_id,
                    project_id=target.project_id,
                    agent_id=source.agent_id,
                    generation=source.generation,
                    detail={**detail, "destroy_required": destroy_required},
                )
            else:
                self._logging.info_event(
                    "runtime_child.destroyed",
                    "existing" if destroy_required else "not_required",
                    trace_id=log_trace_id,
                    message_id=result_message_id,
                    project_id=target.project_id,
                    agent_id=source.agent_id,
                    generation=source.generation,
                    detail={**detail, "destroy_required": destroy_required},
                )

            phase = "receipt"
            await self._record_child_result(
                attempt_id,
                result_message_id,
                source,
            )
            self._logging.info_event(
                "runtime_child.result_delivered",
                "completed",
                trace_id=log_trace_id,
                message_id=result_message_id,
                project_id=target.project_id,
                agent_id=source.agent_id,
                generation=source.generation,
                detail={
                    **detail,
                    "mail_attempt": max(1, result.attempt),
                },
            )
            return True
        except BaseException as exc:
            self._logging.error_event(
                "runtime_child.result_delivery",
                "failed",
                trace_id=log_trace_id,
                message_id=result_message_id,
                project_id=target.project_id,
                agent_id=source.agent_id,
                generation=source.generation,
                error_code=type(exc).__name__,
                detail={**detail, "phase": phase},
            )
            raise

    @staticmethod
    def _mail_result_is_delivered(
        mailbox: PersistentMailbox,
        result_message_id: str,
    ) -> bool:
        try:
            with closing(sqlite3.connect(mailbox.database_path)) as connection:
                row = connection.execute(
                    "SELECT status FROM mail_messages WHERE message_id=?",
                    (result_message_id,),
                ).fetchone()
        except sqlite3.Error as exc:
            raise RuntimeError("runtime_child_mail_status_failed") from exc
        return row is not None and str(row[0]) == "delivered"

    async def _child_result_receipt(
        self,
        attempt_id: str,
    ) -> RuntimeChildAttemptReceiptRecord | None:
        if self._sessions is None:
            return None
        async with self._sessions() as session:
            from sqlalchemy import select

            return (
                await session.execute(
                    select(RuntimeChildAttemptReceiptRecord).where(
                        RuntimeChildAttemptReceiptRecord.attempt_id == attempt_id
                    )
                )
            ).scalar_one_or_none()

    @staticmethod
    def _validate_child_result_receipt(
        receipt: RuntimeChildAttemptReceiptRecord,
        *,
        attempt_id: str,
        result_message_id: str,
        source: AgentAddress,
    ) -> None:
        canonical = {
            "result_message_id": receipt.result_message_id,
            "project_id": receipt.project_id,
            "agent_id": receipt.agent_id,
            "generation": receipt.generation,
        }
        supplied = {
            "result_message_id": result_message_id,
            "project_id": source.project_id,
            "agent_id": source.agent_id,
            "generation": source.generation,
        }
        mismatched_fields = [
            field for field, value in canonical.items() if supplied[field] != value
        ]
        if mismatched_fields:
            raise ConflictError(
                resource="runtime_child_attempt_receipt",
                message="Child attempt receipt identity conflicts with the canonical receipt",
                error_code="runtime_child_attempt_receipt_conflict",
                details={
                    "attempt_id": attempt_id,
                    "mismatched_fields": mismatched_fields,
                },
            )

    async def _record_child_result(
        self,
        attempt_id: str,
        result_message_id: str,
        source: AgentAddress,
    ) -> None:
        if self._sessions is None:
            return
        async with self._sessions() as session:
            session.add(
                RuntimeChildAttemptReceiptRecord(
                    attempt_id=attempt_id,
                    result_message_id=result_message_id,
                    project_id=source.project_id,
                    agent_id=source.agent_id,
                    generation=source.generation,
                    finalized_at=datetime.now(UTC).replace(tzinfo=None),
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                receipt = await self._child_result_receipt(attempt_id)
                if receipt is None:
                    raise
                self._validate_child_result_receipt(
                    receipt,
                    attempt_id=attempt_id,
                    result_message_id=result_message_id,
                    source=source,
                )

    @staticmethod
    async def _delivery(
        session: AsyncSession,
        message_id: str,
    ) -> RuntimeInputDeliveryRecord:
        from sqlalchemy import select

        delivery = (
            await session.execute(
                select(RuntimeInputDeliveryRecord).where(
                    RuntimeInputDeliveryRecord.message_id == message_id
                )
            )
        ).scalar_one_or_none()
        if delivery is None:
            raise RuntimeError("runtime_input_delivery_missing")
        return delivery

    @staticmethod
    async def _result(
        session: AsyncSession,
        message_id: str,
    ) -> RuntimeInputResultRecord | None:
        from sqlalchemy import select

        return (
            await session.execute(
                select(RuntimeInputResultRecord).where(
                    RuntimeInputResultRecord.message_id == message_id
                )
            )
        ).scalar_one_or_none()
