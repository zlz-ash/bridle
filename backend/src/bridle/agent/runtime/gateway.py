"""Unified project-session Agent Gateway."""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bridle.agent.container.candidate_contract import FrozenTestContract
from bridle.agent.container.candidate_service import CandidateExecutionService, CandidateSetup
from bridle.agent.container.container_service import ContainerBackendRegistry
from bridle.agent.container.test_backend import ContainerProjectTestBackend
from bridle.agent.container.test_command_compiler import TestCommandCompiler
from bridle.agent.memory.deepseek_tokenizer import DeepSeekRequestTokenizer
from bridle.agent.memory.short_term_memory import ShortTermMemory
from bridle.agent.providers.agent_provider import AgentProviderBuilder
from bridle.agent.runtime.agent_runtime import RuntimeHandle, RuntimeRole, RuntimeState
from bridle.agent.runtime.authorization import (
    AgentAuthorizationService,
    AgentIdentity,
    AgentRole,
    BudgetGrant,
    ResourceScope,
    RuntimeAuthorizationContext,
    ToolGrant,
)
from bridle.agent.runtime.change_outbox import ChangeOutbox, ChangeOutboxForwarder
from bridle.agent.runtime.host import AgentRuntimeHost
from bridle.agent.runtime.mailbox import AgentAddress, MailEnvelope
from bridle.agent.runtime.modification_workflow import (
    ModificationEvent,
    ModificationState,
    ModificationWorkflow,
)
from bridle.agent.runtime.parent_child_runtime import (
    ParentChildRuntimeCoordinator,
    PreparedInputResult,
)
from bridle.agent.runtime.persistent_mailbox import PersistentMailbox
from bridle.agent.runtime.project_registry import (
    ProjectRuntimeRegistry,
    ProjectRuntimeStopAllResult,
    ProjectRuntimeStopFailure,
)
from bridle.agent.runtime.role_policy import RuntimeRolePolicy
from bridle.agent.runtime.schemas import AgentContext
from bridle.agent.runtime.session_runtime_lifecycle import RuntimeSessionLifecycle
from bridle.agent.runtime.verification_orchestrator import (
    CandidateVerificationExecutor,
    VerificationExecutor,
    VerificationOrchestrator,
)
from bridle.agent.skills.registry import SkillRegistry
from bridle.agent.tools.registry import AgentToolRegistry
from bridle.api.errors import ConflictError
from bridle.events.bus import EventBus
from bridle.features.project_map.patch_schemas import PlanPatchSchema
from bridle.features.project_map.plan_service import PlanService
from bridle.features.project_map.service import ProjectMapService
from bridle.features.project_map.store import ProjectPlanStore
from bridle.features.sessions.schemas import (
    ProjectMessageReadSchema,
    ProjectTurnReadSchema,
)
from bridle.features.sessions.service import ProjectSessionService
from bridle.features.sessions.turn_service import (
    TERMINAL_TURN_STATUSES,
    ProjectTurnService,
)
from bridle.logging.facade import get_logging_facade
from bridle.models.agent_runtime import (
    AgentRuntimeRecord,
    RuntimeChildAttemptReceiptRecord,
    RuntimeInputDeliveryRecord,
)
from bridle.models.project_message import ProjectMessageRecord
from bridle.observability.context import current_log_context, log_context_scope
from bridle.observability.facade import ObservabilityFacade, get_observability
from bridle.observability.schema import ObservabilityContext

Provider = Callable[[str], Awaitable[str]]
logger = logging.getLogger("bridle.agent.runtime.gateway")


def _execution_spec_error_code(exc: Exception) -> str:
    candidate = str(getattr(exc, "error_code", "") or str(exc))
    if candidate.startswith(("candidate_", "module_", "execution_spec_")):
        return candidate
    return "execution_spec_invalid"


def _authorization_attributes(**values: object) -> tuple[tuple[str, str], ...]:
    return tuple(
        (name, str(value))
        for name, value in values.items()
        if value is not None and str(value) != ""
    )


def _session_resource_scopes(
    *,
    project_id: str,
    session_id: str,
) -> tuple[ResourceScope, ...]:
    project_attributes = _authorization_attributes(project_id=project_id)
    return (
        ResourceScope(
            "agent_run",
            frozenset({"execute_command", "report", "dispatch", "await"}),
            project_attributes,
        ),
        ResourceScope(
            "map_revision",
            frozenset({"read", "propose"}),
            project_attributes,
        ),
        ResourceScope(
            "plan_operation",
            frozenset({"write", "execute"}),
            project_attributes,
        ),
        ResourceScope("candidate", frozenset({"execute"})),
        ResourceScope("workspace_path", frozenset({"read", "write"})),
    )


def _role_resource_scopes(
    role: str,
    *,
    project_id: str,
    session_id: str,
    allowed_files: list[str],
    readonly_files: list[str],
    candidate_id: str | None,
) -> tuple[ResourceScope, ...]:
    project_attributes = _authorization_attributes(project_id=project_id)
    scopes: list[ResourceScope] = [
        ResourceScope(
            "map_revision",
            frozenset({"read"}),
            project_attributes,
        )
    ]
    if role == "planning":
        scopes.extend(
            (
                ResourceScope(
                    "agent_run",
                    frozenset({"report", "await"}),
                    project_attributes,
                ),
                ResourceScope(
                    "agent_run",
                    frozenset({"dispatch"}),
                    _authorization_attributes(
                        project_id=project_id,
                        target_role="mapping",
                    ),
                ),
                ResourceScope(
                    "agent_run",
                    frozenset({"dispatch"}),
                    _authorization_attributes(
                        project_id=project_id,
                        target_role="executing",
                    ),
                ),
                ResourceScope(
                    "agent_run",
                    frozenset({"dispatch"}),
                    _authorization_attributes(
                        project_id=project_id,
                        target_role="sidecar",
                    ),
                ),
                ResourceScope(
                    "plan_operation",
                    frozenset({"write"}),
                    project_attributes,
                ),
            )
        )
    elif role == "mapping":
        scopes.extend(
            (
                ResourceScope(
                    "agent_run",
                    frozenset({"report"}),
                    project_attributes,
                ),
                ResourceScope(
                    "map_revision",
                    frozenset({"propose"}),
                    project_attributes,
                ),
            )
        )
    elif role == "sidecar":
        scopes.append(
            ResourceScope(
                "agent_run",
                frozenset({"report"}),
                project_attributes,
            )
        )
    elif role == "executing":
        scopes.extend(
            (
                ResourceScope(
                    "agent_run",
                    frozenset({"execute_command", "report"}),
                    project_attributes,
                ),
                ResourceScope(
                    "plan_operation",
                    frozenset({"execute"}),
                    project_attributes,
                ),
            )
        )
        if candidate_id:
            scopes.append(
                ResourceScope(
                    "candidate",
                    frozenset({"execute"}),
                    _authorization_attributes(candidate_id=candidate_id),
                )
            )
        readonly = set(readonly_files)
        for path in sorted(set(allowed_files)):
            scopes.append(
                ResourceScope(
                    "workspace_path",
                    (
                        frozenset({"read"})
                        if path in readonly
                        else frozenset({"read", "write"})
                    ),
                    _authorization_attributes(path=path),
                )
            )
    return tuple(scopes)


def _agent_role_for_session(role: str) -> AgentRole:
    return {
        "planning": AgentRole.COORDINATOR,
        "executing": AgentRole.IMPLEMENTER,
        "mapping": AgentRole.PROJECT_MAPPER,
        "sidecar": AgentRole.REVIEWER,
    }[role]


def _log_authorization_decision(payload: Mapping[str, object]) -> None:
    detail = dict(payload)
    action = str(detail.pop("event", "runtime.authorization_decision"))
    trace_id = detail.pop("trace_id", None)
    session_id = detail.get("session_id")
    allowed = bool(detail.get("allowed"))
    get_logging_facade().info_event(
        action,
        "completed" if allowed else "failed",
        trace_id=str(trace_id) if trace_id else None,
        session_id=str(session_id) if session_id else None,
        error_code=None if allowed else str(detail.get("reason", "denied")),
        detail=detail,
    )


@dataclass
class _SessionMemoryState:
    memory: ShortTermMemory
    lock: asyncio.Lock
    needs_recovery: bool = True


class SessionMemoryWindowManager:
    """Keep one incremental memory window per active project session."""

    def __init__(
        self,
        *,
        budget: int = 4000,
        recent_window: int = 4,
        optimizer: Callable[[str, list[dict]], Awaitable[str]] | None = None,
        token_counter: Callable[[list[dict]], int] | None = None,
    ) -> None:
        self._budget = budget
        self._recent_window = recent_window
        self._optimizer = optimizer
        self._token_counter = token_counter
        self._states: dict[str, _SessionMemoryState] = {}
        self._turn_locks: dict[str, asyncio.Lock] = {}

    def turn_lock(self, session_id: str) -> asyncio.Lock:
        """Return the single admission boundary for one session's complete turn."""
        return self._turn_locks.setdefault(session_id, asyncio.Lock())

    async def context_for_turn(
        self,
        db: AsyncSession,
        session_id: str,
        *,
        current_message: ProjectMessageReadSchema,
        bounded_messages: list[ProjectMessageReadSchema],
    ) -> list[dict]:
        state = self._states.get(session_id)
        if state is None:
            state = _SessionMemoryState(
                memory=ShortTermMemory(
                    budget=self._budget,
                    recent_window=self._recent_window,
                    optimizer=self._optimizer,
                    token_counter=self._token_counter,
                    run_id=session_id,
                ),
                lock=asyncio.Lock(),
            )
            self._states[session_id] = state

        async with state.lock:
            cold_start = state.needs_recovery
            previous_summary = state.memory.summary
            previous_messages = [dict(message) for message in state.memory._messages]
            previous_anchor = state.memory.anchor_message_id
            try:
                checkpoint = await ProjectSessionService.get_memory_checkpoint(
                    db,
                    session_id,
                )
                bounded_ids = [message.id for message in bounded_messages]
                checkpoint_in_boundary = (
                    checkpoint is not None
                    and checkpoint.anchor_message_id in bounded_ids
                )
                anchor = (
                    checkpoint.anchor_message_id
                    if checkpoint_in_boundary and checkpoint is not None
                    else None
                )
                start = bounded_ids.index(anchor) + 1 if anchor is not None else 0
                messages = [
                    message.model_dump(mode="json")
                    for message in bounded_messages[start:]
                ]
                current_payload = next(
                    (
                        message
                        for message in messages
                        if message.get("id") == current_message.id
                    ),
                    current_message.model_dump(mode="json"),
                )
                historical_messages = [
                    message
                    for message in messages
                    if message.get("id") != current_message.id
                ]
                state.memory.restore(
                    summary=(
                        checkpoint.summary
                        if checkpoint_in_boundary and checkpoint is not None
                        else ""
                    ),
                    messages=historical_messages,
                    anchor_message_id=anchor,
                )

                previous_anchor = state.memory.anchor_message_id
                window = await state.memory.append([current_payload])
                new_anchor = state.memory.anchor_message_id
                if new_anchor is not None and new_anchor != previous_anchor:
                    await ProjectSessionService.update_memory_checkpoint(
                        db,
                        session_id,
                        summary=state.memory.summary,
                        anchor_message_id=new_anchor,
                    )
                state.needs_recovery = False
                get_logging_facade().info_event(
                    "session_memory_window.update",
                    "completed",
                    session_id=session_id,
                    detail={
                        "cold_start": cold_start,
                        "bounded": True,
                        "appended_count": 1,
                        "window_count": len(window),
                        "checkpoint_advanced": new_anchor != previous_anchor,
                    },
                )
                return [
                    message
                    for message in window
                    if message.get("id") != current_message.id
                ]
            except asyncio.CancelledError:
                state.memory.restore(
                    summary=previous_summary,
                    messages=previous_messages,
                    anchor_message_id=previous_anchor,
                )
                state.needs_recovery = True
                get_logging_facade().info_event(
                    "session_memory_window.update",
                    "cancelled",
                    session_id=session_id,
                    detail={
                        "cold_start": cold_start,
                        "current_message_id": current_message.id,
                    },
                )
                raise

    async def record_persisted_message(
        self,
        db: AsyncSession,
        session_id: str,
        *,
        message: ProjectMessageReadSchema,
    ) -> None:
        """Advance the hot window after an assistant message is durably persisted."""
        state = self._states.get(session_id)
        if state is None:
            get_logging_facade().info_event(
                "session_memory_window.persisted_message",
                "skipped",
                session_id=session_id,
                detail={"message_id": message.id, "role": message.role},
            )
            return

        async with state.lock:
            try:
                previous_anchor = state.memory.anchor_message_id
                window = await state.memory.append([message.model_dump(mode="json")])
                new_anchor = state.memory.anchor_message_id
                if new_anchor is not None and new_anchor != previous_anchor:
                    await ProjectSessionService.update_memory_checkpoint(
                        db,
                        session_id,
                        summary=state.memory.summary,
                        anchor_message_id=new_anchor,
                    )
                get_logging_facade().info_event(
                    "session_memory_window.persisted_message",
                    "completed",
                    session_id=session_id,
                    detail={
                        "message_id": message.id,
                        "role": message.role,
                        "window_count": len(window),
                        "checkpoint_advanced": new_anchor != previous_anchor,
                    },
                )
            except asyncio.CancelledError:
                state.needs_recovery = True
                get_logging_facade().info_event(
                    "session_memory_window.persisted_message",
                    "cancelled",
                    session_id=session_id,
                    detail={"message_id": message.id, "role": message.role},
                )
                raise

    def drop(self, session_id: str) -> None:
        self._states.pop(session_id, None)
        turn_lock = self._turn_locks.get(session_id)
        if turn_lock is None or not turn_lock.locked():
            self._turn_locks.pop(session_id, None)


@dataclass
class _ParentJob:
    sequence_no: int
    message_id: str
    provider: Provider
    defer_result: bool
    trace_id: str
    future: asyncio.Future[ProjectMessageReadSchema | PreparedInputResult]
    cancel_requested: asyncio.Event
    prepared_result: ProjectMessageReadSchema | PreparedInputResult | None = None


class _ParentJobCancelled(Exception):
    """Signal one cancelled parent job without stopping the parent runtime."""


@dataclass
class _ChildAttemptRun:
    """Own one in-process handle while plan.db remains the attempt fact source."""

    attempt_id: str
    node_id: str
    target_role: str
    generation: int
    result_message_id: str
    handle: RuntimeHandle | None = None
    finalized: bool = False
    awaited: bool = False
    finalization_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(frozen=True)
class _ChildExecutionBoundary:
    setup: CandidateSetup
    test_backend: ContainerProjectTestBackend
    allowed_files: tuple[str, ...]
    readonly_files: tuple[str, ...]
    tests: tuple[str, ...]
    base_map_seq: int


