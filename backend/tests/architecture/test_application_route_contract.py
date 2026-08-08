import inspect
from pathlib import Path

import pytest

import bridle.models as production_models
from bridle.app import create_app
from tests.helpers.app_factory import configure_test_app_environment


async def _application_paths(monkeypatch, test_workspace) -> set[str]:
    """Flatten normal and deferred routes; no input exits as effective application paths."""
    configure_test_app_environment(monkeypatch, test_workspace)
    app = create_app()
    paths: set[str] = set()
    try:
        for route in app.routes:
            if hasattr(route, "path"):
                paths.add(route.path)
                continue
            router = getattr(route, "original_router", None)
            prefix = getattr(getattr(route, "include_context", None), "prefix", "")
            if router is not None:
                paths.update(f"{prefix}{child.path}" for child in router.routes)
    finally:
        await app.state.db_engine.dispose()
    return paths


def test_application_factory_has_no_test_or_runtime_injection_parameters():
    assert tuple(inspect.signature(create_app).parameters) == ()


def test_production_uses_only_gateway_turn_recovery():
    production_root = Path(__file__).parents[2] / "src" / "bridle"
    forbidden = (
        "RuntimeInputRelay",
        "relay_pending",
        "run_relay_retry",
        "runtime-input-relay",
        "runtime_input_relay_stop_failed",
    )
    matches = {
        str(path.relative_to(production_root)): token
        for path in production_root.rglob("*.py")
        for token in forbidden
        if token in path.read_text(encoding="utf-8")
    }

    assert matches == {}
    assert "recover_turns(sessions)" in inspect.getsource(create_app)


@pytest.mark.asyncio
async def test_application_exposes_only_project_runtime_routes(
    monkeypatch,
    test_workspace,
):
    """Inspect the app route table; app input exits with only the project runtime chain exposed."""
    paths = await _application_paths(monkeypatch, test_workspace)

    required_paths = {
        "/api/v1/events",
        "/api/v1/health",
        "/api/v1/projects",
        "/api/v1/projects/{project_id}/map/overview",
        "/api/v1/sessions",
        "/api/v1/sessions/{session_id}/turns",
        "/api/v1/turns/{turn_id}",
        "/api/v1/turns/{turn_id}/cancel",
        "/api/v1/workspace/files",
        "/api/v1/workspace/overview",
    }
    api_roots = {path.split("/")[3] for path in paths if path.startswith("/api/v1/")}

    assert required_paths <= paths
    assert api_roots <= {
        "events",
        "health",
        "projects",
        "sessions",
        "turns",
        "workspace",
    }
    assert all(not path.endswith("/converse") for path in paths)


def test_orm_metadata_exposes_only_persisted_application_records():
    """Inspect production model exports; module input exits with known application records only."""
    exports = set(production_models.__all__)

    assert exports == {
        "Base",
        "ProjectRecord",
        "ProjectSessionRecord",
        "ProjectMessageRecord",
        "ProjectRuntimeRecoveryRecord",
        "ProjectSessionMemoryRecord",
        "AgentRuntimeRecord",
        "RuntimeChildAttemptReceiptRecord",
        "RuntimeInputDeliveryRecord",
        "RuntimeInputResultRecord",
    }
