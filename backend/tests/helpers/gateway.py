"""Helpers for tests that exercise one application-owned Agent Gateway."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from httpx import Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bridle.agent.container.backend import AgentContainerBackend
from bridle.agent.container.runner import ContainerRunner
from bridle.agent.runtime.gateway import AgentGateway
from bridle.agent.runtime.host import AgentRuntimeHost
from bridle.agent.runtime.project_registry import ProjectRuntimeRegistry
from bridle.features.sessions.schemas import ProjectMessageReadSchema
from bridle.models.project_message import ProjectMessageRecord

_TERMINAL_TURN_STATUSES = {
    "completed",
    "blocked",
    "failed",
    "interrupted",
    "cancelled",
}


def gateway_for_client(client) -> AgentGateway:
    """Return the gateway owned by the ASGI app behind one test client."""
    return client._transport.app.state.agent_gateway


async def submit_turn_and_wait(
    client,
    session_id: str,
    *,
    json: dict,
    timeout: float = 5.0,
) -> Response:
    """Submit through the async Turn API and return its durable terminal artifact."""
    payload = dict(json)
    payload.setdefault("idempotency_key", f"test-{uuid4().hex}")
    submitted = await client.post(
        f"/api/v1/sessions/{session_id}/turns",
        json=payload,
    )
    if submitted.status_code != 202:
        return submitted
    turn_id = str(submitted.json()["turn_id"])
    gateway = gateway_for_client(client)
    task = gateway._turn_tasks.get(turn_id)
    if task is not None:
        with suppress(Exception):
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    fetched = await client.get(f"/api/v1/turns/{turn_id}")
    if fetched.status_code != 200:
        return fetched
    turn = fetched.json()
    if turn["status"] not in _TERMINAL_TURN_STATUSES:
        raise TimeoutError(f"turn {turn_id} did not reach a terminal state")
    result_message_id = turn.get("result_message_id")
    if result_message_id is None:
        return fetched
    sessions = client._transport.app.state.session_factory
    async with sessions() as db:
        result_record = await db.get(ProjectMessageRecord, result_message_id)
    if result_record is None:
        raise AssertionError(f"turn {turn_id} result message is missing")
    result = ProjectMessageReadSchema.model_validate(result_record).model_dump(mode="json")
    return Response(
        status_code=201,
        json=result,
        request=submitted.request,
    )


def install_container_runner_for_client(
    client,
    project_root: str | Path,
    runner: ContainerRunner,
) -> AgentContainerBackend:
    """Install one backend into one app-owned registry for a later test turn."""
    app = client._transport.app
    registry = app.state.container_backend_registry
    gateway = gateway_for_client(client)
    if gateway._container_backend_registry is not registry:
        raise RuntimeError("test_container_registry_identity_mismatch")
    canonical = Path(project_root).resolve()
    backend = AgentContainerBackend(
        canonical,
        owner_namespace=registry.owner_namespace,
        runner=runner,
    )
    with registry._lock:
        registry._cache[str(canonical)] = backend
    return backend


async def restart_gateway_for_client(
    client,
    db: AsyncSession,
) -> AgentGateway:
    """Replace one app's gateway and registry to model an in-process restart."""
    app = client._transport.app
    await app.state.agent_gateway.shutdown()
    sessions = async_sessionmaker(db.bind, expire_on_commit=False)
    registry = ProjectRuntimeRegistry(runtime_host=AgentRuntimeHost(sessions))
    gateway = AgentGateway(
        registry,
        container_backend_registry=app.state.container_backend_registry,
        provider_factory=app.state.agent_provider_factory,
        event_bus=app.state.event_bus,
    )
    app.state.project_runtime_registry = registry
    app.state.agent_gateway = gateway
    return gateway
