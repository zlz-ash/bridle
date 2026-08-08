"""API contract for choosing a project directory on the local backend host."""
from __future__ import annotations

import importlib
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from bridle.features.projects import controller as projects_controller


@pytest.mark.asyncio
async def test_pick_directory_returns_preview_without_registering_project(
    client,
    monkeypatch: pytest.MonkeyPatch,
    test_workspace: Path,
) -> None:
    """Choose one directory; native path input exits as a preview and does not mutate history."""
    selected = test_workspace / "selected-project"
    selected.mkdir()
    monkeypatch.setattr(
        projects_controller,
        "pick_project_directory",
        AsyncMock(return_value=selected.resolve()),
        raising=False,
    )

    response = await client.post("/api/v1/projects/pick-directory", json={})
    projects = await client.get("/api/v1/projects")

    assert response.status_code == 200
    assert response.json() == {
        "status": "picked",
        "name": "selected-project",
        "path": str(selected.resolve()),
    }
    assert projects.json() == {"projects": []}


@pytest.mark.asyncio
async def test_pick_directory_returns_cancelled_without_path(
    client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel the native dialog; cancellation exits without a synthetic project path."""
    monkeypatch.setattr(
        projects_controller,
        "pick_project_directory",
        AsyncMock(return_value=None),
        raising=False,
    )

    response = await client.post("/api/v1/projects/pick-directory", json={})

    assert response.status_code == 200
    assert response.json() == {"status": "cancelled", "name": None, "path": None}


@pytest.mark.asyncio
async def test_pick_directory_reports_unavailable_dialog(
    client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail to open the native dialog; runtime failure exits as one actionable API error."""
    monkeypatch.setattr(
        projects_controller,
        "pick_project_directory",
        AsyncMock(side_effect=RuntimeError("desktop session unavailable")),
        raising=False,
    )

    response = await client.post("/api/v1/projects/pick-directory", json={})

    assert response.status_code == 503
    assert response.json()["code"] == "directory_picker_unavailable"


@pytest.mark.asyncio
async def test_directory_picker_logs_started_and_completed_without_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Pick one directory; lifecycle logs exit without the sensitive absolute path."""
    directory_picker = importlib.import_module("bridle.features.projects.directory_picker")
    selected = tmp_path / "private-project"
    selected.mkdir()
    logging_facade = Mock()
    monkeypatch.setattr(directory_picker, "_show_directory_dialog", lambda: str(selected))

    result = await directory_picker.pick_project_directory(logging_facade=logging_facade)

    assert result == selected.resolve()
    assert [call.args[:2] for call in logging_facade.info_event.call_args_list] == [
        ("project_directory_picker", "started"),
        ("project_directory_picker", "completed"),
    ]
    assert str(selected.resolve()) not in repr(logging_facade.method_calls)


@pytest.mark.asyncio
async def test_directory_picker_logs_cancelled_without_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel the system dialog; cancellation exits as a safe structured event."""
    directory_picker = importlib.import_module("bridle.features.projects.directory_picker")
    logging_facade = Mock()
    monkeypatch.setattr(directory_picker, "_show_directory_dialog", lambda: "")

    result = await directory_picker.pick_project_directory(logging_facade=logging_facade)

    assert result is None
    assert [call.args[:2] for call in logging_facade.info_event.call_args_list] == [
        ("project_directory_picker", "started"),
        ("project_directory_picker", "cancelled"),
    ]


@pytest.mark.asyncio
async def test_directory_picker_logs_failed_without_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail to create the system dialog; failure exits with type-only diagnostics."""
    directory_picker = importlib.import_module("bridle.features.projects.directory_picker")
    logging_facade = Mock()

    def fail_dialog() -> str:
        raise RuntimeError("desktop session unavailable")

    monkeypatch.setattr(directory_picker, "_show_directory_dialog", fail_dialog)

    with pytest.raises(RuntimeError, match="desktop session unavailable"):
        await directory_picker.pick_project_directory(logging_facade=logging_facade)

    logging_facade.error_event.assert_called_once()
    assert logging_facade.error_event.call_args.args[:2] == (
        "project_directory_picker",
        "failed",
    )
    assert logging_facade.error_event.call_args.kwargs["detail"] == {
        "error_type": "RuntimeError",
    }
