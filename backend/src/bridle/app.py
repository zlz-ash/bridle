"""FastAPI application composition root."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import Counter
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from bridle import __version__
from bridle.api.errors import BridleError
from bridle.events.bus import EventBus
from bridle.features.project_map.controller import router as project_map_router
from bridle.features.projects.controller import router as projects_router
from bridle.features.sessions.controller import router as project_sessions_router
from bridle.features.system.events_controller import router as events_router
from bridle.features.system.health_controller import router as health_router
from bridle.features.workspace.files_controller import router as workspace_files_router
from bridle.observability.context import (
    cleared_log_context_scope,
    log_context_scope,
)

logger = logging.getLogger("bridle")
_OBSERVABILITY_EXPORT_INTERVAL_SECONDS = 5.0


def create_app() -> FastAPI:
    """Create one fully isolated application from explicit environment inputs."""
    from bridle.agent.container.container_service import (
        ContainerBackendRegistry,
        create_production_container_backend,
    )
    from bridle.agent.providers.agent_provider import AgentProviderFactory
    from bridle.agent.providers.errors import UpstreamProviderError
    from bridle.agent.runtime.gateway import AgentGateway
    from bridle.agent.runtime.host import AgentRuntimeHost
    from bridle.agent.runtime.persistent_mailbox import PersistentMailbox
    from bridle.agent.runtime.project_map_agent import ProjectRuntimeShutdownError
    from bridle.agent.runtime.project_registry import (
        ProjectRuntimeRegistry,
        ProjectRuntimeStopAllResult,
        ProjectRuntimeStopFailure,
    )
    from bridle.agent.runtime.role_policy import RuntimeRolePolicy
    from bridle.agent.runtime.schemas import AgentContext
    from bridle.agent.runtime.session_runtime_lifecycle import RuntimeSessionLifecycle
    from bridle.agent.tools.registry import AgentToolRegistry
    from bridle.config import WorkspaceConfig
    from bridle.database import create_database_resources
    from bridle.features.project_map.semantic_context_service import (
        SemanticContextBatch,
        SemanticContextService,
        TokenBudget,
    )
    from bridle.features.project_map.store import ProjectPlanStore
    from bridle.features.projects.scan_jobs import MapScanJobCoordinator
    from bridle.logging.facade import get_logging_facade
    from bridle.observability.config import ObservabilityConfig
    from bridle.observability.facade import ObservabilityFacade

    workspace = os.environ.get("BRIDLE_WORKSPACE", "").strip()
    if not workspace:
        raise RuntimeError("workspace_configuration_required")

    app_instance_id = uuid4().hex
    workspace_config = WorkspaceConfig(workspace)
    with log_context_scope(app_instance_id=app_instance_id):
        agent_provider_factory = AgentProviderFactory.bind_environment(
            http_client_builder=lambda proxy: httpx.AsyncClient(
                proxy=proxy,
                trust_env=False,
            )
        )
    provider_http_client = agent_provider_factory.http_client

    database_resources = create_database_resources(workspace_config)
    observability_config = ObservabilityConfig.from_env()
    if not observability_config.outbox_path.is_absolute():
        observability_config = replace(
            observability_config,
            outbox_path=(
                workspace_config.workspace / observability_config.outbox_path
            ),
        )
    observability = ObservabilityFacade(observability_config)
    runtime_host = AgentRuntimeHost(database_resources.session_factory)
    project_runtime_registry = ProjectRuntimeRegistry(runtime_host=runtime_host)
    container_backend_registry = ContainerBackendRegistry(
        owner_namespace=app_instance_id,
        backend_factory=create_production_container_backend,
    )
    event_bus = EventBus()
    with log_context_scope(app_instance_id=app_instance_id):
        agent_gateway = AgentGateway(
            project_runtime_registry,
            container_backend_registry=container_backend_registry,
            provider_factory=agent_provider_factory,
            event_bus=event_bus,
            observability=observability,
        )

    project_paths: dict[str, Path] = {}
    startup_mailboxes: dict[str, PersistentMailbox] = {}

    def mailbox_for_project(project_id: str) -> PersistentMailbox:
        current = startup_mailboxes.get(project_id)
        if current is not None:
            return current
        project_root = project_paths[project_id]
        if not project_root.is_dir():
            raise FileNotFoundError("project_path_unavailable")
        current = PersistentMailbox(
            project_root / ".bridle" / "mail.db",
            project_id=project_id,
            consumer_id=f"startup-recovery:{app_instance_id}",
        )
        startup_mailboxes[project_id] = current
        return current

    runtime_lifecycle = RuntimeSessionLifecycle(database_resources.session_factory)

    async def run_scan_mapping(project_root: Path, project_id: str) -> None:
        facade = get_logging_facade()
        store = ProjectPlanStore(project_root, project_id=project_id, facade=facade)
        correlation_id = f"map-scan:{project_id}:{uuid4().hex}"
        latest_job = store.latest_map_scan_job()
        job_id = str(latest_job["job_id"]) if latest_job is not None else correlation_id
        capabilities = RuntimeRolePolicy.manifest("mapping")
        capabilities["sandbox"] = {
            "run_id": f"map-scan:{project_id}",
            "node_id": "project-map-scan",
            "module_id": "project-map",
            "workspace_root": str(project_root),
            "project_root": str(project_root),
            "project_id": project_id,
            "agent_id": "project-map-scan",
            "generation": 1,
            "provider_invocation_id": f"map-scan:{project_id}",
            "provider_generation": 1,
            "formal_workspace": True,
            "allowed_files": [],
            "readonly_files": [],
            "node_tests": [],
            "network_allowed": False,
            "candidate_id": None,
            "boundary_fingerprint": None,
        }
        instruction = (
            "Merge the complete immutable indexed fact batch into understandable semantic modules. "
            "Every entity ID in semantic_batch.entity_ids must appear exactly once in module_groups. "
            "Use only indexed facts as truth. This workflow exists only to generate the project map, "
            "not to inspect code quality or find issues. Classify every supplied blind spot exactly "
            "once: resolve it with an evidence-grounded inference, mark it not_map_relevant when it "
            "does not affect the map, or mark it needs_human only when a map-relevant ambiguity remains "
            "after examining the minimum relevant code. Ordinary dependencies and possible code defects "
            "must not become human review items. For reduce batches, merge and deduplicate child proposals "
            "without dropping an entity or blind-spot classification. Do not edit source files or invent "
            "ungrounded relationships."
        )
        node = {
            "id": "project-map-scan",
            "title": "Project semantic map analysis",
            "goal": "Merge every indexed fact into a complete readable semantic map.",
            "node_type": "project_map_scan",
            "depends_on": [],
        }
        base_accessible_context = {
            "project_map": store.overview(),
        }

        try:
            model_context_tokens = int(os.environ.get("BRIDLE_AGENT_CONTEXT_TOKENS", "32768"))
        except ValueError as exc:
            raise RuntimeError("agent_context_tokens_invalid") from exc
        if model_context_tokens < 2048:
            raise RuntimeError("agent_context_tokens_too_small")
        output_reserve_tokens = max(512, min(8192, model_context_tokens // 4))
        safety_margin_tokens = max(256, min(2048, model_context_tokens // 16))
        fixed_payload = {
            "instruction": instruction,
            "node": node,
            "accessible_context": base_accessible_context,
            "tool_capabilities": capabilities,
        }
        fixed_prompt_tokens = max(
            1,
            (len(json.dumps(fixed_payload, ensure_ascii=False).encode("utf-8")) + 2) // 3,
        )
        budget = TokenBudget(
            model_context_tokens=model_context_tokens,
            fixed_prompt_tokens=fixed_prompt_tokens,
            output_reserve_tokens=output_reserve_tokens,
            safety_margin_tokens=safety_margin_tokens,
        )

        def semantic_event(payload: dict[str, object]) -> None:
            detail = dict(payload)
            action = str(detail.pop("event", "semantic_context"))
            status = str(detail.pop("map_status", "progress"))
            facade.info_event(
                action,
                status,
                project_id=project_id,
                detail=detail,
            )

        semantic_context = SemanticContextService(event_sink=semantic_event)
        facade.info_event(
            "project_map_ai_analysis",
            "started",
            project_id=project_id,
            detail={
                "correlation_id": correlation_id,
                "job_id": job_id,
                "model_context_tokens": model_context_tokens,
                "fixed_prompt_tokens": fixed_prompt_tokens,
                "output_reserve_tokens": output_reserve_tokens,
                "safety_margin_tokens": safety_margin_tokens,
            },
        )
        try:
            plan = semantic_context.plan_facts(
                store,
                budget,
                correlation_id=correlation_id,
                job_id=job_id,
            )
        except Exception as exc:
            facade.error_event(
                "project_map_ai_analysis",
                "failed",
                project_id=project_id,
                error_code=type(exc).__name__,
                detail={
                    "correlation_id": correlation_id,
                    "job_id": job_id,
                    "provider": "unknown",
                    "call_count": 0,
                    "failure_stage": "context_planning",
                },
            )
            raise

        async def read_project_map(arguments: dict) -> dict:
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

        async def propose_semantic_annotation(arguments: dict) -> dict:
            del arguments
            return {
                "status": "deferred",
                "instruction": "Return the inference in the current mapping proposal for atomic persistence.",
            }

        call_count = 0
        provider_name = "unknown"

        def compact_proposal(proposal: object) -> dict[str, object]:
            dumped = proposal.model_dump(mode="json")
            return {
                "module_groups": list(dumped.get("module_groups") or []),
                "inferences": list(dumped.get("inferences") or []),
                "blind_spot_decisions": list(dumped.get("blind_spot_decisions") or []),
            }

        def classified_blind_spot_ids(summary: dict[str, object]) -> list[str]:
            inference_ids = [
                str(dict(item)["blind_spot_id"])
                for item in list(summary.get("inferences") or [])
                if dict(item).get("blind_spot_id")
            ]
            decision_ids = [
                str(dict(item)["blind_spot_id"])
                for item in list(summary.get("blind_spot_decisions") or [])
            ]
            return [*inference_ids, *decision_ids]

        def validate_blind_spot_coverage(
            *, expected_ids: list[str], summary: dict[str, object]
        ) -> None:
            expected = set(str(item) for item in expected_ids)
            classified = classified_blind_spot_ids(summary)
            counts = Counter(classified)
            missing = expected - set(counts)
            duplicates = {item for item, count in counts.items() if count > 1}
            unexpected = set(counts) - expected
            if missing or duplicates or unexpected:
                detail = {
                    "missing_ids": sorted(missing),
                    "duplicate_ids": sorted(duplicates),
                    "unexpected_ids": sorted(unexpected),
                }
                raise ValueError(
                    "semantic blind spot classification coverage mismatch: "
                    f"{json.dumps(detail)}"
                )

        def assemble_proposals(outputs: list[dict[str, object]]) -> dict[str, object]:
            groups_by_id: dict[str, dict[str, object]] = {}
            inference_by_key: dict[tuple[str, str], dict[str, object]] = {}
            decision_by_spot: dict[str, dict[str, object]] = {}
            for output in outputs:
                summary = dict(output.get("summary") or {})
                for raw_group in list(summary.get("module_groups") or []):
                    group = dict(raw_group)
                    module_id = str(group["module_id"])
                    current_group = groups_by_id.get(module_id)
                    if current_group is None:
                        groups_by_id[module_id] = {
                            **group,
                            "member_ids": list(dict.fromkeys(group["member_ids"])),
                            "evidence_entity_ids": list(
                                dict.fromkeys(group["evidence_entity_ids"])
                            ),
                        }
                        continue
                    current_group["member_ids"] = list(
                        dict.fromkeys(
                            [
                                *list(current_group["member_ids"]),
                                *list(group["member_ids"]),
                            ]
                        )
                    )
                    current_group["evidence_entity_ids"] = list(
                        dict.fromkeys(
                            [
                                *list(current_group["evidence_entity_ids"]),
                                *list(group["evidence_entity_ids"]),
                            ]
                        )
                    )
                    if float(group["confidence"]) > float(current_group["confidence"]):
                        current_group["name"] = group["name"]
                        current_group["confidence"] = group["confidence"]
                for raw_inference in list(summary.get("inferences") or []):
                    inference = dict(raw_inference)
                    blind_spot_id = inference.get("blind_spot_id")
                    key = (
                        ("blind_spot", str(blind_spot_id))
                        if blind_spot_id
                        else (str(inference["source_id"]), str(inference["summary"]))
                    )
                    previous = inference_by_key.get(key)
                    if previous is None or float(inference["confidence"]) > float(
                        previous["confidence"]
                    ):
                        inference_by_key[key] = inference
                for raw_decision in list(summary.get("blind_spot_decisions") or []):
                    decision = dict(raw_decision)
                    spot_id = str(decision["blind_spot_id"])
                    previous = decision_by_spot.get(spot_id)
                    if previous is not None and str(previous["disposition"]) != str(
                        decision["disposition"]
                    ):
                        raise ValueError(
                            f"conflicting semantic blind spot decisions: {spot_id}"
                        )
                    if previous is None or float(decision["confidence"]) > float(
                        previous["confidence"]
                    ):
                        decision_by_spot[spot_id] = decision
            return {
                "module_groups": [groups_by_id[key] for key in sorted(groups_by_id)],
                "inferences": [inference_by_key[key] for key in sorted(inference_by_key)],
                "blind_spot_decisions": [
                    decision_by_spot[key] for key in sorted(decision_by_spot)
                ],
            }

        async def generate_batch(batch: SemanticContextBatch, *, stage: str):
            nonlocal call_count, provider_name
            if batch.stage != stage:
                raise RuntimeError("semantic_batch_stage_mismatch")
            context = AgentContext(
                role="mapping",
                instruction=instruction,
                node=node,
                accessible_context={
                    **base_accessible_context,
                    "semantic_batch": batch.semantic_batch_payload(
                        available_tokens=plan.available_tokens
                    ),
                },
                tool_capabilities=capabilities,
            )
            registry = AgentToolRegistry.from_context(
                context,
                runtime_handlers={
                    "read_project_map": read_project_map,
                    "propose_semantic_annotation": propose_semantic_annotation,
                },
            )
            provider = app.state.agent_provider_factory.create(context, tool_registry=registry)
            provider_name = provider.name
            call_count += 1
            facade.info_event(
                "project_map_ai_batch",
                "started",
                project_id=project_id,
                detail={
                    "correlation_id": correlation_id,
                    "job_id": job_id,
                    "provider": provider.name,
                    "stage": stage,
                    "batch_id": batch.batch_id,
                    "parent_batch_id": batch.parent_batch_id,
                    "depth": batch.depth,
                    "entity_count": len(batch.entity_ids),
                    "payload_token": batch.payload_token_count,
                    "available_token": plan.available_tokens,
                },
            )
            proposal = await provider.generate(context)
            if proposal.terminal_status == "blocked":
                raise RuntimeError("ai_mapping_blocked")
            dumped = proposal.model_dump(mode="json")
            semantic_context.validate_coverage(
                expected_entity_ids=batch.entity_ids,
                assignments=list(dumped.get("module_groups") or []),
            )
            if stage == "facts":
                expected_blind_spot_ids = [
                    str(spot["id"])
                    for spot in list(batch.payload.get("blind_spots") or [])
                ]
            else:
                expected_blind_spot_ids = [
                    spot_id
                    for item in list(batch.payload.get("items") or [])
                    for spot_id in classified_blind_spot_ids(
                        dict(dict(item).get("summary") or {})
                    )
                ]
            validate_blind_spot_coverage(
                expected_ids=expected_blind_spot_ids,
                summary=dumped,
            )
            facade.info_event(
                "project_map_ai_batch",
                "completed",
                project_id=project_id,
                detail={
                    "correlation_id": correlation_id,
                    "job_id": job_id,
                    "provider": provider.name,
                    "stage": stage,
                    "batch_id": batch.batch_id,
                    "entity_count": len(batch.entity_ids),
                    "terminal_status": proposal.terminal_status,
                },
            )
            return proposal

        facade.info_event(
            "project_map_ai_analysis",
            "planned",
            project_id=project_id,
            detail={
                "correlation_id": correlation_id,
                "job_id": job_id,
                "entity_count": len(plan.covered_entity_ids),
                "relation_count": plan.relation_count,
                "blind_spot_count": len(plan.covered_blind_spot_ids),
                "leaf_batch_count": len(plan.leaf_batches),
                "model_context_tokens": model_context_tokens,
                "fixed_prompt_tokens": fixed_prompt_tokens,
                "output_reserve_tokens": output_reserve_tokens,
                "safety_margin_tokens": safety_margin_tokens,
                "available_tokens": plan.available_tokens,
            },
        )
        try:
            if not plan.covered_entity_ids:
                final_proposal = {
                    "role": "mapping",
                    "terminal_status": "completed",
                    "reason": "",
                    "summary": "No indexed entities required AI merging.",
                    "module_groups": [],
                    "inferences": [],
                    "blind_spot_decisions": [],
                }
            else:
                current: list[dict[str, object]] = []
                final_model_proposal = None
                for batch in plan.leaf_batches:
                    proposal = await generate_batch(batch, stage="facts")
                    current.append(
                        {
                            "batch_id": batch.batch_id,
                            "entity_ids": list(batch.entity_ids),
                            "summary": compact_proposal(proposal),
                        }
                    )
                    final_model_proposal = proposal

                reduce_depth = 0
                while len(current) > 1:
                    reduction = semantic_context.plan_reduction(
                        current,
                        budget,
                        correlation_id=correlation_id,
                        job_id=job_id,
                    )
                    reduce_batches = list(reduction.levels[0])
                    next_level: list[dict[str, object]] = []
                    for batch in reduce_batches:
                        proposal = await generate_batch(batch, stage="reduce")
                        next_level.append(
                            {
                                "batch_id": batch.batch_id,
                                "entity_ids": list(batch.entity_ids),
                                "summary": compact_proposal(proposal),
                            }
                        )
                        final_model_proposal = proposal
                    if len(next_level) >= len(current):
                        assembled = assemble_proposals(next_level)
                        assembled_ids = sorted(
                            {
                                str(entity_id)
                                for item in next_level
                                for entity_id in list(item["entity_ids"])
                            }
                        )
                        semantic_context.validate_coverage(
                            expected_entity_ids=assembled_ids,
                            assignments=list(assembled["module_groups"]),
                        )
                        validate_blind_spot_coverage(
                            expected_ids=[
                                spot_id
                                for item in next_level
                                for spot_id in classified_blind_spot_ids(
                                    dict(item["summary"])
                                )
                            ],
                            summary=assembled,
                        )
                        facade.info_event(
                            "semantic_context.reduce",
                            "assembled",
                            project_id=project_id,
                            detail={
                                "correlation_id": correlation_id,
                                "job_id": job_id,
                                "depth": reduce_depth,
                                "child_count": len(next_level),
                                "entity_count": len(assembled_ids),
                                "reason": "minimal_coverage_payload_exceeds_available_tokens",
                            },
                        )
                        current = [
                            {
                                "batch_id": f"semantic-assembled-{reduce_depth}",
                                "entity_ids": assembled_ids,
                                "summary": assembled,
                            }
                        ]
                        break
                    current = next_level
                    reduce_depth += 1
                if final_model_proposal is None:
                    raise RuntimeError("ai_mapping_missing_proposal")
                final_proposal = current[0]["summary"]

            semantic_context.validate_coverage(
                expected_entity_ids=plan.covered_entity_ids,
                assignments=list(final_proposal.get("module_groups") or []),
            )
            validate_blind_spot_coverage(
                expected_ids=list(plan.covered_blind_spot_ids),
                summary=dict(final_proposal),
            )
            persisted = store.apply_ai_semantic_map(
                final_proposal,
                expected_entity_ids=list(plan.covered_entity_ids),
                expected_blind_spot_owners=dict(plan.blind_spot_owners),
                model=os.environ.get("BRIDLE_AGENT_MODEL", "agent"),
                correlation_id=correlation_id,
                job_id=job_id,
            )
        except Exception as exc:
            api_error = getattr(exc, "api_error", None)
            facade.error_event(
                "project_map_ai_analysis",
                "failed",
                project_id=project_id,
                error_code=str(getattr(api_error, "code", type(exc).__name__)),
                detail={
                    "correlation_id": correlation_id,
                    "job_id": job_id,
                    "provider": provider_name,
                    "call_count": call_count,
                    "failure_stage": "ai_mapping_or_coverage",
                },
            )
            raise
        facade.info_event(
            "project_map_ai_analysis",
            "completed",
            project_id=project_id,
            detail={
                "correlation_id": correlation_id,
                "job_id": job_id,
                "provider": provider_name,
                "call_count": call_count,
                "run_id": persisted["run_id"],
                "entity_count": persisted["coverage"]["covered"],
                "terminal_status": "completed",
            },
        )

    map_scan_job_coordinator = MapScanJobCoordinator(
        owner_instance_id=app_instance_id,
        facade=get_logging_facade(),
        mapping_runner=run_scan_mapping,
    )
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Recover and stop only the resources owned by this application."""
        from sqlalchemy import delete, select

        from bridle.models.project import ProjectRecord
        from bridle.models.project_runtime_recovery import (
            ProjectRuntimeRecoveryRecord,
        )
        from bridle.models.project_session_memory import (
            ProjectSessionMemoryRecord,
        )

        facade = get_logging_facade()
        current_observability = app.state.observability
        export_stop = asyncio.Event()
        export_task: asyncio.Task[None] | None = None

        async def export_observability() -> None:
            interval = max(
                0.01,
                float(app.state.observability_export_interval),
            )
            last_report: tuple[object, ...] | None = None
            while not export_stop.is_set():
                with suppress(TimeoutError):
                    await asyncio.wait_for(export_stop.wait(), timeout=interval)
                if export_stop.is_set():
                    return
                try:
                    delivery = await asyncio.to_thread(
                        current_observability.replay_pending,
                        fail_closed=False,
                    )
                except Exception as exc:
                    report = ("exception", type(exc).__name__)
                    if report != last_report:
                        facade.error_event(
                            "observability.replay",
                            "degraded",
                            error_code=type(exc).__name__,
                            detail={
                                "source": "background",
                                "pending_count": -1,
                                "exported_count": 0,
                            },
                        )
                    last_report = report
                    continue

                report = (
                    delivery.status,
                    delivery.pending_count,
                    delivery.last_error_code,
                )
                detail = {
                    "source": "background",
                    "pending_count": int(delivery.pending_count),
                    "exported_count": int(delivery.exported_count),
                }
                if delivery.status == "degraded" and report != last_report:
                    facade.warn_event(
                        "observability.replay",
                        "degraded",
                        error_code=delivery.last_error_code,
                        detail=detail,
                    )
                elif int(delivery.exported_count) > 0:
                    facade.info_event(
                        "observability.replay",
                        str(delivery.status),
                        detail=detail,
                    )
                last_report = report

        with log_context_scope(app_instance_id=app.state.app_instance_id):
            facade.info_event(
                "app.runtime_startup",
                "started",
            )
            startup_completed = False
            primary_error: BaseException | None = None
            try:
                try:
                    replay = await asyncio.to_thread(
                        current_observability.replay_pending,
                        fail_closed=False,
                    )
                except Exception as exc:
                    facade.error_event(
                        "observability.replay",
                        "degraded",
                        error_code=type(exc).__name__,
                        detail={"pending_count": -1, "exported_count": 0},
                    )
                else:
                    replay_detail = {
                        "pending_count": int(replay.pending_count),
                        "exported_count": int(replay.exported_count),
                    }
                    if replay.status == "degraded":
                        facade.warn_event(
                            "observability.replay",
                            "degraded",
                            error_code=replay.last_error_code,
                            detail=replay_detail,
                        )
                    else:
                        facade.info_event(
                            "observability.replay",
                            str(replay.status),
                            detail=replay_detail,
                        )
                sessions = app.state.session_factory
                async with sessions() as session:
                    projects = (
                        await session.execute(select(ProjectRecord))
                    ).scalars().all()
                project_paths.clear()
                project_paths.update(
                    {
                        project.id: Path(project.path).resolve()
                        for project in projects
                    }
                )

                async with app.state.db_engine.begin() as connection:
                    await connection.run_sync(
                        ProjectRuntimeRecoveryRecord.__table__.create,
                        checkfirst=True,
                    )
                    await connection.run_sync(
                        ProjectSessionMemoryRecord.__table__.create,
                        checkfirst=True,
                    )

                active_lifecycle = app.state.runtime_lifecycle
                current_gateway = app.state.agent_gateway
                if active_lifecycle is not None:
                    await active_lifecycle.recover_before_requests()
                await current_gateway.recover_turns(sessions)

                for project in projects:
                    try:
                        await app.state.map_scan_job_coordinator.recover_project(
                            project.path,
                            project.id,
                        )
                        await current_gateway.recover_project_runtime(
                            project_path=project.path,
                            project_id=project.id,
                            sessions=sessions,
                            facade=facade,
                        )
                    except Exception as exc:
                        async with sessions() as session:
                            record = await session.get(
                                ProjectRuntimeRecoveryRecord,
                                project.id,
                            )
                            reason = f"runtime_recovery_{type(exc).__name__}"
                            if record is None:
                                session.add(
                                    ProjectRuntimeRecoveryRecord(
                                        project_id=project.id,
                                        status="degraded",
                                        reason=reason,
                                        error_type=type(exc).__name__,
                                    )
                                )
                            else:
                                record.status = "degraded"
                                record.reason = reason
                                record.error_type = type(exc).__name__
                            await session.commit()
                        facade.error_event(
                            "app.runtime_project_degraded",
                            "degraded",
                            project_id=project.id,
                            error_code=type(exc).__name__,
                            detail={"reason": "project_recovery_failed"},
                        )
                    else:
                        async with sessions() as session:
                            await session.execute(
                                delete(ProjectRuntimeRecoveryRecord).where(
                                    ProjectRuntimeRecoveryRecord.project_id
                                    == project.id
                                )
                            )
                            await session.commit()
                        facade.info_event(
                            "app.runtime_project_recovered",
                            "completed",
                            project_id=project.id,
                            detail={"recovered": True},
                        )

                facade.info_event(
                    "app.runtime_startup",
                    "completed",
                    detail={"project_count": len(projects)},
                )
                startup_completed = True
                try:
                    observability_mode = current_observability.status().mode
                except Exception as exc:
                    facade.error_event(
                        "observability.exporter",
                        "degraded",
                        error_code=type(exc).__name__,
                    )
                else:
                    if observability_mode == "local_langfuse":
                        export_task = asyncio.create_task(
                            export_observability(),
                            name=(
                                "observability-exporter:"
                                f"{app.state.app_instance_id}"
                            ),
                        )
                with cleared_log_context_scope():
                    yield
            except BaseException as exc:
                primary_error = exc
                if not startup_completed:
                    facade.error_event(
                        "app.runtime_startup",
                        "failed",
                        error_code=type(exc).__name__,
                    )
                raise
            finally:
                if export_task is not None:
                    export_stop.set()
                    try:
                        await export_task
                    except Exception as exc:
                        facade.error_event(
                            "observability.exporter",
                            "degraded",
                            error_code=type(exc).__name__,
                        )
                timeout = float(app.state.runtime_shutdown_timeout)
                facade.info_event(
                    "app.runtime_shutdown_started",
                    "started",
                    detail={"timeout_seconds": timeout},
                )
                failures: list[ProjectRuntimeStopFailure] = []
                scan_shutdown_task = asyncio.create_task(
                    app.state.map_scan_job_coordinator.shutdown(),
                    name=f"map-scan-shutdown:{app.state.app_instance_id}",
                )
                try:
                    await asyncio.wait_for(
                        asyncio.shield(scan_shutdown_task),
                        timeout=timeout,
                    )
                except TimeoutError:
                    facade.error_event(
                        "project_map_scan_job_shutdown",
                        "failed",
                        error_code="map_scan_job_shutdown_timeout",
                        detail={"timeout_seconds": timeout},
                    )
                    failures.append(
                        ProjectRuntimeStopFailure(
                            "map-scan-jobs",
                            "map_scan_job_shutdown_timeout",
                            "TimeoutError",
                        )
                    )
                    scan_shutdown_task.cancel()

                    def consume_scan_shutdown_result(
                        task: asyncio.Task[None],
                    ) -> None:
                        with suppress(asyncio.CancelledError):
                            task.exception()

                    scan_shutdown_task.add_done_callback(
                        consume_scan_shutdown_result
                    )
                except Exception as exc:
                    facade.error_event(
                        "project_map_scan_job_shutdown",
                        "failed",
                        error_code="map_scan_job_shutdown_failed",
                        detail={"error_type": type(exc).__name__},
                    )
                    failures.append(
                        ProjectRuntimeStopFailure(
                            "map-scan-jobs",
                            "map_scan_job_shutdown_failed",
                            type(exc).__name__,
                        )
                    )
                shutdown_task = asyncio.create_task(
                    app.state.agent_gateway.shutdown(),
                    name=f"agent-gateway-shutdown:{app.state.app_instance_id}",
                )
                try:
                    result = await asyncio.wait_for(
                        asyncio.shield(shutdown_task),
                        timeout=timeout,
                    )
                except TimeoutError:
                    facade.error_event(
                        "app.runtime_shutdown_forced",
                        "forced",
                        error_code="runtime_shutdown_timeout",
                        detail={"timeout_seconds": timeout},
                    )
                    result = await shutdown_task
                except Exception as exc:
                    failures.append(
                        ProjectRuntimeStopFailure(
                            "gateway",
                            "gateway_runtime_shutdown_failed",
                            type(exc).__name__,
                        )
                    )
                    result = ProjectRuntimeStopAllResult()

                for mailbox in tuple(startup_mailboxes.values()):
                    try:
                        await mailbox.close()
                    except Exception as exc:
                        failures.append(
                            ProjectRuntimeStopFailure(
                                mailbox.project_id,
                                "startup_mailbox_close_failed",
                                type(exc).__name__,
                            )
                        )
                startup_mailboxes.clear()
                project_paths.clear()
                failures.extend(result.failures)

                facade.info_event(
                    "app.provider_http_client_shutdown",
                    "started",
                )
                try:
                    await app.state.provider_http_client.aclose()
                except Exception as exc:
                    facade.error_event(
                        "app.provider_http_client_shutdown",
                        "failed",
                        error_code="provider_http_client_close_failed",
                        detail={"error_type": type(exc).__name__},
                    )
                    failures.append(
                        ProjectRuntimeStopFailure(
                            "provider-http-client",
                            "provider_http_client_close_failed",
                            type(exc).__name__,
                        )
                    )
                else:
                    facade.info_event(
                        "app.provider_http_client_shutdown",
                        "completed",
                    )

                try:
                    flush_result = await asyncio.to_thread(
                        current_observability.flush,
                        fail_closed=False,
                    )
                except Exception as exc:
                    facade.error_event(
                        "observability.flush",
                        "degraded",
                        error_code=type(exc).__name__,
                        detail={"pending_count": -1},
                    )
                else:
                    flush_detail = {
                        "pending_count": int(flush_result.pending_count),
                        "exported_count": int(flush_result.exported_count),
                    }
                    if flush_result.status == "degraded":
                        facade.warn_event(
                            "observability.flush",
                            "degraded",
                            error_code=flush_result.last_error_code,
                            detail=flush_detail,
                        )
                    else:
                        facade.info_event(
                            "observability.flush",
                            str(flush_result.status),
                            detail=flush_detail,
                        )

                if app.state.owns_db_engine:
                    try:
                        await app.state.db_engine.dispose()
                    except Exception as exc:
                        failures.append(
                            ProjectRuntimeStopFailure(
                                "database",
                                "database_engine_dispose_failed",
                                type(exc).__name__,
                            )
                        )

                if failures:
                    facade.error_event(
                        "app.runtime_shutdown_failed",
                        "failed",
                        error_code="project_runtime_shutdown_failed",
                        detail={"failure_count": len(failures)},
                    )
                facade.info_event(
                    "app.runtime_shutdown_completed",
                    "completed",
                    detail={"failure_count": len(failures)},
                )
                if failures and primary_error is None:
                    raise ProjectRuntimeShutdownError(
                        "one or more project runtimes failed to stop",
                        failures=tuple(failures),
                    )

    app = FastAPI(title="Bridle", version=__version__, lifespan=lifespan)
    app.state.app_instance_id = app_instance_id
    app.state.started_at = time.time()
    app.state.workspace_config = workspace_config
    app.state.database_resources = database_resources
    app.state.db_engine = database_resources.engine
    app.state.session_factory = database_resources.session_factory
    app.state.owns_db_engine = True
    app.state.runtime_host = runtime_host
    app.state.project_runtime_registry = project_runtime_registry
    app.state.container_backend_registry = container_backend_registry
    app.state.agent_provider_factory = agent_provider_factory
    app.state.provider_http_client = provider_http_client
    app.state.agent_gateway = agent_gateway
    app.state.runtime_lifecycle = runtime_lifecycle
    app.state.map_scan_job_coordinator = map_scan_job_coordinator
    app.state.run_scan_mapping = run_scan_mapping
    app.state.observability = observability
    app.state.observability_export_interval = (
        _OBSERVABILITY_EXPORT_INTERVAL_SECONDS
    )
    app.state.runtime_shutdown_timeout = 5.0
    app.state.event_bus = event_bus

    with log_context_scope(app_instance_id=app_instance_id):
        get_logging_facade().info_event(
            "app.composition_created",
            "completed",
            provider=os.environ.get("BRIDLE_AGENT_PROVIDER", "").strip(),
            model=os.environ.get("BRIDLE_AGENT_MODEL", "").strip(),
            detail={
                "database_owned": True,
                "runtime_shutdown_timeout": app.state.runtime_shutdown_timeout,
            },
        )

    observable_methods = frozenset({"POST", "PATCH", "PUT", "DELETE"})
    non_observable_path_prefixes = (
        "/health",
        "/docs",
        "/openapi",
        "/favicon",
        "/static",
    )

    def should_trace(request: Request) -> bool:
        if request.method not in observable_methods:
            return False
        path = request.url.path
        return not any(
            path.startswith(prefix)
            for prefix in non_observable_path_prefixes
        )

    @app.middleware("http")
    async def observability_middleware(request: Request, call_next):
        from bridle.observability.schema import ObservabilityContext

        session_id = request.headers.get("x-bridle-session-id")
        if session_id is None and "/sessions/" in request.url.path:
            parts = request.url.path.split("/sessions/", 1)[-1].split("/")
            if parts and parts[0]:
                session_id = parts[0]

        current_app_id = request.app.state.app_instance_id
        context = ObservabilityContext(
            app_instance_id=current_app_id,
            session_id=session_id,
        )
        observability = request.app.state.observability
        if not should_trace(request):
            with (
                observability.bind_context(context),
                log_context_scope(
                    app_instance_id=current_app_id,
                    session_id=session_id,
                ),
            ):
                return await call_next(request)

        with (
            observability.bind_context(context),
            log_context_scope(
                app_instance_id=current_app_id,
                session_id=session_id,
            ),
        ):
            trace = None
            try:
                trace = observability.start_trace(
                    "project_session.request",
                    session_id=session_id,
                    trace_name=f"{request.method} {request.url.path}",
                    path=request.url.path,
                    method=request.method,
                )
            except Exception as exc:
                logger.error(
                    "observability_http_trace_start_failed",
                    extra={"detail": {"error_code": type(exc).__name__}},
                    exc_info=False,
                )

            def end_trace_safely(**metadata: object) -> None:
                if trace is None:
                    return
                try:
                    trace.end(**metadata)
                except Exception as exc:
                    logger.error(
                        "observability_http_trace_end_failed",
                        extra={"detail": {"error_code": type(exc).__name__}},
                        exc_info=False,
                    )

            try:
                response = await call_next(request)
            except asyncio.CancelledError:
                end_trace_safely(
                    status="cancelled",
                    error_code="request_cancelled",
                )
                raise
            except Exception as exc:
                end_trace_safely(
                    status="failed",
                    error_code=type(exc).__name__,
                )
                raise
            else:
                end_trace_safely(status="completed")
                return response

    @app.exception_handler(BridleError)
    async def bridle_error_handler(
        request: Request,
        exc: BridleError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.api_error.model_dump(exclude_none=True),
        )

    @app.exception_handler(UpstreamProviderError)
    async def upstream_provider_error_handler(
        request: Request,
        exc: UpstreamProviderError,
    ) -> JSONResponse:
        contracts = {
            "upstream_provider_authentication_failed": (
                502,
                "Agent provider authentication failed",
            ),
            "upstream_provider_unavailable": (
                503,
                "Agent provider is temporarily unavailable",
            ),
            "upstream_provider_resource_exhausted": (
                503,
                "Agent provider resources are temporarily unavailable",
            ),
            "upstream_provider_timeout": (
                504,
                "Agent provider request timed out",
            ),
            "upstream_provider_invalid_response": (
                502,
                "Agent provider returned an invalid response",
            ),
            "interrupted_unknown": (
                502,
                "Agent provider request result is unknown",
            ),
        }
        public_code = exc.code if exc.code in contracts else ""
        if not public_code:
            if exc.interruption_state == "unknown":
                public_code = "interrupted_unknown"
            elif exc.upstream_code == "insufficient_system_resource":
                public_code = "upstream_provider_resource_exhausted"
            elif exc.upstream_status in {401, 403}:
                public_code = "upstream_provider_authentication_failed"
            elif exc.upstream_status in {408, 504} or "timeout" in exc.upstream_code:
                public_code = "upstream_provider_timeout"
            elif exc.retryable or exc.upstream_status in {429, 500, 503}:
                public_code = "upstream_provider_unavailable"
            else:
                public_code = "upstream_provider_invalid_response"

        status_code, message = contracts[public_code]
        details = {
            "provider": exc.provider,
            "upstream_status": exc.upstream_status,
            "upstream_code": exc.upstream_code,
            "retryable": exc.retryable,
            "attempts": exc.attempts,
            "request_id": exc.request_id,
            "interruption_state": exc.interruption_state,
        }
        get_logging_facade().error_event(
            "app.upstream_provider_error",
            "failed",
            error_code=public_code,
            detail=details,
        )
        return JSONResponse(
            status_code=status_code,
            content={
                "code": public_code,
                "message": message,
                "resource": "agent_provider",
                "details": details,
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        errors = [
            {
                "loc": error.get("loc", []),
                "msg": error.get("msg", ""),
                "type": error.get("type", ""),
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "code": "validation_error",
                "message": "Request validation failed",
                "details": {"errors": errors},
            },
        )

    @app.exception_handler(Exception)
    async def internal_error_handler(
        request: Request,
        exc: Exception,
    ) -> JSONResponse:
        session_id = request.headers.get("x-bridle-session-id")
        if session_id is None and "/sessions/" in request.url.path:
            parts = request.url.path.split("/sessions/", 1)[-1].split("/")
            if parts and parts[0]:
                session_id = parts[0]
        app_id = request.app.state.app_instance_id
        with log_context_scope(
            app_instance_id=app_id,
            session_id=session_id,
        ):
            logger.exception(
                "Unhandled exception",
                extra={
                    "action": "internal_error",
                    "status": "error",
                    "app_instance_id": app_id,
                    "session_id": session_id,
                    "detail": str(exc),
                },
            )
        return JSONResponse(
            status_code=500,
            content={
                "code": "internal_error",
                "message": "An unexpected error occurred",
                "details": {"error_type": type(exc).__name__},
            },
        )

    app.include_router(health_router, prefix="/api/v1")
    app.include_router(workspace_files_router, prefix="/api/v1")
    app.include_router(events_router, prefix="/api/v1")
    app.include_router(projects_router, prefix="/api/v1")
    app.include_router(project_sessions_router, prefix="/api/v1")
    app.include_router(project_map_router, prefix="/api/v1")

    return app
