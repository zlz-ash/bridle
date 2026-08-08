"""Application composition must isolate every mutable runtime owner."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient

import bridle.agent.container.backend as container_backend_module
import bridle.agent.container.container_service as container_service_module
import bridle.app as app_module
import bridle.logging.facade as logging_facade_module
from bridle.agent.container.backend import AgentContainerBackend
from bridle.agent.container.container_identity import (
    build_container_labels,
    owner_scoped_project_id,
)
from bridle.agent.container.container_service import ContainerBackendRegistry
from bridle.agent.container.lifecycle import (
    ModuleContainerRegistry,
    ModuleContainerState,
    build_module_container_name,
)
from bridle.agent.container.runner import (
    ContainerNotFoundError,
    ContainerRequest,
)
from bridle.agent.runtime.project_registry import ProjectRuntimeStopAllResult
from bridle.events.bus import Event, EventBus
from bridle.logging.facade import LoggingFacade
from bridle.logging.schema import LogEvent
from bridle.observability.context import current_log_context
from tests.helpers.app_factory import configure_test_app_environment, create_test_app
from tests.helpers.container_runner import FakeContainerRunner
from tests.helpers.gateway import submit_turn_and_wait


class _CaptureSink:
    def __init__(self) -> None:
        self.events: list[LogEvent] = []

    def emit(self, event: LogEvent) -> None:
        self.events.append(event)


class _FailingLifecycle:
    async def recover_before_requests(self) -> None:
        raise RuntimeError("startup_failure_sentinel")


class _GatewayShutdownSpy:
    def __init__(self) -> None:
        self.shutdown_count = 0

    async def shutdown(self) -> ProjectRuntimeStopAllResult:
        self.shutdown_count += 1
        return ProjectRuntimeStopAllResult()


class _FailingGatewayShutdown:
    def __init__(self) -> None:
        self.shutdown_count = 0

    async def shutdown(self) -> ProjectRuntimeStopAllResult:
        self.shutdown_count += 1
        raise RuntimeError("shutdown_failure_sentinel")


class _TrackingEngine:
    def __init__(self, engine) -> None:
        self._engine = engine
        self.disposed = False

    def begin(self):
        return self._engine.begin()

    async def dispose(self) -> None:
        self.disposed = True
        await self._engine.dispose()


class _LifecycleTrackingRunner(FakeContainerRunner):
    def __init__(self, workspace_root: Path) -> None:
        super().__init__(workspace_root=workspace_root)
        self.operations: list[tuple[str, str]] = []

    def create(self, request: ContainerRequest):
        result = super().create(request)
        self.operations.append(("create", result.container_id))
        return result

    def start(self, container_id: str):
        result = super().start(container_id)
        self.operations.append(("start", container_id))
        return result

    def inspect(self, container_id: str):
        result = super().inspect(container_id)
        self.operations.append(("inspect", container_id))
        return result

    def stop(self, container_id: str):
        result = super().stop(container_id)
        self.operations.append(("stop", container_id))
        return result

    def remove(self, container_id: str) -> None:
        super().remove(container_id)
        self.operations.append(("remove", container_id))

    def readiness(self) -> None:
        """Satisfy the production backend factory without touching Docker."""


def _prepare_container_candidate(
    project_root: Path,
    *,
    module_id: str,
    candidate_id: str,
    marker: str,
) -> tuple[Path, str, Path]:
    module_root = project_root / ".bridle" / "runtime" / "modules" / module_id
    candidate_rel = f"candidates/{candidate_id}"
    candidate_root = module_root / candidate_rel
    for directory in ("project", "baseline", "output", "diagnostics", "mocks"):
        (candidate_root / directory).mkdir(parents=True, exist_ok=True)
    tests_dir = candidate_root / "project" / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    test_source = f"def test_ok():\n    assert {marker!r}\n"
    (tests_dir / "test_ok.py").write_text(test_source, encoding="utf-8")
    baseline_tests = candidate_root / "baseline" / "tests"
    baseline_tests.mkdir(parents=True, exist_ok=True)
    (baseline_tests / "test_ok.py").write_text(test_source, encoding="utf-8")
    return module_root, candidate_rel, candidate_root


def _run_production_container_transaction(
    backend: AgentContainerBackend,
    project_root: Path,
    *,
    module_id: str,
    candidate_id: str,
    boundary_fingerprint: str,
    run_id: str,
) -> dict[str, Any]:
    module_root, candidate_rel, candidate_root = _prepare_container_candidate(
        project_root,
        module_id=module_id,
        candidate_id=candidate_id,
        marker=run_id,
    )
    return backend.run_tests_in_candidate(
        candidate_root=candidate_root,
        module_root=module_root,
        candidate_rel=candidate_rel,
        run_id=run_id,
        node_id=f"node-{run_id}",
        module_id=module_id,
        boundary_fingerprint=boundary_fingerprint,
        test_commands=["python -m pytest tests/test_ok.py -q"],
        write_set=["tests/test_ok.py"],
        test_entity_id=f"node-{run_id}",
        map_seq=1,
        network_allowed=False,
        image="bridle-agent:test",
        image_version="test",
    )


def _compose_apps_with_shared_container_daemon(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> tuple[Any, Any, Path, _LifecycleTrackingRunner]:
    shared_project_root = tmp_path / "p"
    shared_project_root.mkdir(parents=True)
    runner = _LifecycleTrackingRunner(shared_project_root)
    monkeypatch.setattr(
        container_service_module,
        "resolve_container_runner",
        lambda _project_root: runner,
    )
    monkeypatch.setattr(
        container_backend_module,
        "resolve_image_identity",
        lambda _image: "sha256:" + ("a" * 64),
    )

    first_workspace = tmp_path / "a"
    second_workspace = tmp_path / "b"
    first_workspace.mkdir(parents=True)
    second_workspace.mkdir(parents=True)
    configure_test_app_environment(monkeypatch, first_workspace)
    first = app_module.create_app()
    configure_test_app_environment(monkeypatch, second_workspace)
    second = app_module.create_app()
    assert first.state.app_instance_id != second.state.app_instance_id
    return first, second, shared_project_root, runner


async def _initialize_app_database(app: Any) -> None:
    import bridle.models  # noqa: F401
    from bridle.models.base import Base

    async with app.state.db_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)


def _container_registry_with_runner(
    project_root: Path,
    *,
    owner_namespace: str,
) -> tuple[ContainerBackendRegistry, _LifecycleTrackingRunner]:
    runner = _LifecycleTrackingRunner(project_root)
    return (
        ContainerBackendRegistry(
            owner_namespace=owner_namespace,
            backend_factory=lambda root, owner: AgentContainerBackend(
                root,
                owner_namespace=owner,
                runner=runner,
            ),
        ),
        runner,
    )


async def _open_ready_session(
    client: AsyncClient,
    project_root: Path,
    *,
    title: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    opened = await client.post(
        "/api/v1/projects/open",
        json={"path": str(project_root)},
    )
    assert opened.status_code == 200, opened.text
    project = opened.json()

    rescanned = await client.post(f"/api/v1/projects/{project['id']}/scan-jobs")
    assert rescanned.status_code == 202, rescanned.text
    job_id = rescanned.json()["job_id"]
    for _ in range(300):
        scan = await client.get(f"/api/v1/projects/{project['id']}/scan-jobs/{job_id}")
        if scan.json()["status"] in {"completed", "failed"}:
            break
        await asyncio.sleep(0.01)
    assert scan.json()["status"] == "completed"
    assert scan.json()["scan_status"] == "ready"

    created = await client.post(
        "/api/v1/sessions",
        json={"project_id": project["id"], "title": title},
    )
    assert created.status_code == 201, created.text
    return project, created.json()


async def _next_event(
    event_bus: EventBus,
    *,
    event_type: str,
) -> Event:
    stream: AsyncIterator[Event] = event_bus.subscribe(
        last_seq=0,
        types={event_type},
    )
    try:
        return await anext(stream)
    finally:
        await stream.aclose()


def _string_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [
            item
            for nested in value.values()
            for item in _string_values(nested)
        ]
    if isinstance(value, (list, tuple)):
        return [item for nested in value for item in _string_values(nested)]
    return []


@pytest.mark.asyncio
async def test_shared_daemon_app_namespace_different_boundary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first, second, project_root, runner = _compose_apps_with_shared_container_daemon(
        monkeypatch,
        tmp_path,
    )
    await _initialize_app_database(first)
    await _initialize_app_database(second)
    first_stack = AsyncExitStack()
    second_stack = AsyncExitStack()
    created_ids: set[str] = set()
    try:
        await first_stack.enter_async_context(first.router.lifespan_context(first))
        await second_stack.enter_async_context(second.router.lifespan_context(second))
        first_backend = first.state.container_backend_registry.for_project(project_root)
        second_backend = second.state.container_backend_registry.for_project(project_root)

        first_result = _run_production_container_transaction(
            first_backend,
            project_root,
            module_id="m-diff",
            candidate_id="a",
            boundary_fingerprint="first-boundary",
            run_id="a-diff",
        )
        first_id = first_result["container_id"]
        created_ids.add(first_id)
        second_operations_start = len(runner.operations)
        second_result = _run_production_container_transaction(
            second_backend,
            project_root,
            module_id="m-diff",
            candidate_id="b",
            boundary_fingerprint="second-boundary",
            run_id="b-diff",
        )
        second_id = second_result["container_id"]
        created_ids.add(second_id)
        second_operations = runner.operations[second_operations_start:]

        await first_stack.aclose()
        continued = _run_production_container_transaction(
            second_backend,
            project_root,
            module_id="m-diff",
            candidate_id="c",
            boundary_fingerprint="second-boundary",
            run_id="b-cont",
        )

        first_request = runner.get_stored_request(first_id)
        second_request = runner.get_stored_request(second_id)
        assert first_id != second_id
        assert ("stop", first_id) not in second_operations
        assert ("remove", first_id) not in second_operations
        assert first_request is not None
        assert second_request is not None
        assert first_request.name != second_request.name
        assert first_request.labels["bridle.owner"] == first.state.app_instance_id
        assert second_request.labels["bridle.owner"] == second.state.app_instance_id
        assert runner.inspect(first_id).status == "running"
        assert runner.inspect(second_id).status == "running"
        assert continued["container_id"] == second_id
        assert continued["container_reused"] is True
    finally:
        for container_id in created_ids:
            if runner.exists(container_id):
                runner.stop(container_id)
                runner.remove(container_id)
        await first_stack.aclose()
        await second_stack.aclose()


@pytest.mark.asyncio
async def test_shared_daemon_app_namespace_same_boundary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first, second, project_root, runner = _compose_apps_with_shared_container_daemon(
        monkeypatch,
        tmp_path,
    )
    created_ids: set[str] = set()
    try:
        first_backend = first.state.container_backend_registry.for_project(project_root)
        second_backend = second.state.container_backend_registry.for_project(project_root)
        first_result = _run_production_container_transaction(
            first_backend,
            project_root,
            module_id="m-same",
            candidate_id="a",
            boundary_fingerprint="shared-boundary",
            run_id="a-same",
        )
        first_id = first_result["container_id"]
        created_ids.add(first_id)
        second_operations_start = len(runner.operations)
        second_result = _run_production_container_transaction(
            second_backend,
            project_root,
            module_id="m-same",
            candidate_id="b",
            boundary_fingerprint="shared-boundary",
            run_id="b-same",
        )
        second_id = second_result["container_id"]
        created_ids.add(second_id)
        second_operations = runner.operations[second_operations_start:]

        first_request = runner.get_stored_request(first_id)
        second_request = runner.get_stored_request(second_id)
        assert first_id != second_id
        assert second_result["container_reused"] is False
        assert first_request is not None
        assert second_request is not None
        assert first_request.name != second_request.name
        assert first_request.labels["bridle.owner"] == first.state.app_instance_id
        assert second_request.labels["bridle.owner"] == second.state.app_instance_id
        assert ("stop", first_id) not in second_operations
        assert ("remove", first_id) not in second_operations
        assert runner.inspect(first_id).status == "running"
        assert runner.inspect(second_id).status == "running"
    finally:
        for container_id in created_ids:
            if runner.exists(container_id):
                runner.stop(container_id)
                runner.remove(container_id)
        await first.state.db_engine.dispose()
        await second.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_two_live_apps_do_not_share_state_and_closing_one_keeps_the_other_live(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first_workspace = tmp_path / "first-app"
    second_workspace = tmp_path / "second-app"
    first_project_root = tmp_path / "first-project"
    second_project_root = tmp_path / "second-project"
    shared_container_root = tmp_path / "shared-container-project"
    for project_root, marker in (
        (first_project_root, "FIRST_APP_VALUE = 1\n"),
        (second_project_root, "SECOND_APP_VALUE = 2\n"),
    ):
        project_root.mkdir(parents=True)
        (project_root / "main.py").write_text(marker, encoding="utf-8")
    shared_container_root.mkdir(parents=True)
    sink = _CaptureSink()
    monkeypatch.setattr(
        logging_facade_module,
        "_global_facade",
        LoggingFacade(sinks=[sink]),
    )
    first_container_registry, first_container_runner = (
        _container_registry_with_runner(
            shared_container_root,
            owner_namespace="first-test-app",
        )
    )
    second_container_registry, second_container_runner = (
        _container_registry_with_runner(
            shared_container_root,
            owner_namespace="second-test-app",
        )
    )
    first = await create_test_app(
        monkeypatch,
        first_workspace,
        container_backend_registry=first_container_registry,
        initialize_database=True,
    )
    second = await create_test_app(
        monkeypatch,
        second_workspace,
        container_backend_registry=second_container_registry,
        initialize_database=True,
    )

    first_stack = AsyncExitStack()
    second_stack = AsyncExitStack()
    try:
        await first_stack.enter_async_context(first.router.lifespan_context(first))
        first_client = await first_stack.enter_async_context(
            AsyncClient(
                transport=ASGITransport(app=first),
                base_url="http://first-app",
            )
        )
        await second_stack.enter_async_context(second.router.lifespan_context(second))
        second_client = await second_stack.enter_async_context(
            AsyncClient(
                transport=ASGITransport(app=second),
                base_url="http://second-app",
            )
        )

        assert current_log_context() == {}
        first_project, first_session = await _open_ready_session(
            first_client,
            first_project_root,
            title="first-app-only",
        )
        second_project, second_session = await _open_ready_session(
            second_client,
            second_project_root,
            title="second-app-only",
        )
        first_reply = await submit_turn_and_wait(
            first_client,
            first_session["id"],
            json={"content": "wake the first app runtime"},
        )
        second_reply = await submit_turn_and_wait(
            second_client,
            second_session["id"],
            json={"content": "wake the second app runtime"},
        )
        await first.state.project_runtime_registry.wake(
            first_project["id"],
            first_project_root,
        )
        await second.state.project_runtime_registry.wake(
            second_project["id"],
            second_project_root,
        )

        first_backend = first.state.container_backend_registry.for_project(
            shared_container_root
        )
        second_backend = second.state.container_backend_registry.for_project(
            shared_container_root
        )
        first_owner = first_container_registry.owner_namespace
        second_owner = second_container_registry.owner_namespace
        first_container_request = ContainerRequest(
            name=build_module_container_name(
                project_root=shared_container_root,
                owner_namespace=first_owner,
                module_id="app-isolation",
                boundary_fingerprint="first-boundary",
                image_version="test",
            ),
            image="bridle-agent:test",
            role="agent",
            allowed_mount_roots=[str(shared_container_root)],
            module_id="app-isolation",
            boundary_fingerprint="first-boundary",
            image_version="test",
            labels=build_container_labels(
                project_root=shared_container_root,
                owner_namespace=first_owner,
                module_id="app-isolation",
                boundary_fingerprint="first-boundary",
                image_version="test",
                mounts=[],
            ),
        )
        second_container_request = ContainerRequest(
            name=build_module_container_name(
                project_root=shared_container_root,
                owner_namespace=second_owner,
                module_id="app-isolation",
                boundary_fingerprint="second-boundary",
                image_version="test",
            ),
            image="bridle-agent:test",
            role="agent",
            allowed_mount_roots=[str(shared_container_root)],
            module_id="app-isolation",
            boundary_fingerprint="second-boundary",
            image_version="test",
            labels=build_container_labels(
                project_root=shared_container_root,
                owner_namespace=second_owner,
                module_id="app-isolation",
                boundary_fingerprint="second-boundary",
                image_version="test",
                mounts=[],
            ),
        )
        first_container_key = ModuleContainerRegistry.registry_key(
            project_id=owner_scoped_project_id(
                shared_container_root,
                first_owner,
            ),
            module_id=first_container_request.module_id,
            boundary_fingerprint=first_container_request.boundary_fingerprint,
            image_version=first_container_request.image_version,
        )
        second_container_key = ModuleContainerRegistry.registry_key(
            project_id=owner_scoped_project_id(
                shared_container_root,
                second_owner,
            ),
            module_id=second_container_request.module_id,
            boundary_fingerprint=second_container_request.boundary_fingerprint,
            image_version=second_container_request.image_version,
        )
        first_container = first_backend.orchestrator.module_manager.acquire(
            first_container_request,
            registry_key=first_container_key,
        ).record
        second_container = second_backend.orchestrator.module_manager.acquire(
            second_container_request,
            registry_key=second_container_key,
        ).record
        inspected_first_container = first_container_runner.inspect(
            first_container.container_id
        )
        inspected_second_container = second_container_runner.inspect(
            second_container.container_id
        )
        first_event = first.state.event_bus.publish(
            "app-isolation",
            {"owner": "first"},
        )
        second_event = second.state.event_bus.publish(
            "app-isolation",
            {"owner": "second"},
        )
        observed_first_event = await _next_event(
            first.state.event_bus,
            event_type="app-isolation",
        )
        observed_second_event = await _next_event(
            second.state.event_bus,
            event_type="app-isolation",
        )
        first_projects = await first_client.get("/api/v1/projects")
        second_projects = await second_client.get("/api/v1/projects")
        first_sessions = await first_client.get(
            "/api/v1/sessions",
            params={"project_id": first_project["id"]},
        )
        second_sessions = await second_client.get(
            "/api/v1/sessions",
            params={"project_id": second_project["id"]},
        )

        assert first_reply.status_code == 201, first_reply.text
        assert second_reply.status_code == 201, second_reply.text
        assert first.state.app_instance_id != second.state.app_instance_id
        assert first.state.db_engine is not second.state.db_engine
        assert first.state.session_factory is not second.state.session_factory
        assert first.state.project_runtime_registry is not second.state.project_runtime_registry
        assert first.state.agent_gateway is not second.state.agent_gateway
        assert first.state.agent_provider_factory is not second.state.agent_provider_factory
        assert first.state.event_bus is not second.state.event_bus
        assert first.state.project_runtime_registry.generation(first_project["id"]) == 1
        assert second.state.project_runtime_registry.generation(second_project["id"]) == 1
        assert first_backend is not second_backend
        assert first_container is not second_container
        assert first_container.state is ModuleContainerState.IDLE
        assert second_container.state is ModuleContainerState.IDLE
        assert inspected_first_container.status == "running"
        assert inspected_second_container.status == "running"
        assert (
            first_backend.orchestrator.module_manager.registry.get(
                first_container_key
            )
            is first_container
        )
        assert (
            second_backend.orchestrator.module_manager.registry.get(
                second_container_key
            )
            is second_container
        )
        assert (
            first.state.container_backend_registry.for_project(shared_container_root)
            is first_backend
        )
        assert (
            second.state.container_backend_registry.for_project(shared_container_root)
            is second_backend
        )
        assert first_event.seq == second_event.seq
        assert first_event.seq > 1
        assert observed_first_event.payload == {"owner": "first"}
        assert observed_second_event.payload == {"owner": "second"}
        assert [
            (project["id"], project["path"])
            for project in first_projects.json()["projects"]
        ] == [(first_project["id"], str(first_project_root.resolve()))]
        assert [
            (project["id"], project["path"])
            for project in second_projects.json()["projects"]
        ] == [(second_project["id"], str(second_project_root.resolve()))]
        assert [session["title"] for session in first_sessions.json()] == [
            "first-app-only"
        ]
        assert [session["title"] for session in second_sessions.json()] == [
            "second-app-only"
        ]

        await first_stack.aclose()

        first_shutdown_events = [
            event
            for event in sink.events
            if event.action == "app.runtime_shutdown_completed"
        ]
        assert [event.app_instance_id for event in first_shutdown_events] == [
            first.state.app_instance_id
        ]
        assert current_log_context() == {}
        assert first.state.project_runtime_registry.active_count == 0
        continued_second_container = (
            second_backend.orchestrator.module_manager.acquire(
                second_container_request,
                registry_key=second_container_key,
            ).record
        )
        assert continued_second_container is second_container
        assert continued_second_container.state is ModuleContainerState.IDLE
        assert (
            second_container_runner.inspect(second_container.container_id).status
            == "running"
        )

        continued = await submit_turn_and_wait(
            second_client,
            second_session["id"],
            json={"content": "continue after the first app shuts down"},
        )
        continued_history = await second_client.get(
            f"/api/v1/sessions/{second_session['id']}/messages"
        )
        continued_projects = await second_client.get("/api/v1/projects")

        assert continued.status_code == 201, continued.text
        assert [
            (project["id"], project["path"])
            for project in continued_projects.json()["projects"]
        ] == [(second_project["id"], str(second_project_root.resolve()))]
        assert all(
            message["content"] != "wake the first app runtime"
            for message in continued_history.json()
        )
        assert (
            second.state.container_backend_registry.for_project(shared_container_root)
            is second_backend
        )
        still_live = second.state.event_bus.publish(
            "app-isolation",
            {"owner": "second-after-first-shutdown"},
        )
        assert still_live.seq > second_event.seq
        first_backend.orchestrator.cleanup(first_container.container_id)
        second_backend.orchestrator.cleanup(second_container.container_id)
        with pytest.raises(ContainerNotFoundError):
            first_container_runner.inspect(first_container.container_id)
        with pytest.raises(ContainerNotFoundError):
            second_container_runner.inspect(second_container.container_id)
    finally:
        await first_stack.aclose()
        await second_stack.aclose()

    shutdown_events = [
        event
        for event in sink.events
        if event.action == "app.runtime_shutdown_completed"
    ]
    assert [event.app_instance_id for event in shutdown_events] == [
        first.state.app_instance_id,
        second.state.app_instance_id,
    ]
    assert current_log_context() == {}

    app_lifecycle_events = [
        event
        for event in sink.events
        if event.action in {"app.composition_created", "app.runtime_startup"}
    ]
    sensitive_paths = {
        str(first_workspace.resolve()),
        str(second_workspace.resolve()),
    }
    leaked_values = [
        value
        for event in app_lifecycle_events
        for value in _string_values(event.to_dict())
        if any(path in value for path in sensitive_paths)
    ]
    assert leaked_values == []


@pytest.mark.asyncio
async def test_startup_failure_shuts_down_gateway_and_disposes_owned_engine(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gateway = _GatewayShutdownSpy()
    app = await create_test_app(
        monkeypatch,
        tmp_path / "startup-failure",
        runtime_lifecycle=cast(Any, _FailingLifecycle()),
        initialize_database=True,
    )
    app.state.agent_gateway = gateway
    tracking_engine = _TrackingEngine(app.state.db_engine)
    app.state.db_engine = tracking_engine

    with pytest.raises(RuntimeError, match="startup_failure_sentinel"):
        async with app.router.lifespan_context(app):
            pass

    assert gateway.shutdown_count == 1
    assert tracking_engine.disposed is True


@pytest.mark.asyncio
async def test_three_startup_failures_release_owned_sqlite_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for attempt in range(3):
        app = await create_test_app(
            monkeypatch,
            tmp_path / f"startup-failure-release-{attempt}",
            runtime_lifecycle=cast(Any, _FailingLifecycle()),
            initialize_database=True,
        )
        database_path = app.state.workspace_config.db_path
        tracking_engine = _TrackingEngine(app.state.db_engine)
        app.state.db_engine = tracking_engine

        with pytest.raises(RuntimeError, match="startup_failure_sentinel"):
            async with app.router.lifespan_context(app):
                pass

        assert tracking_engine.disposed is True
        database_path.unlink()
        assert not database_path.exists()


@pytest.mark.asyncio
async def test_startup_failure_is_not_overwritten_by_shutdown_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gateway = _FailingGatewayShutdown()
    app = await create_test_app(
        monkeypatch,
        tmp_path / "startup-and-shutdown-failure",
        runtime_lifecycle=cast(Any, _FailingLifecycle()),
        initialize_database=True,
    )
    app.state.agent_gateway = gateway

    with pytest.raises(RuntimeError, match="startup_failure_sentinel"):
        async with app.router.lifespan_context(app):
            pass

    assert gateway.shutdown_count == 1


@pytest.mark.asyncio
async def test_internal_error_log_keeps_app_and_session_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = await create_test_app(
        monkeypatch,
        tmp_path / "internal-error-context",
        initialize_database=True,
    )

    @app.get("/_test/internal-error")
    async def _raise_internal_error() -> None:
        raise RuntimeError("internal_error_sentinel")

    caplog.set_level(logging.ERROR, logger="bridle")
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        response = await client.get(
            "/_test/internal-error",
            headers={"x-bridle-session-id": "session-log-context"},
        )

    assert response.status_code == 500
    records = [
        record
        for record in caplog.records
        if getattr(record, "action", None) == "internal_error"
    ]
    assert len(records) == 1
    assert records[0].app_instance_id == app.state.app_instance_id
    assert records[0].session_id == "session-log-context"


@pytest.mark.asyncio
async def test_invalid_database_injection_is_rejected_before_app_creation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    creation_count = 0

    def _unexpected_create_app():
        nonlocal creation_count
        creation_count += 1
        raise AssertionError("create_app_must_not_be_called")

    monkeypatch.setattr(app_module, "create_app", _unexpected_create_app)

    with pytest.raises(
        ValueError,
        match="db_and_session_factory_are_mutually_exclusive",
    ):
        await create_test_app(
            monkeypatch,
            tmp_path / "mutually-exclusive-database-inputs",
            db=cast(Any, object()),
            session_factory=cast(Any, object()),
        )

    class _InvalidSessionFactory:
        kw = {"bind": object()}

    with pytest.raises(ValueError, match="test_async_engine_required"):
        await create_test_app(
            monkeypatch,
            tmp_path / "invalid-session-factory",
            session_factory=cast(Any, _InvalidSessionFactory()),
        )

    assert creation_count == 0