def _prepare_child_execution_boundary(
    *,
    store: ProjectPlanStore,
    project_path: str,
    run_id: str,
    node: dict,
    candidate_id: str,
    container_backends: ContainerBackendRegistry,
) -> _ChildExecutionBoundary:
    """Load one node-owned candidate and bind it to the current test contract."""
    node_id = str(node["id"])
    readonly_files = store.contract_readonly_paths_for_node(node_id)
    allowed_files = sorted(
        set(node.get("files") or []) | set(readonly_files)
    )
    active_contract_row = store.get_active_test_contract(node_id)
    test_contract = (
        None
        if active_contract_row is None
        else FrozenTestContract.from_dict(active_contract_row["snapshot"])
    )
    modification = store.get_modification_workflow(node_id)
    formal_contract_active = bool(
        test_contract is not None
        and modification is not None
        and modification["state"]
        in {
            ModificationState.RED_VERIFYING.value,
            ModificationState.IMPLEMENTING.value,
        }
    )
    persisted_execution_spec = node.get("execution_spec")
    base_map_seq = int(
        (
            persisted_execution_spec
            if isinstance(persisted_execution_spec, dict)
            else {}
        ).get("base_map_seq", -1)
    )
    if (
        formal_contract_active
        and test_contract is not None
        and test_contract.map_seq != base_map_seq
    ):
        raise ConflictError(
            resource="child_attempt",
            message="Execution contract changed after candidate materialization",
            error_code="child_candidate_identity_mismatch",
            details={"node_id": node_id, "candidate_id": candidate_id},
        )
    setup = CandidateExecutionService(project_path).load_execution_spec(
        persisted_execution_spec,
        expected_node_id=node_id,
        run_id=run_id,
    )
    if (
        setup.candidate_id != candidate_id
        or setup.request.candidate_id != candidate_id
        or Path(setup.workspace.candidate_rel).name != candidate_id
        or setup.boundary_fingerprint != setup.request.boundary_fingerprint
        or tuple(setup.request.readonly_files) != tuple(readonly_files)
    ):
        raise ConflictError(
            resource="child_attempt",
            message="Child candidate identity changed during dispatch",
            error_code="child_candidate_identity_mismatch",
            details={"node_id": node_id, "candidate_id": candidate_id},
    )
    allowed_files = sorted(set(allowed_files) | set(setup.workspace.write_set))
    node_tests = list(setup.request.tests or node.get("tests") or [])
    red_verification = bool(
        test_contract is not None
        and modification is not None
        and modification["state"] == ModificationState.RED_VERIFYING.value
    )
    if red_verification and test_contract is not None:
        node_tests = [command.raw_command for command in test_contract.commands]
        required_command_ids = [
            command.command_id for command in test_contract.commands
        ]
        test_map_seq = test_contract.map_seq
    else:
        approved_commands = TestCommandCompiler.compile_commands(
            test_commands=node_tests,
            test_entity_id=node_id,
            map_seq=base_map_seq,
        )
        required_command_ids = [
            command.command_id for command in approved_commands
        ]
        test_map_seq = base_map_seq
    container_backend = container_backends.for_project(project_path)
    test_backend = ContainerProjectTestBackend(
        container_backend,
        candidate_request=setup.request,
        candidate_root=str(setup.workspace.root),
        module_root=str(setup.workspace.module_root),
        candidate_rel=setup.workspace.candidate_rel,
        test_entity_id=node_id,
        required_commands=node_tests,
        required_command_ids=required_command_ids,
        map_seq=test_map_seq,
        test_contract=test_contract,
        red_verification=red_verification,
    )
    return _ChildExecutionBoundary(
        setup=setup,
        test_backend=test_backend,
        allowed_files=tuple(allowed_files),
        readonly_files=tuple(readonly_files),
        tests=tuple(node_tests),
        base_map_seq=base_map_seq,
    )


