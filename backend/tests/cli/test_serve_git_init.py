"""Tests for bridle serve --no-auto-git-init flag and default behavior."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

from bridle.cli import app
from bridle.features.workspace.git_initializer import GitWorkspaceInitError


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture(autouse=True)
def _isolate_workspace_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRIDLE_WORKSPACE", raising=False)


@contextmanager
def _serve_context(git_svc: MagicMock | None = None):
    """Patches to short-circuit serve before uvicorn / DB actually run."""
    svc = git_svc if git_svc is not None else MagicMock()
    resources = MagicMock()
    resources.engine = MagicMock()
    resources.engine.dispose = AsyncMock()
    with (
        patch("bridle.features.workspace.git_initializer.GitWorkspaceInitializer", return_value=svc),
        patch("uvicorn.run"),
        patch("bridle.cli._load_env_files", return_value=[]),
        patch("bridle.models", create=True),
        patch("bridle.cli.create_database_resources", return_value=resources),
    ):
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock()
        conn.run_sync = AsyncMock()
        resources.engine.begin.return_value.__aenter__ = AsyncMock(return_value=conn)
        resources.engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        yield svc


class TestServeGitInitCli:
    def test_default_calls_ensure_repo(self, runner: CliRunner, workspace: Path) -> None:
        svc = MagicMock()
        with _serve_context(svc):
            runner.invoke(
                app,
                ["serve", "--workspace", str(workspace)],
                catch_exceptions=False,
            )
        svc.ensure_repo.assert_called_once_with()

    def test_no_auto_git_init_skips_initializer(
        self, runner: CliRunner, workspace: Path
    ) -> None:
        resources = MagicMock()
        resources.engine = MagicMock()
        resources.engine.dispose = AsyncMock()
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock()
        conn.run_sync = AsyncMock()
        resources.engine.begin.return_value.__aenter__ = AsyncMock(return_value=conn)
        resources.engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        with (
            patch("bridle.features.workspace.git_initializer.GitWorkspaceInitializer") as InitCls,
            patch("uvicorn.run"),
            patch("bridle.cli._load_env_files", return_value=[]),
            patch("bridle.models", create=True),
            patch("bridle.cli.create_database_resources", return_value=resources),
        ):
            runner.invoke(
                app,
                ["serve", "--workspace", str(workspace), "--no-auto-git-init"],
                catch_exceptions=False,
            )
        InitCls.assert_not_called()

    def test_init_error_exits_code_2(self, runner: CliRunner, workspace: Path) -> None:
        svc = MagicMock()
        svc.ensure_repo.side_effect = GitWorkspaceInitError(
            "git_cli_unavailable",
            "git command not found",
        )
        with (
            patch("bridle.features.workspace.git_initializer.GitWorkspaceInitializer", return_value=svc),
            patch("uvicorn.run") as uvicorn_run,
            patch("bridle.cli._load_env_files", return_value=[]),
        ):
            result = runner.invoke(
                app,
                ["serve", "--workspace", str(workspace)],
            )
        assert result.exit_code == 2
        assert "git_cli_unavailable" in (result.stderr + result.output)
        uvicorn_run.assert_not_called()

