"""Health API tests."""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from bridle.api.deps import get_db
from bridle.config import WorkspaceConfig
from bridle.events.bus import Event, EventBus
from bridle.features.system import health_controller

health_router = health_controller.router


def _observability_facade(
    *,
    mode: str = "off",
    status: str = "off",
    pending_count: int = 0,
    last_error_code: str | None = None,
) -> SimpleNamespace:
    snapshot = SimpleNamespace(
        mode=mode,
        status=status,
        pending_count=pending_count,
        last_error_code=last_error_code,
    )
    return SimpleNamespace(status=lambda: snapshot)


def _health_app(
    *,
    workspace: Path,
    db: Any,
    event_bus: EventBus | None = None,
    observability: Any | None = None,
) -> FastAPI:
    app = FastAPI()
    app.state.started_at = time.time()
    app.state.workspace_config = WorkspaceConfig(workspace)
    app.state.event_bus = event_bus or EventBus()
    app.state.observability = observability or _observability_facade()

    async def _override_db() -> AsyncIterator[Any]:
        yield db

    app.dependency_overrides[get_db] = _override_db
    app.include_router(health_router, prefix="/api/v1")
    return app


@pytest.mark.asyncio
async def test_health_returns_ok(db, test_workspace) -> None:
    app = _health_app(workspace=test_workspace, db=db)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        started = time.perf_counter()
        response = await client.get("/api/v1/health")
        elapsed_ms = (time.perf_counter() - started) * 1000

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["db"] == "ok"
    assert "version" in body
    assert str(test_workspace.resolve()) in body["workspace"]
    assert body["uptime_seconds"] >= 0
    assert "events_subscribers" in body
    assert body["observability"] == {
        "mode": "off",
        "status": "off",
        "pending_count": 0,
        "last_error_code": None,
    }
    assert "workspace_reset_eligible" not in body
    assert elapsed_ms < 200
    blob = json.dumps(body)
    for secret in ("api_key", "token", "dsn", "password"):
        assert secret not in blob.lower()


@pytest.mark.asyncio
async def test_health_degraded_when_db_fails(test_workspace) -> None:
    class BrokenSession:
        async def execute(self, *_args, **_kwargs):
            raise RuntimeError("db down")

    app = _health_app(workspace=test_workspace, db=BrokenSession())
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["db"].startswith("error:")


@pytest.mark.asyncio
async def test_health_reports_ready_local_observability_without_degrading(
    db,
    test_workspace,
) -> None:
    app = _health_app(
        workspace=test_workspace,
        db=db,
        observability=_observability_facade(
            mode="local_langfuse",
            status="ready",
        ),
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["observability"] == {
        "mode": "local_langfuse",
        "status": "ready",
        "pending_count": 0,
        "last_error_code": None,
    }


@pytest.mark.asyncio
async def test_health_degrades_for_local_observability_with_pending_events(
    db,
    test_workspace,
) -> None:
    app = _health_app(
        workspace=test_workspace,
        db=db,
        observability=_observability_facade(
            mode="local_langfuse",
            status="degraded",
            pending_count=7,
            last_error_code="observability_export_failed",
        ),
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["db"] == "ok"
    assert body["observability"] == {
        "mode": "local_langfuse",
        "status": "degraded",
        "pending_count": 7,
        "last_error_code": "observability_export_failed",
    }
    serialized = json.dumps(body)
    assert "localhost" not in serialized
    assert "secret" not in serialized.lower()


@pytest.mark.asyncio
async def test_health_reports_only_its_app_event_subscribers(db, test_workspace) -> None:
    event_bus = EventBus()
    other_app_bus = EventBus()
    subscribers = [
        asyncio.create_task(_collect_one(event_bus)),
        asyncio.create_task(_collect_one(event_bus)),
        asyncio.create_task(_collect_one(other_app_bus)),
    ]
    try:
        for _ in range(20):
            if event_bus.subscriber_count() == 2 and other_app_bus.subscriber_count() == 1:
                break
            await asyncio.sleep(0)

        assert event_bus.subscriber_count() == 2
        assert other_app_bus.subscriber_count() == 1
        app = _health_app(workspace=test_workspace, db=db, event_bus=event_bus)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            health = await client.get("/api/v1/health")

        assert health.status_code == 200
        assert health.json()["events_subscribers"] == 2
    finally:
        for task in subscribers:
            task.cancel()
        await asyncio.gather(*subscribers, return_exceptions=True)


async def _collect_one(bus: EventBus) -> Event:
    async for event in bus.subscribe():
        return event
    raise AssertionError("EventBus subscription ended before an event was published")