class _ParentRuntimeWorker:
    """Let the Host-owned parent task claim Mail in durable sequence order."""

    def __init__(
        self,
        coordinator: ParentChildRuntimeCoordinator,
        mailbox: PersistentMailbox,
        address: AgentAddress,
        session_id: str,
        store,
    ) -> None:
        self.coordinator = coordinator
        self.mailbox = mailbox
        self.address = address
        self.session_id = session_id
        self.store = store
        self._jobs: dict[str, _ParentJob] = {}
        self._jobs_changed = asyncio.Condition()
        self._settled_message_ids: set[str] = set()
        self._claim_targets = tuple(
            AgentAddress(address.project_id, address.agent_id, generation)
            for generation in range(1, address.generation + 1)
        )

    async def submit(
        self,
        *,
        sequence_no: int,
        message_id: str,
        provider: Provider,
        defer_result: bool = False,
        trace_id: str,
    ) -> ProjectMessageReadSchema | PreparedInputResult:
        future = asyncio.get_running_loop().create_future()
        job = _ParentJob(
            sequence_no,
            message_id,
            provider,
            defer_result,
            trace_id,
            future,
            asyncio.Event(),
        )
        async with self._jobs_changed:
            self._jobs[message_id] = job
            self._jobs_changed.notify_all()
        try:
            return await future
        except asyncio.CancelledError:
            job.cancel_requested.set()
            raise

    async def _wait_for_any_job(self) -> None:
        async with self._jobs_changed:
            await self._jobs_changed.wait_for(lambda: bool(self._jobs))

    async def _job_for(self, message_id: str) -> _ParentJob | None:
        async with self._jobs_changed:
            try:
                await asyncio.wait_for(
                    self._jobs_changed.wait_for(lambda: message_id in self._jobs),
                    timeout=0.1,
                )
            except TimeoutError:
                return None
            return self._jobs.pop(message_id)

    async def _cancel_pending_jobs(self) -> None:
        async with self._jobs_changed:
            jobs = tuple(self._jobs.values())
            self._jobs.clear()
        for job in jobs:
            job.cancel_requested.set()
            if not job.future.done():
                job.future.cancel()

    async def _restore_job(self, job: _ParentJob) -> None:
        async with self._jobs_changed:
            self._jobs.setdefault(job.message_id, job)
            self._jobs_changed.notify_all()

    async def _execute_job(
        self,
        job: _ParentJob,
    ) -> ProjectMessageReadSchema | PreparedInputResult:
        if job.cancel_requested.is_set():
            raise _ParentJobCancelled
        if job.prepared_result is not None:
            return job.prepared_result

        async def guarded_provider(content: str) -> str:
            reply = await job.provider(content)
            if job.cancel_requested.is_set():
                raise _ParentJobCancelled
            return reply

        provider_task = asyncio.create_task(
            self.coordinator.handle_input(
                job.message_id,
                guarded_provider,
                trace_id=job.trace_id,
                defer_result=job.defer_result,
            ),
            name=f"runtime-parent-provider:{job.message_id}",
        )
        cancel_task = asyncio.create_task(job.cancel_requested.wait())
        try:
            done, _pending = await asyncio.wait(
                (provider_task, cancel_task),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_task in done:
                provider_task.cancel()
                await asyncio.gather(provider_task, return_exceptions=True)
                raise _ParentJobCancelled
            job.prepared_result = await provider_task
            return job.prepared_result
        except asyncio.CancelledError:
            provider_task.cancel()
            await asyncio.gather(provider_task, return_exceptions=True)
            raise
        finally:
            cancel_task.cancel()
            await asyncio.gather(cancel_task, return_exceptions=True)

    async def _ack_with_retry(
        self,
        *,
        message_id: str,
        lease_token: str,
        target: AgentAddress,
        trace_id: str,
    ) -> str:
        started = time.perf_counter()
        for attempt in range(1, 4):
            acknowledged = self.mailbox.ack(
                message_id,
                lease_token,
                target=target,
            )
            if acknowledged.status == "acked":
                return "acked"
            if acknowledged.status == "lost_lease":
                get_logging_facade().warn_event(
                    "runtime_mail.lease_lost",
                    "deferred",
                    trace_id=trace_id,
                    message_id=message_id,
                    project_id=self.address.project_id,
                    agent_id=self.address.agent_id,
                    generation=self.address.generation,
                    session_id=self.session_id,
                    duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
                    error_code="mail_lost_lease",
                    detail={"attempt": attempt},
                )
                return "lost_lease"
            get_logging_facade().warn_event(
                "runtime_mail.ack_retry",
                "retry",
                trace_id=trace_id,
                message_id=message_id,
                project_id=self.address.project_id,
                agent_id=self.address.agent_id,
                generation=self.address.generation,
                session_id=self.session_id,
                error_code=f"mail_{acknowledged.status}",
                detail={"attempt": attempt},
            )
            if attempt < 3:
                await asyncio.sleep(0.01)
        return "deferred"

    async def run(self, _handle: RuntimeHandle) -> None:
        claimed = None
        claim_target = self.address
        active_job: _ParentJob | None = None
        try:
            while True:
                claimed = None
                await self._wait_for_any_job()
                for recovery_target in self._claim_targets:
                    candidate = self.mailbox.claim(recovery_target)
                    if candidate.status == "claimed":
                        claimed = candidate
                        claim_target = recovery_target
                        break
                if claimed is None:
                    await asyncio.sleep(0.01)
                    continue
                if claimed.status != "claimed":
                    await asyncio.sleep(0.01)
                    continue
                if claimed.lease_token is None or claimed.message_id is None:
                    raise RuntimeError("runtime_mail_claim_invalid")
                if claimed.message_id in self._settled_message_ids:
                    ack_status = await self._ack_with_retry(
                        message_id=claimed.message_id,
                        lease_token=claimed.lease_token,
                        target=claim_target,
                        trace_id=f"runtime-settled-{claimed.message_id}",
                    )
                    if ack_status == "acked":
                        self._settled_message_ids.discard(claimed.message_id)
                        get_logging_facade().info_event(
                            "runtime_mail.settled",
                            "completed",
                            message_id=claimed.message_id,
                            project_id=self.address.project_id,
                            agent_id=self.address.agent_id,
                            generation=self.address.generation,
                            session_id=self.session_id,
                            detail={"attempt": claimed.attempt},
                        )
                    elif ack_status == "deferred":
                        self.mailbox.nack(
                            claimed.message_id,
                            claimed.lease_token,
                            target=claim_target,
                        )
                    claimed = None
                    continue
                envelope = claimed.envelope
                if envelope is not None and envelope.message_type == "child-result":
                    payload = envelope.payload
                    try:
                        attempt_id = str(payload["attempt_id"])
                        self.store.resolve_child_result(
                            attempt_id,
                            owner_parent_status=str(
                                payload["owner_parent_status"]
                            ),
                        )
                    except Exception as exc:
                        self.mailbox.nack(
                            claimed.message_id,
                            claimed.lease_token,
                            target=claim_target,
                        )
                        get_logging_facade().warn_event(
                            "runtime_child.result_recovery_retry",
                            "retry",
                            message_id=claimed.message_id,
                            project_id=self.address.project_id,
                            agent_id=self.address.agent_id,
                            generation=self.address.generation,
                            session_id=self.session_id,
                            error_code=type(exc).__name__,
                            detail={
                                "attempt": claimed.attempt,
                                "attempt_id": payload.get("attempt_id"),
                            },
                        )
                        claimed = None
                        continue
                    ack_status = await self._ack_with_retry(
                        message_id=claimed.message_id,
                        lease_token=claimed.lease_token,
                        target=claim_target,
                        trace_id=f"runtime-recovery-{claimed.message_id}",
                    )
                    if ack_status == "deferred":
                        self.mailbox.nack(
                            claimed.message_id,
                            claimed.lease_token,
                            target=claim_target,
                        )
                        claimed = None
                        continue
                    if ack_status == "lost_lease":
                        self._settled_message_ids.add(claimed.message_id)
                    get_logging_facade().info_event(
                        "runtime_child.result_recovered",
                        "completed",
                        message_id=claimed.message_id,
                        project_id=self.address.project_id,
                        agent_id=self.address.agent_id,
                        generation=self.address.generation,
                        session_id=self.session_id,
                        detail={"attempt": claimed.attempt, "ack_status": ack_status},
                    )
                    claimed = None
                    continue
                active_job = await self._job_for(claimed.message_id)
                if active_job is None:
                    unbound_trace_id = f"runtime-unbound-{claimed.message_id}"
                    ack_status = await self._ack_with_retry(
                        message_id=claimed.message_id,
                        lease_token=claimed.lease_token,
                        target=claim_target,
                        trace_id=unbound_trace_id,
                    )
                    if ack_status == "deferred":
                        self.mailbox.nack(
                            claimed.message_id,
                            claimed.lease_token,
                            target=claim_target,
                        )
                    elif ack_status == "lost_lease":
                        self._settled_message_ids.add(claimed.message_id)
                    get_logging_facade().info_event(
                        "runtime_input.unbound_settled",
                        "completed",
                        trace_id=unbound_trace_id,
                        message_id=claimed.message_id,
                        project_id=self.address.project_id,
                        agent_id=self.address.agent_id,
                        generation=self.address.generation,
                        session_id=self.session_id,
                        detail={
                            "attempt": claimed.attempt,
                            "source_generation": claim_target.generation,
                            "ack_status": ack_status,
                        },
                    )
                    claimed = None
                    continue
                if active_job.sequence_no != claimed.sequence_no:
                    raise RuntimeError("runtime_mail_sequence_mismatch")
                job_started = time.perf_counter()
                try:
                    reply = await self._execute_job(active_job)
                except _ParentJobCancelled:
                    ack_status = await self._ack_with_retry(
                        message_id=active_job.message_id,
                        lease_token=claimed.lease_token,
                        target=claim_target,
                        trace_id=active_job.trace_id,
                    )
                    if ack_status == "deferred":
                        self.mailbox.nack(
                            active_job.message_id,
                            claimed.lease_token,
                            target=claim_target,
                        )
                        self._settled_message_ids.add(active_job.message_id)
                    elif ack_status == "lost_lease":
                        self._settled_message_ids.add(active_job.message_id)
                    get_logging_facade().info_event(
                        "runtime_input.cancelled",
                        "cancelled",
                        trace_id=active_job.trace_id,
                        message_id=active_job.message_id,
                        project_id=self.address.project_id,
                        agent_id=self.address.agent_id,
                        generation=self.address.generation,
                        session_id=self.session_id,
                        detail={
                            "attempt": claimed.attempt,
                            "ack_status": ack_status,
                        },
                    )
                except Exception as exc:
                    retry_result = self.mailbox.nack(
                        active_job.message_id,
                        claimed.lease_token,
                        target=claim_target,
                    )
                    if retry_result.status != "lost_lease":
                        await self._restore_job(active_job)
                    else:
                        self._settled_message_ids.add(active_job.message_id)
                    get_logging_facade().warn_event(
                        "runtime_input.provider_failed",
                        "retry" if retry_result.status != "lost_lease" else "deferred",
                        trace_id=active_job.trace_id,
                        message_id=active_job.message_id,
                        project_id=self.address.project_id,
                        agent_id=self.address.agent_id,
                        generation=self.address.generation,
                        session_id=self.session_id,
                        duration_ms=max(
                            0,
                            int((time.perf_counter() - job_started) * 1000),
                        ),
                        error_code=type(exc).__name__,
                        detail={
                            "attempt": claimed.attempt,
                            "mail_status": retry_result.status,
                        },
                    )
                    if not active_job.future.done():
                        active_job.future.set_exception(exc)
                else:
                    ack_status = await self._ack_with_retry(
                        message_id=active_job.message_id,
                        lease_token=claimed.lease_token,
                        target=claim_target,
                        trace_id=active_job.trace_id,
                    )
                    if ack_status == "deferred":
                        self.mailbox.nack(
                            active_job.message_id,
                            claimed.lease_token,
                            target=claim_target,
                        )
                        await self._restore_job(active_job)
                    else:
                        if ack_status == "lost_lease":
                            self._settled_message_ids.add(active_job.message_id)
                    if ack_status != "deferred" and not active_job.future.done():
                        if (
                            ack_status == "acked"
                            and bool(getattr(reply, "_runtime_result_reused", False))
                        ):
                            get_logging_facade().info_event(
                                "runtime_input.ack_reconciled",
                                "completed",
                                trace_id=active_job.trace_id,
                                message_id=active_job.message_id,
                                project_id=self.address.project_id,
                                agent_id=self.address.agent_id,
                                generation=self.address.generation,
                                session_id=self.session_id,
                                duration_ms=max(
                                    0,
                                    int((time.perf_counter() - job_started) * 1000),
                                ),
                                detail={"attempt": claimed.attempt},
                            )
                        get_logging_facade().info_event(
                            "runtime_input.delivered",
                            "completed",
                            trace_id=active_job.trace_id,
                            message_id=active_job.message_id,
                            project_id=self.address.project_id,
                            agent_id=self.address.agent_id,
                            generation=self.address.generation,
                            session_id=self.session_id,
                            duration_ms=max(
                                0,
                                int((time.perf_counter() - job_started) * 1000),
                            ),
                            detail={"attempt": claimed.attempt, "ack_status": ack_status},
                        )
                        active_job.future.set_result(reply)
                active_job = None
                claimed = None
        except asyncio.CancelledError:
            if (
                claimed is not None
                and claimed.message_id is not None
                and claimed.lease_token is not None
            ):
                self.mailbox.nack(
                    claimed.message_id,
                    claimed.lease_token,
                    target=claim_target,
                )
            if active_job is not None and not active_job.future.done():
                active_job.future.cancel()
            await self._cancel_pending_jobs()
            raise

@dataclass
class _OutboxForwarderHandle:
    stop: asyncio.Event
    task: asyncio.Task[None]
    mailbox: PersistentMailbox


@dataclass
class _VerificationLoopHandle:
    stop: asyncio.Event
    wake: asyncio.Event
    task: asyncio.Task[None]


async def _ensure_verification_loop_for_gateway(
    gateway: AgentGateway,
    *,
    store: ProjectPlanStore,
    project_id: str,
) -> _VerificationLoopHandle:
    key = (str(store.project_root), project_id)
    async with gateway._verification_loop_lock:
        current = gateway._verification_loops.get(key)
        if current is not None and not current.task.done():
            return current
        stop = asyncio.Event()
        wake = asyncio.Event()
        orchestrator = VerificationOrchestrator(
            store,
            gateway._verification_executor_factory(store),
        )

        async def run() -> None:
            while not stop.is_set():
                try:
                    await orchestrator.recover()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    get_logging_facade().error_event(
                        "verification_loop_failed",
                        "retry",
                        project_id=project_id,
                        error_code=type(exc).__name__,
                        detail={"reason": "verification_recovery_failed"},
                    )
                next_retry_at = orchestrator.next_retry_at()
                delay = 1.0
                if next_retry_at is not None:
                    delay = min(delay, max(0.0, next_retry_at - time.time()))
                if delay <= 0:
                    await asyncio.sleep(0)
                    continue
                stop_wait = asyncio.create_task(stop.wait())
                wake_wait = asyncio.create_task(wake.wait())
                done, pending = await asyncio.wait(
                    {stop_wait, wake_wait},
                    timeout=delay,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if wake_wait in done:
                    wake.clear()

        task = asyncio.create_task(
            run(),
            name=f"verification-loop:{project_id}",
        )
        handle = _VerificationLoopHandle(stop=stop, wake=wake, task=task)
        gateway._verification_loops[key] = handle
        return handle


async def _ensure_change_outbox_forwarder_for_gateway(
    gateway: AgentGateway,
    *,
    project_path: str,
    project_id: str,
    facade,
    trace_id: str,
) -> _OutboxForwarderHandle:
    key = (str(Path(project_path).resolve()), project_id)
    async with gateway._outbox_forwarder_lock:
        current = gateway._outbox_forwarders.get(key)
        if current is not None and not current.task.done():
            return current
        if current is not None:
            await current.mailbox.close()
        outbox = ChangeOutbox(
            project_path,
            project_id=project_id,
            facade=facade,
        )
        outbox.recover()
        mailbox = PersistentMailbox(
            Path(project_path) / ".bridle" / "mail.db",
            project_id=project_id,
            consumer_id="change-outbox-forwarder",
            facade=facade,
            trace_id=trace_id,
        )
        stop = asyncio.Event()
        async def wake_map_runtime(_intent) -> None:
            await gateway._project_runtime_registry.wake(project_id, project_path)

        forwarder = ChangeOutboxForwarder(
            outbox,
            mailbox,
            wake_callback=wake_map_runtime,
        )
        task = asyncio.create_task(
            forwarder.run(stop),
            name=f"change-outbox-forwarder:{project_id}",
        )
        handle = _OutboxForwarderHandle(stop=stop, task=task, mailbox=mailbox)
        gateway._outbox_forwarders[key] = handle
        return handle


async def _recover_project_runtime_for_gateway(
    gateway: AgentGateway,
    *,
    project_path: str,
    project_id: str,
    sessions: async_sessionmaker[AsyncSession],
    facade,
) -> None:
    """Recover one project's durable Outbox/Mail before request admission."""
    root = Path(project_path).resolve()
    if not root.is_dir():
        raise FileNotFoundError("project_path_unavailable")
    store = ProjectPlanStore(root, project_id=project_id, facade=facade)
    if store.database_path.is_file():
        store.overview()
    else:
        store.initialize(scan_if_created=False, resume_semantic=False)
    await _recover_child_attempts_for_gateway(
        gateway,
        store=store,
        project_root=root,
        project_id=project_id,
        sessions=sessions,
        facade=facade,
    )
    verification = VerificationOrchestrator(
        store,
        gateway._verification_executor_factory(store),
    )
    await verification.recover()
    await _ensure_verification_loop_for_gateway(
        gateway,
        store=store,
        project_id=project_id,
    )
    outbox = ChangeOutbox(root, project_id=project_id, facade=facade)
    outbox.recover()
    mailbox = PersistentMailbox(
        root / ".bridle" / "mail.db",
        project_id=project_id,
        consumer_id="startup-outbox-recovery",
        facade=facade,
    )
    try:
        outbox.publish_ready(mailbox)
    finally:
        await mailbox.close()
    registry = gateway._project_runtime_registry
    agent = await registry.wake_if_pending(project_id, root)
    if agent is not None and agent.task is not None:
        await agent.task
    await _ensure_change_outbox_forwarder_for_gateway(
        gateway,
        project_path=str(root),
        project_id=project_id,
        facade=facade,
        trace_id=f"recovery-{project_id}",
    )


async def _components_for_gateway(
    gateway: AgentGateway,
    db: AsyncSession | None = None,
    *,
    sessions: async_sessionmaker[AsyncSession] | None = None,
) -> tuple[AgentRuntimeHost, ParentChildRuntimeCoordinator]:
    bind = sessions.kw.get("bind") if sessions is not None else None
    if bind is None and db is not None:
        bind = db.bind
    if bind is None:
        raise RuntimeError("runtime_database_bind_required")
    key = id(bind)
    async with gateway._runtime_components_lock:
        current = gateway._runtime_components.get(key)
        if current is not None and current[0] is bind:
            if (
                sessions is not None
                and current[1].session_factory is not sessions
            ):
                raise RuntimeError("runtime_session_factory_mismatch")
            return current[1], current[2]
        if sessions is None:
            sessions = async_sessionmaker(bind, expire_on_commit=False)
        host = AgentRuntimeHost(sessions)
        coordinator = ParentChildRuntimeCoordinator(sessions)
        gateway._runtime_components[key] = (bind, host, coordinator)
        return host, coordinator


async def _parent_generation(
    db: AsyncSession,
    host: AgentRuntimeHost,
    *,
    project_id: str,
    session_id: str,
) -> int:
    for handle in host.active_handles():
        if (
            handle.spec.role is RuntimeRole.PARENT
            and handle.spec.project_id == project_id
            and handle.spec.session_id == session_id
            and handle.state is not RuntimeState.DESTROYED
        ):
            return handle.spec.generation
    latest = await db.scalar(
        select(func.max(AgentRuntimeRecord.generation)).where(
            AgentRuntimeRecord.runtime_type == RuntimeRole.PARENT.value,
            AgentRuntimeRecord.project_id == project_id,
            AgentRuntimeRecord.session_id == session_id,
        )
    )
    return int(latest or 0) + 1


async def _ensure_parent_runtime_for_gateway(
    gateway: AgentGateway,
    host: AgentRuntimeHost,
    coordinator: ParentChildRuntimeCoordinator,
    *,
    project_path: str,
    project_id: str,
    session_id: str,
    generation: int,
    authorization_service: AgentAuthorizationService,
    agent_context: AgentContext,
    runtime_handlers: dict,
    test_backend: ContainerProjectTestBackend | None,
    store,
    trace_id: str,
    turn_id: str,
) -> tuple[RuntimeHandle, _ParentRuntimeWorker]:
    tool_names = RuntimeRolePolicy.session_tool_names()
    for handle in host.active_handles():
        if (
            handle.spec.role is RuntimeRole.PARENT
            and handle.spec.project_id == project_id
            and handle.spec.session_id == session_id
            and handle.state is not RuntimeState.DESTROYED
        ):
            authorization_context = RuntimeAuthorizationContext(
                authorization_service=authorization_service,
                grant=handle.grant,
                project_id=project_id,
                session_id=session_id,
                agent_id=handle.spec.agent_id,
                generation=handle.spec.generation,
                candidate_tool_ids=frozenset(tool_names),
                trace_id=trace_id,
                turn_id=turn_id,
                node_id=agent_context.node.get("id"),
            )
            parent_capabilities = dict(agent_context.tool_capabilities)
            parent_capabilities.update(
                {name: {"allowed": True} for name in tool_names}
            )
            parent_registry = AgentToolRegistry.from_context(
                agent_context.model_copy(
                    update={"tool_capabilities": parent_capabilities}
                ),
                runtime_handlers=runtime_handlers,
                test_backend=test_backend,
                authorization_context=authorization_context,
            )
            host.refresh_capabilities(
                handle,
                tool_registry=parent_registry,
                authorization_context=authorization_context,
            )
            return handle, gateway._parent_workers[handle.spec.runtime_id]
    grant = authorization_service.resolve(
        identity=AgentIdentity(
            principal_id=f"session:{session_id}",
            role=AgentRole.COORDINATOR,
            project_id=project_id,
            session_id=session_id,
            run_id=session_id,
            agent_id=f"session-{session_id}",
        ),
        policy_version="session-runtime-v1",
        resource_scopes=_session_resource_scopes(
            project_id=project_id,
            session_id=session_id,
        ),
        tool_grants=tuple(ToolGrant(name) for name in tool_names),
        expires_at=None,
    )
    authorization_context = RuntimeAuthorizationContext(
        authorization_service=authorization_service,
        grant=grant,
        project_id=project_id,
        session_id=session_id,
        agent_id=f"session-{session_id}",
        generation=generation,
        candidate_tool_ids=frozenset(tool_names),
        trace_id=trace_id,
        turn_id=turn_id,
        node_id=agent_context.node.get("id"),
    )
    parent_capabilities = dict(agent_context.tool_capabilities)
    parent_capabilities.update(
        {
            name: {"allowed": True}
            for name in tool_names
        }
    )
    parent_registry = AgentToolRegistry.from_context(
        agent_context.model_copy(
            update={"tool_capabilities": parent_capabilities}
        ),
        runtime_handlers=runtime_handlers,
        test_backend=test_backend,
        authorization_context=authorization_context,
    )
    address = AgentAddress(project_id, f"session-{session_id}", generation)
    mailbox = PersistentMailbox(
        Path(project_path) / ".bridle" / "mail.db",
        project_id=project_id,
        consumer_id=f"parent-runtime-{session_id}",
        default_target=address,
    )
    worker = _ParentRuntimeWorker(
        coordinator,
        mailbox,
        address,
        session_id,
        store,
    )
    handle = await host.create_runtime(
        role=RuntimeRole.PARENT,
        project_id=project_id,
        agent_id=f"session-{session_id}",
        generation=generation,
        grant=grant,
        session_id=session_id,
        tool_registry=parent_registry,
        task_factory=worker.run,
        mailbox=mailbox,
        authorization_context=authorization_context,
    )
    existing = gateway._parent_workers.get(handle.spec.runtime_id)
    if existing is not None:
        await mailbox.close()
        return handle, existing
    gateway._parent_workers[handle.spec.runtime_id] = worker
    return handle, worker


async def _recover_child_attempts_for_gateway(
    gateway: AgentGateway,
    *,
    store: ProjectPlanStore,
    project_root: Path,
    project_id: str,
    sessions: async_sessionmaker[AsyncSession],
    facade,
) -> int:
    """Finalize durable child attempts without replaying Provider requests."""
    recoverable = store.list_child_attempts_for_recovery()
    if not recoverable:
        return 0
    recovered_count = 0
    async with sessions() as db:
        host, coordinator = await _components_for_gateway(
            gateway,
            db,
            sessions=sessions,
        )
        for item in recoverable:
            attempt = dict(item["attempt"])
            attempt_id = str(attempt["attempt_id"])
            receipt = await db.scalar(
                select(RuntimeChildAttemptReceiptRecord).where(
                    RuntimeChildAttemptReceiptRecord.attempt_id == attempt_id
                )
            )
            if receipt is not None:
                continue
            turn = await db.scalar(
                select(RuntimeInputDeliveryRecord).where(
                    RuntimeInputDeliveryRecord.message_id
                    == str(attempt["parent_turn_id"])
                )
            )
            if turn is None:
                raise RuntimeError("child_attempt_parent_turn_missing")
            recovered = (
                item
                if item["result"] is not None
                else store.recover_child_attempt_after_restart(
                    attempt_id,
                    result_message_id=f"child-result-{attempt_id}",
                )
            )
            attempt = dict(recovered["attempt"])
            result = dict(recovered["result"])
            child_agent_id = f"child-{attempt_id}"
            child_runtime = await db.scalar(
                select(AgentRuntimeRecord).where(
                    AgentRuntimeRecord.runtime_type == RuntimeRole.CHILD.value,
                    AgentRuntimeRecord.project_id == project_id,
                    AgentRuntimeRecord.session_id
                    == str(attempt["owner_session_id"]),
                    AgentRuntimeRecord.agent_id == child_agent_id,
                    AgentRuntimeRecord.generation == int(attempt["generation"]),
                )
            )
            owner_parent_status = str(turn.turn_status)
            source = AgentAddress(
                project_id,
                child_agent_id,
                int(attempt["generation"]),
            )
            target = AgentAddress(
                project_id,
                str(turn.target_agent_id),
                int(turn.target_generation),
            )
            result_message_id = str(result["result_message_id"])
            mailbox = PersistentMailbox(
                project_root / ".bridle" / "mail.db",
                project_id=project_id,
                consumer_id=f"restart-child-result-{attempt_id}",
                default_target=target,
                facade=facade,
                trace_id=turn.trace_id,
            )

            async def destroy_recovered_child(
                *,
                runtime_id: str | None = (
                    None if child_runtime is None else child_runtime.id
                ),
                session_id: str = str(attempt["owner_session_id"]),
                agent_id: str = child_agent_id,
                generation: int = int(attempt["generation"]),
                recovered_trace_id: str | None = turn.trace_id,
                parent_message_id: str = str(turn.message_id),
                recovered_attempt_id: str = attempt_id,
            ) -> None:
                if runtime_id is None:
                    facade.info_event(
                        "runtime_child.restart_without_runtime",
                        "completed",
                        trace_id=recovered_trace_id,
                        message_id=parent_message_id,
                        project_id=project_id,
                        session_id=session_id,
                        agent_id=agent_id,
                        generation=generation,
                        detail={
                            "attempt_id": recovered_attempt_id,
                            "destroy_required": False,
                        },
                    )
                    return
                await host.destroy_recovered_runtime(
                    runtime_id,
                    project_id=project_id,
                    session_id=session_id,
                    agent_id=agent_id,
                    generation=generation,
                )

            def apply_recovered_result(
                _attempt_id: str,
                _payload: dict,
                *,
                recovered_attempt_id: str = attempt_id,
                recovered_owner_status: str = owner_parent_status,
            ) -> None:
                store.resolve_child_result(
                    recovered_attempt_id,
                    owner_parent_status=recovered_owner_status,
                )

            payload = {
                "attempt_id": attempt_id,
                "node_id": str(attempt["node_id"]),
                "status": str(result["result_status"]),
                "target_role": str(attempt["target_role"]),
                "owner_parent_status": owner_parent_status,
                "result": dict(result["result"]),
            }
            try:
                delivered = False
                for delivery_attempt in range(1, 4):
                    delivered = await coordinator.deliver_child_result(
                        attempt_id=attempt_id,
                        result_message_id=result_message_id,
                        source=source,
                        target=target,
                        payload=payload,
                        apply_result=apply_recovered_result,
                        result_is_resolved=lambda _attempt_id, recovered_attempt_id=attempt_id: str(
                            store.get_child_attempt_result(recovered_attempt_id)[
                                "node_resolution"
                            ]
                        )
                        != "pending",
                        destroy=destroy_recovered_child,
                        destroy_required=child_runtime is not None,
                        mailbox=mailbox,
                        trace_id=turn.trace_id,
                    )
                    if delivered:
                        break
                    if delivery_attempt < 3:
                        await asyncio.sleep(0.01)
                if not delivered:
                    raise RuntimeError("child_result_recovery_incomplete")
            finally:
                await mailbox.close()
            facade.info_event(
                "runtime_child.result_recovered",
                "completed",
                trace_id=turn.trace_id,
                message_id=result_message_id,
                project_id=project_id,
                agent_id=child_agent_id,
                generation=int(attempt["generation"]),
                session_id=str(attempt["owner_session_id"]),
                detail={"attempt_id": attempt_id},
            )
            recovered_count += 1
    return recovered_count


async def _shutdown_gateway(gateway: AgentGateway) -> ProjectRuntimeStopAllResult:
    """Destroy HTTP-owned runtimes before the application releases its database."""
    registry = gateway._project_runtime_registry
    facade = get_logging_facade()
    gateway._accepting_turns = False
    facade.info_event(
        "agent_gateway.shutdown",
        "started",
        detail={
            "turn_task_count": len(gateway._turn_tasks),
            "runtime_component_count": len(gateway._runtime_components),
            "parent_worker_count": len(gateway._parent_workers),
            "outbox_forwarder_count": len(gateway._outbox_forwarders),
            "verification_loop_count": len(gateway._verification_loops),
        },
    )
    await registry.begin_shutdown()
    failures: list[ProjectRuntimeStopFailure] = []
    turn_tasks = tuple(gateway._turn_tasks.items())
    for _, task in turn_tasks:
        if not task.done():
            task.cancel()
    if turn_tasks:
        turn_results = await asyncio.gather(
            *(task for _, task in turn_tasks),
            return_exceptions=True,
        )
        for (turn_id, _), result in zip(turn_tasks, turn_results, strict=True):
            if isinstance(result, BaseException) and not isinstance(
                result,
                asyncio.CancelledError,
            ):
                failures.append(
                    ProjectRuntimeStopFailure(
                        turn_id,
                        "gateway_turn_task_stop_failed",
                        type(result).__name__,
                    )
                )
    gateway._turn_tasks.clear()
    async with gateway._verification_loop_lock:
        verification_loops = list(gateway._verification_loops.items())
        gateway._verification_loops.clear()
    for _, handle in verification_loops:
        handle.stop.set()
        handle.wake.set()
    if verification_loops:
        loop_results = await asyncio.gather(
            *(handle.task for _, handle in verification_loops),
            return_exceptions=True,
        )
        for ((_, project_id), _), result in zip(
            verification_loops,
            loop_results,
            strict=True,
        ):
            if isinstance(result, BaseException):
                failures.append(
                    ProjectRuntimeStopFailure(
                        project_id,
                        "verification_loop_stop_failed",
                        type(result).__name__,
                    )
                )
    async with gateway._outbox_forwarder_lock:
        forwarders = list(gateway._outbox_forwarders.items())
        gateway._outbox_forwarders.clear()
    for _, handle in forwarders:
        handle.stop.set()
    if forwarders:
        task_results = await asyncio.gather(
            *(handle.task for _, handle in forwarders),
            return_exceptions=True,
        )
        close_results = await asyncio.gather(
            *(handle.mailbox.close() for _, handle in forwarders),
            return_exceptions=True,
        )
        for ((_, project_id), _), result in zip(forwarders, task_results, strict=True):
            if isinstance(result, BaseException):
                failures.append(
                    ProjectRuntimeStopFailure(
                        project_id,
                        "change_outbox_forwarder_stop_failed",
                        type(result).__name__,
                    )
                )
        for ((_, project_id), _), result in zip(forwarders, close_results, strict=True):
            if isinstance(result, BaseException):
                failures.append(
                    ProjectRuntimeStopFailure(
                        project_id,
                        "change_outbox_forwarder_mailbox_close_failed",
                        type(result).__name__,
                    )
                )
    registry_result = await registry.stop_all()
    failures.extend(registry_result.failures)
    async with gateway._runtime_components_lock:
        components = list(gateway._runtime_components.values())
        gateway._runtime_components.clear()
        gateway._parent_workers.clear()
    for _, host, _ in components:
        parents = [
            handle
            for handle in host.active_handles()
            if handle.spec.role is RuntimeRole.PARENT
        ]
        for handle in parents:
            try:
                await host.destroy(handle)
            except Exception as exc:
                failures.append(
                    ProjectRuntimeStopFailure(
                        handle.spec.project_id,
                        "gateway_parent_runtime_destroy_failed",
                        type(exc).__name__,
                    )
                )
        for handle in host.active_handles():
            try:
                await host.destroy(handle)
            except Exception as exc:
                failures.append(
                    ProjectRuntimeStopFailure(
                        handle.spec.project_id,
                        "gateway_runtime_destroy_failed",
                        type(exc).__name__,
                    )
                )
    gateway._session_memory_manager = None
    result = ProjectRuntimeStopAllResult(tuple(failures))
    facade.info_event(
        "agent_gateway.shutdown",
        "completed" if not failures else "partial",
        error_code=None if not failures else "agent_gateway_shutdown_partial",
        detail={"failure_count": len(failures)},
    )
    return result


class AgentGateway:
    """Run planning and execution turns through one project-scoped runtime."""

    def __init__(
        self,
        project_runtime_registry: ProjectRuntimeRegistry,
        verification_executor_factory: (
            Callable[[ProjectPlanStore], VerificationExecutor] | None
        ) = None,
        *,
        container_backend_registry: ContainerBackendRegistry,
        provider_factory: AgentProviderBuilder,
        event_bus: EventBus | None = None,
        observability: ObservabilityFacade | None = None,
    ) -> None:
        self._project_runtime_registry = project_runtime_registry
        self._container_backend_registry = container_backend_registry
        self._provider_factory = provider_factory
        self._event_bus = event_bus
        self._observability = (
            observability if observability is not None else get_observability()
        )
        self._authorization_service = AgentAuthorizationService(
            decision_logger=_log_authorization_decision,
        )
        self._verification_executor_factory = (
            verification_executor_factory
            or (
                lambda store: CandidateVerificationExecutor(
                    store,
                    self._container_backend_registry,
                )
            )
        )
        self._session_memory_manager: SessionMemoryWindowManager | None = (
            SessionMemoryWindowManager(
                optimizer=self._provider_factory.create_memory_optimizer(),
                token_counter=DeepSeekRequestTokenizer(
                    model="deepseek-chat"
                ).count_messages,
            )
        )
        self._runtime_components_lock = asyncio.Lock()
        self._runtime_components: dict[
            int,
            tuple[object, AgentRuntimeHost, ParentChildRuntimeCoordinator],
        ] = {}
        self._parent_workers: dict[str, _ParentRuntimeWorker] = {}
        self._parent_runtime_lock = asyncio.Lock()
        self._outbox_forwarders: dict[
            tuple[str, str],
            _OutboxForwarderHandle,
        ] = {}
        self._outbox_forwarder_lock = asyncio.Lock()
        self._verification_loops: dict[
            tuple[str, str],
            _VerificationLoopHandle,
        ] = {}
        self._verification_loop_lock = asyncio.Lock()
        self._accepting_turns = True
        self._turn_tasks: dict[str, asyncio.Task[None]] = {}

    def _memory_manager(self) -> SessionMemoryWindowManager:
        if self._session_memory_manager is None:
            self._session_memory_manager = SessionMemoryWindowManager(
                optimizer=self._provider_factory.create_memory_optimizer(),
                token_counter=DeepSeekRequestTokenizer(
                    model="deepseek-chat"
                ).count_messages,
            )
        return self._session_memory_manager

    async def _ensure_verification_loop(
        self,
        *,
        store: ProjectPlanStore,
        project_id: str,
    ) -> _VerificationLoopHandle:
        return await _ensure_verification_loop_for_gateway(
            self,
            store=store,
            project_id=project_id,
        )

    async def _ensure_change_outbox_forwarder(
        self,
        *,
        project_path: str,
        project_id: str,
        facade,
        trace_id: str,
    ) -> _OutboxForwarderHandle:
        return await _ensure_change_outbox_forwarder_for_gateway(
            self,
            project_path=project_path,
            project_id=project_id,
            facade=facade,
            trace_id=trace_id,
        )

    async def _components_for(
        self,
        db: AsyncSession,
    ) -> tuple[AgentRuntimeHost, ParentChildRuntimeCoordinator]:
        return await _components_for_gateway(self, db)

    async def _ensure_parent_runtime(
        self,
        host: AgentRuntimeHost,
        coordinator: ParentChildRuntimeCoordinator,
        **kwargs,
    ) -> tuple[RuntimeHandle, _ParentRuntimeWorker]:
        return await _ensure_parent_runtime_for_gateway(
            self,
            host,
            coordinator,
            **kwargs,
        )

    async def recover_project_runtime(
        self,
        *,
        project_path: str,
        project_id: str,
        sessions: async_sessionmaker[AsyncSession],
        facade,
    ) -> None:
        """Recover one project's durable work through this gateway only."""
        facade.info_event(
            "agent_gateway.project_recovery",
            "started",
            project_id=project_id,
        )
        try:
            await _recover_project_runtime_for_gateway(
                self,
                project_path=project_path,
                project_id=project_id,
                sessions=sessions,
                facade=facade,
            )
        except Exception as exc:
            facade.error_event(
                "agent_gateway.project_recovery",
                "failed",
                project_id=project_id,
                error_code=type(exc).__name__,
                detail={"reason": "project_runtime_recovery_failed"},
            )
            raise
        facade.info_event(
            "agent_gateway.project_recovery",
            "completed",
            project_id=project_id,
        )

    async def shutdown(self) -> ProjectRuntimeStopAllResult:
        """Stop only the runtime state owned by this gateway instance."""
        return await _shutdown_gateway(self)

    async def close_session(self, db: AsyncSession, session_id: str):
        """Destroy this session's Gateway runtimes and close it without deleting history."""
        session = await ProjectSessionService.get(db, session_id)
        host, _ = await self._components_for(db)
        runtime_ids = {
            handle.spec.runtime_id
            for handle in host.active_handles()
            if handle.spec.session_id == session_id
        }
        bind = db.bind
        if bind is None:
            raise RuntimeError("runtime_database_bind_required")
        lifecycle = RuntimeSessionLifecycle(
            async_sessionmaker(bind, expire_on_commit=False),
            host=host,
            trace_id=current_log_context().get("trace_id"),
        )
        await lifecycle.close_session(session_id)
        await db.rollback()
        closed_session = await ProjectSessionService.close(db, session.id)
        for runtime_id in runtime_ids:
            self._parent_workers.pop(runtime_id, None)
        if self._session_memory_manager is not None:
            self._session_memory_manager.drop(session_id)
        return closed_session

    @staticmethod
    def _sessions_for(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
        bind = db.bind
        if bind is None:
            raise RuntimeError("runtime_database_bind_required")
        return async_sessionmaker(bind, expire_on_commit=False)

    def _publish_turn(self, turn: ProjectTurnReadSchema) -> None:
        if self._event_bus is None:
            return
        self._event_bus.publish(
            "turn.updated",
            {
                "turn_id": turn.turn_id,
                "session_id": turn.session_id,
                "status": turn.status,
                "version": turn.version,
            },
        )

    async def _enqueue_turn_mail(
        self,
        db: AsyncSession,
        delivery: RuntimeInputDeliveryRecord,
        *,
        project_path: str,
    ) -> int | None:
        target = AgentAddress(
            delivery.project_id,
            delivery.target_agent_id,
            delivery.target_generation,
        )
        mailbox = PersistentMailbox(
            Path(project_path) / ".bridle" / "mail.db",
            project_id=delivery.project_id,
            consumer_id=f"gateway-{delivery.session_id}",
            default_target=target,
            facade=get_logging_facade(),
            trace_id=delivery.trace_id,
        )
        try:
            result = mailbox.enqueue(
                MailEnvelope(
                    message_id=delivery.message_id,
                    message_type="runtime-input",
                    source=AgentAddress(delivery.project_id, "session-gateway", 1),
                    target=target,
                    payload={
                        "session_id": delivery.session_id,
                        "session_message_id": delivery.session_message_id,
                    },
                )
            )
        finally:
            await mailbox.close()
        if result.status not in {"inserted", "existing"}:
            get_logging_facade().warn_event(
                "turn.mail_enqueue",
                "retry",
                trace_id=delivery.trace_id,
                message_id=delivery.message_id,
                project_id=delivery.project_id,
                session_id=delivery.session_id,
                agent_id=delivery.target_agent_id,
                generation=delivery.target_generation,
                error_code=f"mail_{result.status}",
                detail={"attempt": delivery.attempt},
            )
            return None
        if delivery.status != "delivered" or delivery.mail_enqueued_at is None:
            delivery.status = "delivered"
            delivery.mail_enqueued_at = datetime.now(UTC).replace(tzinfo=None)
            await db.commit()
        return int(result.sequence_no) if result.sequence_no is not None else None

    def _schedule_turn(
        self,
        sessions: async_sessionmaker[AsyncSession],
        turn_id: str,
    ) -> None:
        if not self._accepting_turns:
            raise ConflictError(
                resource="turn",
                message="Agent runtime is shutting down",
                error_code="runtime_shutting_down",
            )
        current = self._turn_tasks.get(turn_id)
        if current is not None and not current.done():
            return
        task = asyncio.create_task(
            self._run_turn_observed(sessions, turn_id),
            name=f"agent-turn:{turn_id}",
        )
        self._turn_tasks[turn_id] = task

        def observe(done: asyncio.Task[None]) -> None:
            if self._turn_tasks.get(turn_id) is done:
                self._turn_tasks.pop(turn_id, None)
            if done.cancelled():
                return
            error = done.exception()
            if error is not None:
                get_logging_facade().error_event(
                    "turn.task_failed",
                    "failed",
                    message_id=turn_id,
                    error_code=type(error).__name__,
                    detail={"turn_id": turn_id},
                )

        task.add_done_callback(observe)

    async def _run_turn_observed(
        self,
        sessions: async_sessionmaker[AsyncSession],
        turn_id: str,
    ) -> None:
        async with sessions() as db:
            delivery = await ProjectTurnService.get_record(db, turn_id)
        if delivery.turn_status in TERMINAL_TURN_STATUSES:
            return
        trace_id = str(delivery.trace_id or f"runtime-turn-{turn_id}")
        attempt = max(1, int(delivery.attempt) + 1)
        context = ObservabilityContext(
            trace_id=trace_id,
            message_id=turn_id,
            project_id=str(delivery.project_id),
            agent_id=str(delivery.target_agent_id),
            generation=int(delivery.target_generation),
            session_id=str(delivery.session_id),
            run_id=turn_id,
            node_id=delivery.node_id,
            phase="turn",
            run_mode="production",
        )
        observability = self._observability
        with (
            observability.bind_context(context),
            log_context_scope(
                trace_id=trace_id,
                message_id=turn_id,
                project_id=delivery.project_id,
                session_id=delivery.session_id,
                run_id=turn_id,
                node_id=delivery.node_id,
                agent_id=delivery.target_agent_id,
                generation=delivery.target_generation,
                phase="turn",
                run_mode="production",
            ),
        ):
            trace = None
            try:
                trace = observability.start_trace(
                    "agent.turn",
                    trace_id=trace_id,
                    message_id=turn_id,
                    project_id=delivery.project_id,
                    session_id=delivery.session_id,
                    run_id=turn_id,
                    node_id=delivery.node_id,
                    agent_id=delivery.target_agent_id,
                    generation=delivery.target_generation,
                    role=str(
                        delivery.execution_snapshot_json.get("role") or "planning"
                    ),
                    attempt=attempt,
                )
            except Exception:
                logger.error(
                    "observability_turn_trace_start_failed",
                    extra={"detail": {"turn_id": turn_id}},
                    exc_info=False,
                )

            status = "failed"
            error_code: str | None = "turn_execution_incomplete"
            try:
                await self._run_turn(sessions, turn_id)
                async with sessions() as db:
                    terminal = await ProjectTurnService.get_record(db, turn_id)
                status = str(terminal.turn_status)
                error_code = terminal.error_code
            except asyncio.CancelledError:
                status = "cancelled"
                error_code = "turn_cancelled"
                raise
            except Exception as exc:
                status = "failed"
                error_code = type(exc).__name__
                raise
            finally:
                if trace is not None:
                    try:
                        trace.end(status=status, error_code=error_code)
                    except Exception:
                        logger.error(
                            "observability_turn_trace_end_failed",
                            extra={"detail": {"turn_id": turn_id}},
                            exc_info=False,
                        )

    async def submit_turn(
        self,
        db: AsyncSession,
        session_id: str,
        content: str,
        idempotency_key: str,
        *,
        node_id: str | None = None,
    ) -> ProjectTurnReadSchema:
        """Persist one immutable Turn and schedule it without retaining the request session."""
        if not self._accepting_turns:
            raise ConflictError(
                resource="turn",
                message="Agent runtime is shutting down",
                error_code="runtime_shutting_down",
            )
        session = await ProjectSessionService.get(db, session_id)
        if session.status != "active":
            raise ConflictError(
                resource="project_session",
                message="Closed sessions retain history but cannot accept new turns",
                error_code="project_session_closed",
            )
        if not session.available or not Path(session.project_path).is_dir():
            raise ConflictError(
                resource="project_session",
                message="Project path is unavailable; history is read-only",
                error_code="project_unavailable_read_only",
            )
        store = await ProjectMapService.store_for(db, session.project_id)
        readiness = store.readiness()
        if not readiness["can_chat"]:
            raise ConflictError(
                resource="project_map",
                message="Project map is not ready for chat",
                error_code="project_map_not_ready",
                details=readiness,
            )
        candidate_id: str | None = None
        if session.role == "executing":
            if node_id is None:
                raise ConflictError(
                    resource="project_session",
                    message="Executing turns require an explicit plan node",
                    error_code="execution_node_required",
                )
            execution_node = store.get_node(node_id)
            try:
                candidate_id = CandidateExecutionService.candidate_id_from_execution_spec(
                    execution_node.get("execution_spec"),
                    expected_node_id=node_id,
                )
            except Exception as exc:
                error_code = _execution_spec_error_code(exc)
                raise ConflictError(
                    resource="plan_node",
                    message="Execution node has no valid materialized candidate",
                    error_code=error_code,
                    details={
                        "node_id": node_id,
                        "reason": error_code,
                    },
                ) from exc
            if execution_node["status"] != "running":
                store.start_node(node_id)
        elif node_id is not None:
            raise ConflictError(
                resource="project_session",
                message="Only executing turns can select a plan node",
                error_code="planning_node_forbidden",
            )
        runtime_host, _ = await self._components_for(db)
        parent_generation = await _parent_generation(
            db,
            runtime_host,
            project_id=session.project_id,
            session_id=session_id,
        )
        target = AgentAddress(
            session.project_id,
            f"session-{session_id}",
            parent_generation,
        )
        request_trace = current_log_context().get("trace_id")
        trace_id = (
            str(request_trace)
            if request_trace
            else f"runtime-turn-{secrets.token_hex(8)}"
        )
        snapshot = ProjectTurnService.build_snapshot(
            project_id=session.project_id,
            session_id=session_id,
            role=session.role,
            node_id=node_id,
            candidate_id=candidate_id,
            map_revision=str(store.latest_change_seq()),
            content=content,
        )
        turn, created = await ProjectTurnService.create_or_get(
            db,
            session_id=session_id,
            content=content,
            idempotency_key=idempotency_key,
            execution_snapshot=snapshot,
            target_address=target.to_uri(),
            target_agent_id=target.agent_id,
            target_generation=target.generation,
            trace_id=trace_id,
        )
        if not created:
            current_task = self._turn_tasks.get(turn.turn_id)
            if turn.status != "queued" or (
                current_task is not None and not current_task.done()
            ):
                return turn
            facade = get_logging_facade()
            detail = {
                "turn_id": turn.turn_id,
                "version": turn.version,
                "reason": "idempotent_replay_missing_task",
            }
            facade.info_event(
                "turn.idempotent_recovery",
                "started",
                trace_id=trace_id,
                message_id=turn.turn_id,
                project_id=turn.project_id,
                session_id=turn.session_id,
                detail=detail,
            )
            try:
                delivery = await ProjectTurnService.get_record(db, turn.turn_id)
                await self._enqueue_turn_mail(
                    db,
                    delivery,
                    project_path=session.project_path,
                )
                self._schedule_turn(self._sessions_for(db), turn.turn_id)
            except BaseException as exc:
                facade.error_event(
                    "turn.idempotent_recovery",
                    "failed",
                    trace_id=trace_id,
                    message_id=turn.turn_id,
                    project_id=turn.project_id,
                    session_id=turn.session_id,
                    error_code=type(exc).__name__,
                    detail=detail,
                )
                raise
            facade.info_event(
                "turn.idempotent_recovery",
                "completed",
                trace_id=trace_id,
                message_id=turn.turn_id,
                project_id=turn.project_id,
                session_id=turn.session_id,
                detail=detail,
            )
            self._publish_turn(turn)
            return turn
        delivery = await ProjectTurnService.get_record(db, turn.turn_id)
        await self._enqueue_turn_mail(
            db,
            delivery,
            project_path=session.project_path,
        )
        if turn.status not in TERMINAL_TURN_STATUSES:
            self._schedule_turn(self._sessions_for(db), turn.turn_id)
        self._publish_turn(turn)
        return turn

    async def cancel_turn(
        self,
        db: AsyncSession,
        turn_id: str,
    ) -> ProjectTurnReadSchema:
        """Persist idempotent cancellation, then cancel and observe the owned task."""
        turn = await ProjectTurnService.cancel(db, turn_id)
        self._publish_turn(turn)
        task = self._turn_tasks.get(turn_id)
        if task is not None and task is not asyncio.current_task():
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return turn

    async def recover_turns(
        self,
        sessions: async_sessionmaker[AsyncSession],
    ) -> int:
        """Replay only Turns durably proven not to have started a Provider request."""
        facade = get_logging_facade()
        facade.info_event("turn.recovery", "started", detail={"attempt": 1})
        scheduled: list[str] = []
        recovered = 0
        async with sessions() as db:
            turns = await ProjectTurnService.list_nonterminal(db)
            for turn in turns:
                record = await ProjectTurnService.get_record(db, turn.turn_id)
                if (
                    record.provider_request_state == "started"
                    or record.turn_status == "waiting_child"
                ):
                    interrupted = await ProjectTurnService.transition(
                        db,
                        record.message_id,
                        "interrupted",
                        provider_request_state="finished",
                        error_code="interrupted_unknown",
                        error_summary="Provider result is unknown after process restart",
                        retryable=False,
                    )
                    self._publish_turn(interrupted)
                    facade.info_event(
                        "turn.interrupted",
                        "completed",
                        trace_id=record.trace_id,
                        message_id=record.message_id,
                        project_id=record.project_id,
                        session_id=record.session_id,
                        detail={"reason": "process_restart", "version": interrupted.version},
                    )
                    recovered += 1
                    continue
                if record.turn_status == "running":
                    retried = await ProjectTurnService.transition(
                        db,
                        record.message_id,
                        "retrying",
                        provider_request_state="not_started",
                    )
                    self._publish_turn(retried)
                scheduled.append(record.message_id)
                facade.info_event(
                    "turn.recovered",
                    "completed",
                    trace_id=record.trace_id,
                    message_id=record.message_id,
                    project_id=record.project_id,
                    session_id=record.session_id,
                    detail={"provider_state": record.provider_request_state},
                )
                recovered += 1
        for turn_id in scheduled:
            self._schedule_turn(sessions, turn_id)
        facade.info_event(
            "turn.recovery",
            "completed",
            detail={"recovered": recovered, "scheduled": len(scheduled)},
        )
        return recovered

    async def _run_turn(
        self,
        sessions: async_sessionmaker[AsyncSession],
        turn_id: str,
    ) -> None:
        facade = get_logging_facade()
        async with sessions() as db:
            record = await ProjectTurnService.get_record(db, turn_id)
            if record.turn_status in TERMINAL_TURN_STATUSES:
                return
            if (
                record.provider_request_state == "started"
                or record.turn_status == "waiting_child"
            ):
                interrupted = await ProjectTurnService.transition(
                    db,
                    turn_id,
                    "interrupted",
                    provider_request_state="finished",
                    error_code="interrupted_unknown",
                    error_summary="Provider result is unknown",
                    retryable=False,
                )
                self._publish_turn(interrupted)
                return
            session = await ProjectSessionService.get(db, record.session_id)
            sequence_no: int | None = None
            for attempt in range(1, 4):
                sequence_no = await self._enqueue_turn_mail(
                    db,
                    record,
                    project_path=session.project_path,
                )
                if sequence_no is not None:
                    break
                if attempt < 3:
                    await asyncio.sleep(0.01 * attempt)
            if sequence_no is None:
                failed = await ProjectTurnService.transition(
                    db,
                    turn_id,
                    "failed",
                    error_code="runtime_input_pending",
                    error_summary="Runtime input could not be enqueued",
                    retryable=True,
                )
                self._publish_turn(failed)
                return
            running = await ProjectTurnService.transition(
                db,
                turn_id,
                "running",
                attempt=max(1, record.attempt + 1),
                provider_request_state="not_started",
            )
            self._publish_turn(running)
            record = await ProjectTurnService.get_record(db, turn_id)
            try:
                assistant, terminal_status = await self._execute_persisted_turn(
                    db,
                    record,
                    sequence_no=sequence_no,
                )
            except asyncio.CancelledError:
                db.expire_all()
                cancelled = await ProjectTurnService.cancel(db, turn_id)
                self._publish_turn(cancelled)
                raise
            except Exception as exc:
                db.expire_all()
                current = await ProjectTurnService.get_record(db, turn_id)
                if current.turn_status in TERMINAL_TURN_STATUSES:
                    return
                api_error = getattr(exc, "api_error", None)
                error_code = str(
                    getattr(api_error, "code", None)
                    or getattr(exc, "error_code", None)
                    or getattr(exc, "code", None)
                    or type(exc).__name__
                )
                failed = await ProjectTurnService.transition(
                    db,
                    turn_id,
                    "failed",
                    provider_request_state="finished",
                    error_code=error_code,
                    error_summary="Turn execution failed",
                    retryable=bool(getattr(exc, "retryable", False)),
                )
                self._publish_turn(failed)
                facade.error_event(
                    "turn.task_failed",
                    "failed",
                    trace_id=current.trace_id,
                    message_id=turn_id,
                    project_id=current.project_id,
                    session_id=current.session_id,
                    error_code=error_code,
                    detail={"phase": "execution"},
                )
                return
            db.expire_all()
            completed = await ProjectTurnService.get(db, turn_id)
            if (
                completed.status != terminal_status
                or completed.result_message_id != assistant.id
            ):
                raise RuntimeError("turn_result_commit_incomplete")
            self._publish_turn(completed)
            facade.info_event(
                "turn.task_completed",
                "completed",
                message_id=turn_id,
                project_id=completed.project_id,
                session_id=completed.session_id,
                detail={
                    "result_message_id": assistant.id,
                    "status": completed.status,
                    "version": completed.version,
                },
            )

    async def _execute_persisted_turn(
        self,
        db: AsyncSession,
        delivery: RuntimeInputDeliveryRecord,
        *,
        sequence_no: int,
    ) -> tuple[ProjectMessageReadSchema, str]:
        """Execute one persisted immutable Turn through the existing runtime chain."""
        snapshot = dict(delivery.execution_snapshot_json)
        turn_id = str(delivery.message_id)
        session_id = str(delivery.session_id)
        node_id = delivery.node_id
        session_message_id = str(delivery.session_message_id)
        map_revision = delivery.map_revision
        persisted_candidate_id = delivery.candidate_id
        persisted_trace_id = delivery.trace_id
        session = await ProjectSessionService.get(db, session_id)
        session = session.model_copy(update={"role": str(snapshot["role"])})
        input_record = await db.get(ProjectMessageRecord, session_message_id)
        if input_record is None or input_record.session_id != session_id:
            raise RuntimeError("runtime_input_message_not_found")
        content = input_record.content
        ProjectTurnService.verify_submission_content(delivery, content)
        input_message = ProjectMessageReadSchema.model_validate(input_record)
        if session.status != "active":
            raise ConflictError(
                resource="project_session",
                message="Closed sessions retain history but cannot accept new turns",
                error_code="project_session_closed",
            )
        if not session.available or not Path(session.project_path).is_dir():
            raise ConflictError(
                resource="project_session",
                message="Project path is unavailable; history is read-only",
                error_code="project_unavailable_read_only",
            )
        facade = get_logging_facade()
        child_sessions = self._sessions_for(db)
        runtime_trace_id = persisted_trace_id or f"runtime-turn-{secrets.token_hex(8)}"
        started = time.monotonic()
        facade.info_event(
            "project_agent_turn",
            "started",
            trace_id=runtime_trace_id,
            session_id=session_id,
            detail={"project_id": session.project_id, "role": session.role},
        )
        execution_node: dict | None = None
        candidate_setup = None
        execution_attempt_id: str | None = None
        container_test_backend = None
        try:
            store = await ProjectMapService.store_for(db, session.project_id)
            readiness = store.readiness()
            if not readiness["can_chat"]:
                raise ConflictError(
                    resource="project_map",
                    message="Project map is not ready for chat",
                    error_code="project_map_not_ready",
                    details=readiness,
                )
            if str(store.latest_change_seq()) != str(map_revision):
                raise ConflictError(
                    resource="turn",
                    message="Project map changed after Turn submission",
                    error_code="turn_snapshot_mismatch",
                    details={"turn_id": turn_id},
                )
            if session.role == "executing":
                if node_id is None:
                    raise ConflictError(
                        resource="project_session",
                        message="Executing turns require an explicit plan node",
                        error_code="execution_node_required",
                    )
                execution_node = store.get_node(node_id)
                if execution_node["status"] != "running":
                    raise ConflictError(
                        resource="turn",
                        message="Execution node changed after Turn submission",
                        error_code="turn_snapshot_mismatch",
                        details={"turn_id": turn_id, "node_id": node_id},
                    )
            elif node_id is not None:
                raise ConflictError(
                    resource="project_session",
                    message="Planning turns cannot select an execution node",
                    error_code="planning_node_forbidden",
                )

            runtime_host, runtime_coordinator = await self._components_for(db)

            async def owner_parent_fact() -> tuple[str, bool]:
                async with runtime_host.session_factory() as owner_db:
                    owner = await ProjectTurnService.get_record(owner_db, turn_id)
                status = str(owner.turn_status)
                if owner.cancel_requested_at is not None:
                    status = "cancelled"
                return status, status in {"queued", "running", "waiting_child"}

            parent_generation = await _parent_generation(
                db,
                runtime_host,
                project_id=session.project_id,
                session_id=session_id,
            )
            parent_handle: RuntimeHandle | None = None
            child_handles: list[RuntimeHandle] = []
            child_attempt_runs: dict[str, _ChildAttemptRun] = {}
            parent_address = AgentAddress(
                session.project_id,
                f"session-{session_id}",
                parent_generation,
            )
            bounded_messages = await ProjectTurnService.list_context_messages(
                db,
                turn_id,
            )
            memory = await self._memory_manager().context_for_turn(
                db,
                session_id,
                current_message=input_message,
                bounded_messages=bounded_messages,
            )
            overview = store.overview()
            skill_ids = SkillRegistry.default().list_ids()
            capabilities = RuntimeRolePolicy.manifest(session.role)
            allowed_files = [] if execution_node is None else list(execution_node.get("files") or [])
            node_tests = [] if execution_node is None else list(execution_node.get("tests") or [])
            readonly_files: list[str] = []
            workspace_root = session.project_path
            candidate_id = persisted_candidate_id
            if execution_node is not None:
                readonly_files = store.contract_readonly_paths_for_node(execution_node["id"])
                allowed_files = sorted(set(allowed_files) | set(readonly_files))
                active_contract_row = store.get_active_test_contract(
                    execution_node["id"]
                )
                test_contract = (
                    None
                    if active_contract_row is None
                    else FrozenTestContract.from_dict(active_contract_row["snapshot"])
                )
                modification = store.get_modification_workflow(execution_node["id"])
                formal_contract_active = bool(
                    test_contract is not None
                    and modification is not None
                    and modification["state"]
                    in {
                        ModificationState.RED_VERIFYING.value,
                        ModificationState.IMPLEMENTING.value,
                    }
                )
                persisted_execution_spec = execution_node.get("execution_spec")
                candidate_base_map_seq = int(
                    (
                        persisted_execution_spec
                        if isinstance(persisted_execution_spec, dict)
                        else {}
                    ).get("base_map_seq", -1)
                )
                if (
                    formal_contract_active
                    and test_contract is not None
                    and test_contract.map_seq != candidate_base_map_seq
                ):
                    raise ConflictError(
                        resource="turn",
                        message="Execution contract changed after candidate materialization",
                        error_code="turn_snapshot_mismatch",
                        details={"turn_id": turn_id, "node_id": node_id},
                    )
                candidate_service = CandidateExecutionService(session.project_path)
                candidate_reuse_started = time.perf_counter()
                try:
                    candidate_setup = candidate_service.load_execution_spec(
                        persisted_execution_spec,
                        expected_node_id=execution_node["id"],
                        run_id=session_id,
                    )
                except Exception as exc:
                    error_code = _execution_spec_error_code(exc)
                    raise ConflictError(
                        resource="turn",
                        message="Materialized execution candidate is invalid",
                        error_code=error_code,
                        details={
                            "turn_id": turn_id,
                            "node_id": execution_node["id"],
                            "reason": error_code,
                        },
                    ) from exc
                if (
                    persisted_candidate_id is None
                    or candidate_setup.candidate_id != persisted_candidate_id
                    or candidate_setup.request.candidate_id != persisted_candidate_id
                    or Path(candidate_setup.workspace.candidate_rel).name
                    != persisted_candidate_id
                    or candidate_setup.boundary_fingerprint
                    != candidate_setup.request.boundary_fingerprint
                    or candidate_setup.request.base_map_seq != candidate_base_map_seq
                    or tuple(candidate_setup.request.readonly_files)
                    != tuple(readonly_files)
                ):
                    raise ConflictError(
                        resource="turn",
                        message="Candidate identity changed after Turn submission",
                        error_code="turn_snapshot_mismatch",
                        details={"turn_id": turn_id, "node_id": node_id},
                    )
                candidate_id = candidate_setup.candidate_id
                execution_attempt = store.dispatch_child_agent(
                    execution_node["id"],
                    target_role="executing",
                    parent_turn_id=turn_id,
                    owner_session_id=session_id,
                    dispatch_parameters={
                        "candidate_id": candidate_id,
                        "execution_owner": "session_turn",
                    },
                )
                execution_attempt_id = str(execution_attempt["attempt_id"])
                workspace_root = str(candidate_setup.workspace.project_dir)
                allowed_files = sorted(set(allowed_files) | set(candidate_setup.workspace.write_set))
                node_tests = list(candidate_setup.request.tests or node_tests)
                facade.info_event(
                    "candidate_execution_spec.reused",
                    "completed",
                    session_id=session_id,
                    duration_ms=max(
                        0,
                        int((time.perf_counter() - candidate_reuse_started) * 1000),
                    ),
                    detail={
                        "project_id": session.project_id,
                        "node_id": execution_node["id"],
                        "candidate_id": candidate_id,
                        "boundary_fingerprint": candidate_setup.boundary_fingerprint,
                        "image_digest": candidate_setup.request.image_version,
                        "result": "reused",
                        "module_id": candidate_setup.module_id,
                        "base_map_seq": candidate_base_map_seq,
                    },
                )
                red_verification = bool(
                    test_contract is not None
                    and modification is not None
                    and modification["state"] == ModificationState.RED_VERIFYING.value
                )
                if red_verification and test_contract is not None:
                    node_tests = [command.raw_command for command in test_contract.commands]
                    required_command_ids = [
                        command.command_id for command in test_contract.commands
                    ]
                    test_map_seq = test_contract.map_seq
                else:
                    approved_commands = TestCommandCompiler.compile_commands(
                        test_commands=node_tests,
                        test_entity_id=execution_node["id"],
                        map_seq=candidate_base_map_seq,
                    )
                    required_command_ids = [
                        command.command_id for command in approved_commands
                    ]
                    test_map_seq = candidate_base_map_seq
                container_backend = self._container_backend_registry.for_project(
                    session.project_path
                )
                container_test_backend = ContainerProjectTestBackend(
                    container_backend,
                    candidate_request=candidate_setup.request,
                    candidate_root=str(candidate_setup.workspace.root),
                    module_root=str(candidate_setup.workspace.module_root),
                    candidate_rel=candidate_setup.workspace.candidate_rel,
                    test_entity_id=execution_node["id"],
                    required_commands=node_tests,
                    required_command_ids=required_command_ids,
                    map_seq=test_map_seq,
                    test_contract=test_contract,
                    red_verification=red_verification,
                )
            context_node = execution_node or {
                "id": "project-runtime",
                "title": session.title,
                "goal": "Continue the project plan and execute only when permitted.",
                "node_type": "project_session",
                "depends_on": [],
            }
            if candidate_setup is None:
                await self._ensure_change_outbox_forwarder(
                    project_path=session.project_path,
                    project_id=session.project_id,
                    facade=facade,
                    trace_id=runtime_trace_id,
                )
            capabilities["sandbox"] = {
                "run_id": session_id,
                "node_id": context_node["id"],
                "module_id": (
                    candidate_setup.module_id
                    if candidate_setup is not None
                    else str(context_node.get("module_id") or context_node["id"])
                ),
                "workspace_root": workspace_root,
                "project_root": session.project_path,
                "project_id": session.project_id,
                "agent_id": f"session-{session_id}",
                "generation": parent_generation,
                "provider_invocation_id": turn_id,
                "provider_generation": parent_generation,
                "trace_id": runtime_trace_id,
                "formal_workspace": candidate_setup is None,
                "allowed_files": allowed_files,
                "readonly_files": readonly_files,
                "node_tests": node_tests,
                "network_allowed": False,
                "candidate_id": candidate_id,
                "boundary_fingerprint": (
                    candidate_setup.boundary_fingerprint
                    if candidate_setup is not None
                    else None
                ),
            }
            context = AgentContext(
                role=session.role,
                instruction=content,
                node=context_node,
                allowed_files=allowed_files,
                tests=node_tests,
                short_term_memory=memory,
                accessible_context={
                    "project_map": overview,
                    "skill_ids": skill_ids,
                    "session_role": session.role,
                },
                tool_capabilities=capabilities,
            )
            async def read_project_map_for_role(
                arguments: dict,
                *,
                role: str,
            ) -> dict:
                """Read one bounded map view; tool arguments exit through the existing store queries."""
                RuntimeRolePolicy.require(role, "read_project_map")
                return store.read_map_layer(
                    layer=str(arguments.get("layer", "")),
                    mode=str(arguments.get("mode", "overview")),
                    node_id=arguments.get("node_id"),
                    wait_id=arguments.get("wait_id"),
                    parent_id=arguments.get("parent_id"),
                    query=arguments.get("query"),
                    cursor=arguments.get("cursor"),
                    limit=int(arguments.get("limit", 50)),
                    depth=int(arguments.get("depth", 1)),
                )

            async def read_project_map(arguments: dict) -> dict:
                return await read_project_map_for_role(
                    arguments,
                    role=session.role,
                )

            async def propose_semantic_annotation_for_role(
                arguments: dict,
                *,
                role: str,
            ) -> dict:
                RuntimeRolePolicy.require(role, "propose_semantic_annotation")
                mapping_seed = None
                if role == "mapping":
                    seed_id = arguments.get("seed_id")
                    if not seed_id:
                        raise ConflictError(
                            resource="map_blind_spot",
                            message="Mapping queries require an open blind spot seed",
                            error_code="blind_spot_seed_required",
                        )
                    mapping_seed = str(seed_id)
                return store.propose_semantic_annotation(
                    source_id=str(arguments.get("source_id", "")),
                    summary=str(arguments.get("summary", "")),
                    evidence=dict(arguments.get("evidence") or {}),
                    model=str(arguments.get("model", "agent")),
                    confidence=float(arguments.get("confidence", 0.0)),
                    file_hash=str(arguments.get("file_hash", "")),
                    risk=str(arguments.get("risk", "low")),
                    mapping_seed=mapping_seed,
                )

            async def propose_semantic_annotation(arguments: dict) -> dict:
                return await propose_semantic_annotation_for_role(
                    arguments,
                    role=session.role,
                )

            async def dispatch_child_agent(arguments: dict) -> dict:
                RuntimeRolePolicy.require(session.role, "dispatch_child_agent")
                requested_node_id = str(arguments.get("node_id", "")).strip()
                target_role = str(arguments["target_role"])
                if parent_handle is None:
                    raise RuntimeError("runtime_parent_required")
                child_node = store.get_node(requested_node_id)
                child_boundary_started = time.perf_counter()
                child_candidate_id: str | None = None
                child_boundary: _ChildExecutionBoundary | None = None
                if target_role == "executing":
                    try:
                        child_candidate_id = (
                            CandidateExecutionService.candidate_id_from_execution_spec(
                                child_node.get("execution_spec"),
                                expected_node_id=requested_node_id,
                            )
                        )
                        child_boundary = _prepare_child_execution_boundary(
                            store=store,
                            project_path=session.project_path,
                            run_id=f"dispatch-{turn_id}",
                            node=child_node,
                            candidate_id=child_candidate_id,
                            container_backends=self._container_backend_registry,
                        )
                    except Exception as exc:
                        error_code = _execution_spec_error_code(exc)
                        raise ConflictError(
                            resource="child_attempt",
                            message="Execution node has no valid materialized candidate",
                            error_code=error_code,
                            details={
                                "node_id": requested_node_id,
                                "reason": error_code,
                            },
                        ) from exc
                attempt = store.dispatch_child_agent(
                    requested_node_id,
                    target_role=target_role,
                    parent_turn_id=turn_id,
                    owner_session_id=session_id,
                    dispatch_parameters={
                        **dict(arguments),
                        "candidate_id": child_candidate_id,
                    },
                )
                attempt_id = str(attempt["attempt_id"])
                existing_run = child_attempt_runs.get(attempt_id)
                if existing_run is not None:
                    if existing_run.handle is None:
                        raise RuntimeError("child_runtime_handle_missing")
                    return {
                        **attempt,
                        "runtime_id": existing_run.handle.spec.runtime_id,
                    }

                generation = int(attempt["generation"])
                child_agent_id = f"child-{attempt_id}"
                child_tool_names = RuntimeRolePolicy.allowed_tool_names(
                    target_role
                )
                child_allowed_files: list[str] = []
                child_readonly_files: list[str] = []
                child_tests: list[str] = []
                child_test_backend: ContainerProjectTestBackend | None = None
                child_workspace_root = session.project_path
                child_module_id = str(
                    child_node.get("module_id") or child_node["id"]
                )
                child_boundary_fingerprint: str | None = None
                if target_role == "executing":
                    if child_boundary is None:
                        raise RuntimeError("child_execution_boundary_missing")
                    child_allowed_files = list(child_boundary.allowed_files)
                    child_readonly_files = list(child_boundary.readonly_files)
                    child_tests = list(child_boundary.tests)
                    child_test_backend = child_boundary.test_backend
                    child_workspace_root = str(
                        child_boundary.setup.workspace.project_dir
                    )
                    child_module_id = child_boundary.setup.module_id
                    child_boundary_fingerprint = (
                        child_boundary.setup.boundary_fingerprint
                    )
                    facade.info_event(
                        "candidate_execution_spec.reused",
                        "completed",
                        trace_id=runtime_trace_id,
                        project_id=session.project_id,
                        session_id=session_id,
                        agent_id=child_agent_id,
                        generation=generation,
                        duration_ms=max(
                            0,
                            int((time.perf_counter() - child_boundary_started) * 1000),
                        ),
                        detail={
                            "attempt_id": attempt_id,
                            "node_id": child_node["id"],
                            "candidate_id": child_candidate_id,
                            "boundary_fingerprint": child_boundary.setup.boundary_fingerprint,
                            "image_digest": child_boundary.setup.request.image_version,
                            "result": "reused",
                            "module_id": child_module_id,
                            "base_map_seq": child_boundary.base_map_seq,
                        },
                    )
                child_grant = self._authorization_service.derive(
                    parent_handle.grant,
                    identity=AgentIdentity(
                        principal_id=child_agent_id,
                        role=_agent_role_for_session(target_role),
                        project_id=session.project_id,
                        session_id=session_id,
                        run_id=session_id,
                        agent_id=child_agent_id,
                    ),
                    resource_scopes=_role_resource_scopes(
                        target_role,
                        project_id=session.project_id,
                        session_id=session_id,
                        allowed_files=child_allowed_files,
                        readonly_files=child_readonly_files,
                        candidate_id=child_candidate_id,
                    ),
                    tool_grants=tuple(
                        ToolGrant(name)
                        for name in child_tool_names
                    ),
                    skill_grants=(),
                    budget_grant=BudgetGrant(),
                    expires_at=None,
                )
                child_authorization_context = RuntimeAuthorizationContext(
                    authorization_service=self._authorization_service,
                    grant=child_grant,
                    project_id=session.project_id,
                    session_id=session_id,
                    agent_id=child_agent_id,
                    generation=generation,
                    candidate_tool_ids=frozenset(child_tool_names),
                    trace_id=runtime_trace_id,
                    turn_id=turn_id,
                    node_id=str(attempt["node_id"]),
                )
                child_capabilities = RuntimeRolePolicy.manifest(target_role)
                child_capabilities["sandbox"] = {
                    **dict(capabilities["sandbox"]),
                    "workspace_root": child_workspace_root,
                    "project_root": session.project_path,
                    "agent_id": child_agent_id,
                    "generation": generation,
                    "provider_invocation_id": attempt_id,
                    "provider_generation": generation,
                    "node_id": str(attempt["node_id"]),
                    "module_id": child_module_id,
                    "formal_workspace": child_candidate_id is None,
                    "allowed_files": child_allowed_files,
                    "readonly_files": child_readonly_files,
                    "node_tests": child_tests,
                    "network_allowed": False,
                    "candidate_id": child_candidate_id,
                    "boundary_fingerprint": child_boundary_fingerprint,
                }
                child_context = context.model_copy(
                    update={
                        "role": target_role,
                        "instruction": (
                            f"Complete plan node {attempt['node_id']} only as the "
                            f"{target_role} child role."
                        ),
                        "node": child_node,
                        "allowed_files": child_allowed_files,
                        "tests": child_tests,
                        "short_term_memory": [],
                        "accessible_context": {
                            "project_id": session.project_id,
                            "parent_turn_id": turn_id,
                            "attempt_id": attempt_id,
                        },
                        "tool_capabilities": child_capabilities,
                    }
                )
                child_runtime_handlers = dict(runtime_tool_handlers)

                async def child_read_project_map(
                    child_arguments: dict,
                ) -> dict:
                    return await read_project_map_for_role(
                        child_arguments,
                        role=target_role,
                    )

                child_runtime_handlers["read_project_map"] = child_read_project_map
                if target_role == "mapping":

                    async def child_propose_semantic_annotation(
                        child_arguments: dict,
                    ) -> dict:
                        return await propose_semantic_annotation_for_role(
                            child_arguments,
                            role=target_role,
                        )

                    child_runtime_handlers[
                        "propose_semantic_annotation"
                    ] = child_propose_semantic_annotation
                if target_role == "executing":

                    async def child_execute_plan_node(
                        child_arguments: dict,
                    ) -> dict:
                        return await execute_plan_node_for_role(
                            child_arguments,
                            role=target_role,
                            bound_execution_node=child_node,
                        )

                    child_runtime_handlers[
                        "execute_plan_node"
                    ] = child_execute_plan_node

                child_registry = AgentToolRegistry.from_context(
                    child_context,
                    runtime_handlers=child_runtime_handlers,
                    test_backend=child_test_backend,
                    authorization_context=child_authorization_context,
                )
                result_message_id = f"child-result-{attempt_id}"
                child_run = _ChildAttemptRun(
                    attempt_id=attempt_id,
                    node_id=str(attempt["node_id"]),
                    target_role=target_role,
                    generation=generation,
                    result_message_id=result_message_id,
                )
                child_attempt_runs[attempt_id] = child_run

                async def run_child(child_handle: RuntimeHandle) -> None:
                    status = "failed"
                    result: dict = {
                        "error_code": "child_provider_not_started",
                    }
                    try:
                        await runtime_host.transition(
                            child_handle,
                            RuntimeState.RUNNING,
                            reason="child_provider_starting",
                        )
                        _owner_status, owner_active = await owner_parent_fact()
                        claimed = store.mark_child_provider_started(
                            attempt_id,
                            owner_parent_active=owner_active,
                        )
                        if not claimed:
                            persisted_attempt = store.get_child_attempt(attempt_id)
                            status = str(persisted_attempt["status"])
                            result = {
                                "error_code": "child_provider_start_rejected",
                                "attempt_id": attempt_id,
                            }
                        else:
                            child_provider = self._provider_factory.create(
                                child_context,
                                tool_registry=child_registry,
                            )
                            facade.info_event(
                                "runtime_child.provider_generation",
                                "started",
                                trace_id=runtime_trace_id,
                                project_id=session.project_id,
                                session_id=session_id,
                                agent_id=child_agent_id,
                                generation=generation,
                                detail={
                                    "attempt_id": attempt_id,
                                    "target_role": target_role,
                                    "provider": child_provider.name,
                                },
                            )
                            proposal = await child_provider.generate(child_context)
                            drain_events = getattr(
                                child_provider,
                                "drain_conversation_events",
                                None,
                            )
                            conversation_events = (
                                ()
                                if not callable(drain_events)
                                else tuple(drain_events())
                            )
                            async with child_sessions() as history_db:
                                await ProjectTurnService.persist_agent_conversation_events(
                                    history_db,
                                    session_id=session_id,
                                    agent_id=child_agent_id,
                                    agent_generation=generation,
                                    attempt_id=attempt_id,
                                    final_content=str(proposal.summary),
                                    conversation_events=conversation_events,
                                    trace_id=runtime_trace_id,
                                    message_id=result_message_id,
                                    facade=facade,
                                )
                            status = str(proposal.terminal_status)
                            result = {
                                "proposal": proposal.model_dump(mode="json"),
                                "summary": str(proposal.summary),
                            }
                            facade.info_event(
                                "runtime_child.provider_generation",
                                "completed",
                                trace_id=runtime_trace_id,
                                project_id=session.project_id,
                                session_id=session_id,
                                agent_id=child_agent_id,
                                generation=generation,
                                detail={
                                    "attempt_id": attempt_id,
                                    "target_role": target_role,
                                    "provider": child_provider.name,
                                    "terminal_status": status,
                                },
                            )
                    except asyncio.CancelledError:
                        status = "cancelled"
                        result = {
                            "error_code": "child_cancelled",
                            "message": "Child runtime was cancelled",
                        }
                    except Exception as exc:
                        status = "failed"
                        api_error = getattr(exc, "api_error", None)
                        result = {
                            "error_code": str(
                                getattr(api_error, "code", type(exc).__name__)
                            ),
                            "message": str(exc),
                        }
                        error_detail = getattr(api_error, "details", None)
                        if error_detail:
                            result["detail"] = dict(error_detail)
                        facade.error_event(
                            "runtime_child.provider_generation",
                            "failed",
                            trace_id=runtime_trace_id,
                            project_id=session.project_id,
                            session_id=session_id,
                            agent_id=child_agent_id,
                            generation=generation,
                            error_code=str(result["error_code"]),
                            detail={
                                "attempt_id": attempt_id,
                                "target_role": target_role,
                            },
                        )
                    persisted_result = store.persist_child_result(
                        attempt_id,
                        result_message_id=result_message_id,
                        status=status,
                        result=result,
                    )
                    persisted_status = str(persisted_result["result_status"])
                    await runtime_host.transition(
                        child_handle,
                        {
                            "completed": RuntimeState.COMPLETED,
                            "blocked": RuntimeState.COMPLETED,
                            "failed": RuntimeState.FAILED,
                            "interrupted": RuntimeState.FAILED,
                            "cancelled": RuntimeState.CANCELLED,
                        }[persisted_status],
                        reason=f"child_provider_{persisted_status}",
                    )

                db.expire_all()
                current_turn = await ProjectTurnService.get_record(db, turn_id)
                if current_turn.turn_status != "waiting_child":
                    waiting = await ProjectTurnService.transition(
                        db,
                        turn_id,
                        "waiting_child",
                    )
                    self._publish_turn(waiting)

                try:
                    child = await runtime_host.create_runtime(
                        role=RuntimeRole.CHILD,
                        project_id=session.project_id,
                        agent_id=child_agent_id,
                        generation=generation,
                        grant=child_grant,
                        session_id=session_id,
                        parent=parent_handle,
                        tool_registry=child_registry,
                        task_factory=run_child,
                        authorization_context=child_authorization_context,
                    )
                except asyncio.CancelledError:
                    child_grant.revocation.revoke()
                    store.cancel_child_attempt(
                        attempt_id,
                        result_message_id=result_message_id,
                    )
                    raise
                except Exception as exc:
                    child_grant.revocation.revoke()
                    api_error = getattr(exc, "api_error", None)
                    failure_result = {
                        "error_code": str(
                            getattr(api_error, "code", type(exc).__name__)
                        ),
                        "message": str(exc),
                    }
                    error_detail = getattr(api_error, "details", None)
                    if error_detail:
                        failure_result["detail"] = dict(error_detail)
                    store.persist_child_result(
                        attempt_id,
                        result_message_id=result_message_id,
                        status="failed",
                        result=failure_result,
                    )
                    facade.error_event(
                        "runtime_child.setup",
                        "failed",
                        trace_id=runtime_trace_id,
                        project_id=session.project_id,
                        session_id=session_id,
                        agent_id=child_agent_id,
                        generation=generation,
                        error_code=str(failure_result["error_code"]),
                        detail={
                            "attempt_id": attempt_id,
                            "target_role": target_role,
                        },
                    )
                    return {**attempt, "runtime_id": None}
                child_run.handle = child
                child_handles.append(child)
                return {**attempt, "runtime_id": child.spec.runtime_id}

            async def finalize_child_attempt(
                child_run: _ChildAttemptRun,
                *,
                owner_parent_status: str,
            ) -> dict:
                async with child_run.finalization_lock:
                    handle = child_run.handle
                    task_failure: Exception | None = None
                    if handle is not None and handle.task is not None:
                        try:
                            await handle.task
                        except asyncio.CancelledError:
                            store.cancel_child_attempt(
                                child_run.attempt_id,
                                result_message_id=child_run.result_message_id,
                            )
                        except Exception as exc:
                            task_failure = exc
                    if task_failure is not None:
                        api_error = getattr(task_failure, "api_error", None)
                        failure_result = {
                            "error_code": str(
                                getattr(
                                    api_error,
                                    "code",
                                    type(task_failure).__name__,
                                )
                            ),
                            "message": str(task_failure),
                        }
                        error_detail = getattr(api_error, "details", None)
                        if error_detail:
                            failure_result["detail"] = dict(error_detail)
                        durable_result = store.persist_child_result(
                            child_run.attempt_id,
                            result_message_id=child_run.result_message_id,
                            status="failed",
                            result=failure_result,
                        )
                        facade.error_event(
                            "runtime_child.task",
                            "failed",
                            trace_id=runtime_trace_id,
                            project_id=session.project_id,
                            session_id=session_id,
                            agent_id=f"child-{child_run.attempt_id}",
                            generation=child_run.generation,
                            error_code=str(failure_result["error_code"]),
                            detail={
                                "attempt_id": child_run.attempt_id,
                                "target_role": child_run.target_role,
                            },
                        )
                    else:
                        durable_result = store.get_child_attempt_result(
                            child_run.attempt_id
                        )
                    result_mailbox = PersistentMailbox(
                        Path(session.project_path) / ".bridle" / "mail.db",
                        project_id=session.project_id,
                        consumer_id=f"child-result-{child_run.attempt_id}",
                        default_target=parent_address,
                        facade=facade,
                        trace_id=runtime_trace_id,
                    )

                    async def destroy_child() -> None:
                        if handle is not None:
                            await runtime_host.destroy(handle)

                    payload = {
                        "attempt_id": child_run.attempt_id,
                        "node_id": child_run.node_id,
                        "status": str(durable_result["result_status"]),
                        "target_role": child_run.target_role,
                        "owner_parent_status": owner_parent_status,
                        "result": dict(durable_result["result"]),
                    }
                    try:
                        delivered = False
                        for delivery_attempt in range(1, 4):
                            delivered = await runtime_coordinator.deliver_child_result(
                                attempt_id=child_run.attempt_id,
                                result_message_id=child_run.result_message_id,
                                source=AgentAddress(
                                    session.project_id,
                                    f"child-{child_run.attempt_id}",
                                    child_run.generation,
                                ),
                                target=parent_address,
                                payload=payload,
                                destroy_required=handle is not None,
                                apply_result=lambda _attempt_id, _payload: store.resolve_child_result(
                                    child_run.attempt_id,
                                    owner_parent_status=owner_parent_status,
                                ),
                                result_is_resolved=lambda _attempt_id: str(
                                    store.get_child_attempt_result(
                                        child_run.attempt_id
                                    )["node_resolution"]
                                )
                                != "pending",
                                destroy=destroy_child,
                                mailbox=result_mailbox,
                                trace_id=runtime_trace_id,
                            )
                            if delivered:
                                break
                            if delivery_attempt < 3:
                                await asyncio.sleep(0.01)
                        if not delivered:
                            raise RuntimeError("child_result_delivery_incomplete")
                    finally:
                        await result_mailbox.close()
                    child_run.finalized = True
                    return store.get_child_attempt_result(child_run.attempt_id)

            async def await_child_result(arguments: dict) -> dict:
                RuntimeRolePolicy.require(session.role, "await_child_result")
                attempt_id = str(arguments.get("attempt_id", "")).strip()
                durable_attempt = store.get_child_attempt(attempt_id)
                if (
                    str(durable_attempt["owner_session_id"]) != session_id
                    or str(durable_attempt["parent_turn_id"]) != turn_id
                ):
                    raise ConflictError(
                        resource="child_attempt",
                        message="Child attempt is owned by another Parent Turn",
                        error_code="child_attempt_owner_mismatch",
                        details={"attempt_id": attempt_id},
                    )
                child_run = child_attempt_runs.get(attempt_id)
                if child_run is None:
                    raise ConflictError(
                        resource="child_attempt",
                        message="Child attempt cannot be adopted by this process",
                        error_code="child_attempt_not_active",
                        details={"attempt_id": attempt_id},
                    )
                facade.info_event(
                    "runtime_child.await_result",
                    "started",
                    trace_id=runtime_trace_id,
                    project_id=session.project_id,
                    session_id=session_id,
                    detail={"attempt_id": attempt_id},
                )
                owner_parent_status, _owner_active = await owner_parent_fact()
                result = await finalize_child_attempt(
                    child_run,
                    owner_parent_status=owner_parent_status,
                )
                child_run.awaited = True
                if all(run.finalized for run in child_attempt_runs.values()):
                    db.expire_all()
                    current = await ProjectTurnService.get_record(db, turn_id)
                    if current.turn_status == "waiting_child":
                        resumed = await ProjectTurnService.transition(
                            db,
                            turn_id,
                            "running",
                        )
                        self._publish_turn(resumed)
                facade.info_event(
                    "runtime_child.await_result",
                    "completed",
                    trace_id=runtime_trace_id,
                    project_id=session.project_id,
                    session_id=session_id,
                    detail={
                        "attempt_id": attempt_id,
                        "node_resolution": result["node_resolution"],
                    },
                )
                return {
                    "attempt_id": attempt_id,
                    "generation": int(durable_attempt["generation"]),
                    "status": str(result["result_status"]),
                    "result": dict(result["result"]),
                    "node_resolution": str(result["node_resolution"]),
                }

            async def patch_plan_nodes(arguments: dict) -> dict:
                """Apply a local plan patch; tool arguments exit only through PlanService.patch_current."""
                RuntimeRolePolicy.require(session.role, "patch_plan_nodes")
                patch = PlanPatchSchema.model_validate(arguments)
                return await PlanService.patch_current(db, session.project_id, patch)

            async def execute_plan_node_for_role(
                arguments: dict,
                *,
                role: str,
                bound_execution_node: dict | None,
            ) -> dict:
                """Create/reuse the fixed node's durable wait and return without awaiting work."""
                RuntimeRolePolicy.require(role, "execute_plan_node")
                requested_id = str(arguments.get("node_id", "")).strip()
                if not requested_id:
                    raise ValueError("node_id is required")
                if (
                    bound_execution_node is None
                    or requested_id != bound_execution_node["id"]
                ):
                    raise ConflictError(
                        resource="plan_node",
                        message="Cannot switch execution nodes during an active turn",
                        error_code="execution_node_switch_forbidden",
                    )
                return store.create_node_execution(
                    node_id=requested_id,
                    owner_address=parent_address.to_uri(),
                )

            async def execute_plan_node(arguments: dict) -> dict:
                return await execute_plan_node_for_role(
                    arguments,
                    role=session.role,
                    bound_execution_node=execution_node,
                )

            runtime_tool_handlers = {
                "read_project_map": read_project_map,
                "propose_semantic_annotation": propose_semantic_annotation,
                "dispatch_child_agent": dispatch_child_agent,
                "await_child_result": await_child_result,
                "patch_plan_nodes": patch_plan_nodes,
                "execute_plan_node": execute_plan_node,
            }
            parent_ready = asyncio.Event()
            provider_names: list[str] = []
            turn_registry: AgentToolRegistry | None = None
            terminal_status = "completed"
            turn_conversation_events: list[dict[str, Any]] = []

            async def generate_reply(provider_content: str) -> str:
                nonlocal terminal_status, turn_conversation_events
                await parent_ready.wait()
                if turn_registry is None:
                    raise RuntimeError("runtime_turn_registry_required")
                provider_context = context.model_copy(
                    update={"instruction": provider_content}
                )
                provider = self._provider_factory.create(
                    provider_context,
                    tool_registry=turn_registry,
                )
                provider_names.append(provider.name)
                if execution_attempt_id is not None:
                    store.mark_child_provider_started(
                        execution_attempt_id,
                        owner_parent_active=True,
                    )
                provider_started = await ProjectTurnService.mark_provider_started(
                    db,
                    turn_id,
                )
                self._publish_turn(provider_started)
                # Service refreshes open a new read transaction after the durable
                # provider-start barrier. Release it before awaiting a provider so
                # the independently-owned result session never shares that scope.
                await db.rollback()
                proposal = await provider.generate(provider_context)
                drain_events = getattr(provider, "drain_conversation_events", None)
                turn_conversation_events = (
                    list(drain_events())
                    if callable(drain_events)
                    else []
                )
                facade.info_event(
                    "turn.conversation_events_collected",
                    "completed",
                    trace_id=runtime_trace_id,
                    session_id=session_id,
                    detail={
                        "provider": provider.name,
                        "event_count": len(turn_conversation_events),
                    },
                )
                terminal_status = proposal.terminal_status
                facade.info_event(
                    "agent_terminal_decision",
                    "completed",
                    trace_id=runtime_trace_id,
                    session_id=session_id,
                    detail={
                        "terminal_status": proposal.terminal_status,
                        "reason": proposal.reason,
                        "provider": provider.name,
                    },
                )
                if proposal.terminal_status == "blocked":
                    return f"[blocked] {proposal.reason}"
                return proposal.summary

            async with self._parent_runtime_lock:
                parent_handle, parent_worker = await self._ensure_parent_runtime(
                    runtime_host,
                    runtime_coordinator,
                    project_path=session.project_path,
                    project_id=session.project_id,
                    session_id=session_id,
                    generation=parent_generation,
                    authorization_service=self._authorization_service,
                    agent_context=context,
                    runtime_handlers=runtime_tool_handlers,
                    test_backend=container_test_backend,
                    store=store,
                    trace_id=runtime_trace_id,
                    turn_id=input_message.id,
                )
            turn_tool_names = RuntimeRolePolicy.allowed_tool_names(
                session.role
            )
            turn_grant = self._authorization_service.derive(
                parent_handle.grant,
                identity=AgentIdentity(
                    principal_id=f"session:{session_id}:turn:{input_message.id}",
                    role=_agent_role_for_session(session.role),
                    project_id=session.project_id,
                    session_id=session_id,
                    run_id=session_id,
                    agent_id=f"session-{session_id}",
                ),
                resource_scopes=_role_resource_scopes(
                    session.role,
                    project_id=session.project_id,
                    session_id=session_id,
                    allowed_files=allowed_files,
                    readonly_files=readonly_files,
                    candidate_id=candidate_id,
                ),
                tool_grants=tuple(
                    ToolGrant(name)
                    for name in turn_tool_names
                ),
                skill_grants=(),
                budget_grant=BudgetGrant(),
                expires_at=None,
            )
            turn_error: BaseException | None = None
            child_cleanup_error: BaseException | None = None
            prepared_result: PreparedInputResult | None = None
            try:
                turn_authorization_context = RuntimeAuthorizationContext(
                    authorization_service=self._authorization_service,
                    grant=turn_grant,
                    project_id=session.project_id,
                    session_id=session_id,
                    agent_id=f"session-{session_id}",
                    generation=parent_generation,
                    candidate_tool_ids=frozenset(turn_tool_names),
                    trace_id=runtime_trace_id,
                    turn_id=input_message.id,
                    node_id=context_node["id"],
                )
                turn_registry = AgentToolRegistry.from_context(
                    context,
                    runtime_handlers=runtime_tool_handlers,
                    test_backend=container_test_backend,
                    authorization_context=turn_authorization_context,
                )
                parent_ready.set()
                parent_result = await parent_worker.submit(
                    sequence_no=sequence_no,
                    message_id=input_message.id,
                    provider=generate_reply,
                    defer_result=True,
                    trace_id=runtime_trace_id,
                )
                if not isinstance(parent_result, PreparedInputResult):
                    raise RuntimeError("runtime_turn_prepared_result_required")
                if (
                    parent_result.message_id != turn_id
                    or parent_result.session_id != session_id
                ):
                    raise RuntimeError("runtime_turn_result_identity_mismatch")
                prepared_result = parent_result
            except BaseException as exc:
                turn_error = exc
            finally:
                turn_revoked = turn_grant.revocation.revoke()
                facade.info_event(
                    "runtime.turn_grant_revoked",
                    "completed",
                    trace_id=runtime_trace_id,
                    session_id=session_id,
                    detail={
                        "grant_id": turn_grant.grant_id,
                        "changed": turn_revoked,
                    },
                )
                if turn_registry is None:
                    parent_ready.set()
                    try:
                        await parent_worker.submit(
                            sequence_no=sequence_no,
                            message_id=input_message.id,
                            provider=generate_reply,
                            defer_result=True,
                            trace_id=runtime_trace_id,
                        )
                    except BaseException as exc:
                        facade.warn_event(
                            "runtime.turn_setup_input_settled",
                            "completed",
                            trace_id=runtime_trace_id,
                            session_id=session_id,
                            error_code=type(exc).__name__,
                            detail={"grant_id": turn_grant.grant_id},
                        )
                for child_run in child_attempt_runs.values():
                    if child_run.finalized or child_run.awaited:
                        continue
                    try:
                        store.cancel_child_attempt(
                            child_run.attempt_id,
                            result_message_id=child_run.result_message_id,
                        )
                        child_handle = child_run.handle
                        if (
                            child_handle is not None
                            and child_handle.task is not None
                            and not child_handle.task.done()
                        ):
                            child_handle.task.cancel()
                        await finalize_child_attempt(
                            child_run,
                            owner_parent_status="cancelled",
                        )
                    except BaseException as exc:
                        if child_cleanup_error is None:
                            child_cleanup_error = exc
                        facade.error_event(
                            "runtime.child_cleanup",
                            "failed",
                            trace_id=runtime_trace_id,
                            session_id=session_id,
                            error_code=type(exc).__name__,
                            detail={
                                "attempt_id": child_run.attempt_id,
                                "runtime_id": (
                                    None
                                    if child_run.handle is None
                                    else child_run.handle.spec.runtime_id
                                ),
                                "phase": "finalize",
                            },
                        )
                    else:
                        facade.info_event(
                            "runtime.child_cleanup",
                            "completed",
                            trace_id=runtime_trace_id,
                            session_id=session_id,
                            detail={
                                "attempt_id": child_run.attempt_id,
                                "runtime_id": (
                                    None
                                    if child_run.handle is None
                                    else child_run.handle.spec.runtime_id
                                ),
                            },
                        )
            if child_handles and turn_error is None and child_cleanup_error is None:
                db.expire_all()
                current_turn = await ProjectTurnService.get_record(
                    db,
                    turn_id,
                )
                if current_turn.turn_status == "waiting_child":
                    resumed = await ProjectTurnService.transition(
                        db,
                        turn_id,
                        "running",
                    )
                    self._publish_turn(resumed)
            if turn_error is not None:
                raise turn_error
            if child_cleanup_error is not None:
                raise child_cleanup_error
            if (
                candidate_setup is not None
                and execution_node is not None
                and terminal_status == "completed"
            ):
                workflow = ModificationWorkflow(store)
                current = workflow.current(execution_node["id"])
                if (
                    current is not None
                    and current["state"] == ModificationState.IMPLEMENTING.value
                ):
                    submitted = workflow.apply(
                        execution_node["id"],
                        event=ModificationEvent.SUBMITTED,
                        event_id=f"candidate:{candidate_setup.candidate_id}:submitted",
                        expected_revision=int(current["revision"]),
                        payload={"candidate_id": candidate_setup.candidate_id},
                    )
                    verification_loop = await self._ensure_verification_loop(
                        store=store,
                        project_id=session.project_id,
                    )
                    verification_loop.wake.set()
                    facade.info_event(
                        "candidate_submitted",
                        "completed",
                        session_id=session_id,
                        detail={
                            "project_id": session.project_id,
                            "node_id": execution_node["id"],
                            "candidate_id": candidate_setup.candidate_id,
                            "revision": submitted["revision"],
                        },
                    )
                else:
                    facade.info_event(
                        "candidate_submission_skipped",
                        "skipped",
                        session_id=session_id,
                        error_code="candidate_workflow_not_implementing",
                        detail={
                            "project_id": session.project_id,
                            "node_id": execution_node["id"],
                            "candidate_id": candidate_setup.candidate_id,
                            "workflow_state": (
                                None if current is None else current["state"]
                            ),
                        },
                    )
            elif candidate_setup is not None and execution_node is not None:
                facade.info_event(
                    "candidate_submission_skipped",
                    "skipped",
                    session_id=session_id,
                    error_code="candidate_terminal_not_completed",
                    detail={
                        "project_id": session.project_id,
                        "node_id": execution_node["id"],
                        "candidate_id": candidate_setup.candidate_id,
                        "terminal_status": terminal_status,
                    },
                )
            if prepared_result is None:
                raise RuntimeError("runtime_turn_prepared_result_missing")
            assistant, completed_turn = await ProjectTurnService.persist_terminal_result(
                db,
                turn_id,
                content=prepared_result.content,
                target_status=terminal_status,
                conversation_events=turn_conversation_events,
            )
            self._publish_turn(completed_turn)
            if execution_attempt_id is not None:
                store.persist_child_result(
                    execution_attempt_id,
                    result_message_id=f"turn:{turn_id}",
                    status=terminal_status,
                    result={
                        "candidate_id": candidate_id,
                        "terminal_status": terminal_status,
                        "turn_id": turn_id,
                    },
                )
            facade.info_event(
                "runtime_parent.input_handled",
                "completed",
                trace_id=runtime_trace_id,
                message_id=turn_id,
                project_id=session.project_id,
                agent_id=parent_worker.address.agent_id,
                generation=parent_worker.address.generation,
                session_id=session_id,
                detail={"attempt": completed_turn.attempt},
            )
            try:
                await self._memory_manager().record_persisted_message(
                    db,
                    session_id,
                    message=assistant,
                )
            except Exception as exc:
                facade.warn_event(
                    "turn.memory_record",
                    "degraded",
                    trace_id=runtime_trace_id,
                    message_id=turn_id,
                    project_id=session.project_id,
                    session_id=session_id,
                    error_code=type(exc).__name__,
                    detail={"reason": "terminal_result_already_committed"},
                )
            facade.info_event(
                "project_agent_turn",
                "completed",
                trace_id=runtime_trace_id,
                session_id=session_id,
                duration_ms=int((time.monotonic() - started) * 1000),
                detail={
                    "project_id": session.project_id,
                    "role": session.role,
                    "memory_count": len(memory),
                    "root_count": len(overview["roots"]),
                    "skill_count": len(skill_ids),
                    "provider": provider_names[-1],
                },
            )
            return assistant, terminal_status
        except Exception as exc:
            if execution_attempt_id is not None:
                try:
                    store.persist_child_result(
                        execution_attempt_id,
                        result_message_id=f"turn:{turn_id}",
                        status="failed",
                        result={
                            "error_code": type(exc).__name__,
                            "turn_id": turn_id,
                        },
                    )
                except Exception as result_exc:
                    facade.error_event(
                        "runtime_execution.attempt_finalize",
                        "failed",
                        trace_id=runtime_trace_id,
                        session_id=session_id,
                        error_code=type(result_exc).__name__,
                        detail={"attempt_id": execution_attempt_id},
                    )
            facade.info_event(
                "project_agent_turn",
                "failed",
                trace_id=runtime_trace_id,
                session_id=session_id,
                duration_ms=int((time.monotonic() - started) * 1000),
                error_code=type(exc).__name__,
                detail={"project_id": session.project_id, "role": session.role},
            )
            raise

