"""Regression tests for serve() DB table bootstrap without coroutine leaks."""
from __future__ import annotations

import asyncio
import warnings
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

from bridle.cli import _ensure_database_tables, _run_asyncio_blocking, app
from bridle.config import WorkspaceConfig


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
def _serve_context(*, create_all: MagicMock | None = None):
    create_all_mock = create_all if create_all is not None else MagicMock()
    resources = MagicMock()
    resources.engine = MagicMock()
    resources.engine.dispose = AsyncMock()
    with (
        patch("bridle.features.workspace.git_initializer.GitWorkspaceInitializer", return_value=MagicMock()),
        patch("uvicorn.run"),
        patch("bridle.cli._load_env_files", return_value=[]),
        patch("bridle.models", create=True),
        patch("bridle.cli.create_database_resources", return_value=resources),
        patch("bridle.models.base.Base.metadata.create_all", create_all_mock),
    ):
        conn = MagicMock()

        async def _run_sync(fn: object, *args: object, **kwargs: object) -> None:
            if callable(fn):
                fn(*args, **kwargs)

        conn.exec_driver_sql = AsyncMock()
        conn.run_sync = AsyncMock(side_effect=_run_sync)
        resources.engine.begin.return_value.__aenter__ = AsyncMock(return_value=conn)
        resources.engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        yield create_all_mock, resources


class TestServeDbTables:
    def test_cli_and_test_app_share_application_schema_entrypoint(self) -> None:
        from bridle.cli import ensure_application_schema as cli_schema
        from bridle.models.schema import ensure_application_schema
        from tests.helpers.app_factory import ensure_application_schema as test_schema

        assert cli_schema is ensure_application_schema
        assert test_schema is ensure_application_schema

    def test_no_unawaited_coroutine_when_asyncio_run_is_noop(
        self,
        runner: CliRunner,
        workspace: Path,
    ) -> None:
        with (
            _serve_context(),
            patch("asyncio.run", side_effect=lambda coro: None) as run_mock,
            warnings.catch_warnings(record=True) as caught,
        ):
                warnings.simplefilter("always", RuntimeWarning)
                result = runner.invoke(
                    app,
                    [
                        "serve",
                        "--workspace",
                        str(workspace),
                        "--no-auto-git-init",
                    ],
                    catch_exceptions=False,
                )

        unawaited = [w for w in caught if "never awaited" in str(w.message)]
        assert unawaited == []
        assert result.exit_code == 0
        assert "DB tables ensured" in result.output
        run_mock.assert_called_once()
        coro_arg = run_mock.call_args.args[0]
        assert asyncio.iscoroutine(coro_arg)
        assert coro_arg.cr_frame is None

    def test_serve_passes_no_reload_flag_to_uvicorn(
        self,
        runner: CliRunner,
        workspace: Path,
    ) -> None:
        with _serve_context(), patch("uvicorn.run") as uvicorn_run:
            result = runner.invoke(
                app,
                    [
                        "serve",
                        "--workspace",
                        str(workspace),
                        "--no-auto-git-init",
                        "--no-reload",
                ],
                catch_exceptions=False,
            )

        assert result.exit_code == 0
        uvicorn_run.assert_called_once()
        assert uvicorn_run.call_args.kwargs["reload"] is False

    @pytest.mark.asyncio
    async def test_run_asyncio_blocking_with_running_event_loop(
        self,
        workspace: Path,
    ) -> None:
        create_all = MagicMock()
        resources = MagicMock()
        resources.engine = MagicMock()
        resources.engine.dispose = AsyncMock()
        facade = MagicMock()

        conn = MagicMock()

        async def _run_sync(fn: object, *args: object, **kwargs: object) -> None:
            if callable(fn):
                fn(*args, **kwargs)

        conn.exec_driver_sql = AsyncMock()
        conn.run_sync = AsyncMock(side_effect=_run_sync)

        with (
            patch("bridle.cli.create_database_resources", return_value=resources),
            patch("bridle.logging.facade.get_logging_facade", return_value=facade),
            patch("bridle.models.base.Base.metadata.create_all", create_all),
            warnings.catch_warnings(record=True) as caught,
        ):
            warnings.simplefilter("always", RuntimeWarning)
            resources.engine.begin.return_value.__aenter__ = AsyncMock(return_value=conn)
            resources.engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
            config = WorkspaceConfig(workspace)
            _run_asyncio_blocking(lambda: _ensure_database_tables(config))

        unawaited = [w for w in caught if "never awaited" in str(w.message)]
        assert unawaited == []
        create_all.assert_called_once()
        resources.engine.dispose.assert_awaited_once()
        assert [
            call.args[:2]
            for call in facade.info_event.call_args_list
        ] == [
            ("cli.database_bootstrap", "started"),
            ("cli.database_bootstrap", "completed"),
            ("cli.database_resources", "disposed"),
        ]

    @pytest.mark.asyncio
    async def test_database_bootstrap_failure_is_logged_and_disposed(
        self,
        workspace: Path,
    ) -> None:
        resources = MagicMock()
        resources.engine = MagicMock()
        resources.engine.dispose = AsyncMock()
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock()
        conn.run_sync = AsyncMock(side_effect=RuntimeError("create tables failed"))
        resources.engine.begin.return_value.__aenter__ = AsyncMock(return_value=conn)
        resources.engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        facade = MagicMock()

        with (
            patch("bridle.cli.create_database_resources", return_value=resources),
            patch("bridle.logging.facade.get_logging_facade", return_value=facade),
            pytest.raises(RuntimeError, match="create tables failed"),
        ):
            await _ensure_database_tables(WorkspaceConfig(workspace))

        facade.error_event.assert_called_once()
        assert facade.error_event.call_args.args == (
            "cli.database_bootstrap",
            "failed",
        )
        assert (
            facade.error_event.call_args.kwargs["error_code"]
            == "database_bootstrap_failed"
        )
        resources.engine.dispose.assert_awaited_once()
        assert facade.info_event.call_args.args == (
            "cli.database_resources",
            "disposed",
        )

    @pytest.mark.asyncio
    async def test_database_dispose_failure_is_logged(
        self,
        workspace: Path,
    ) -> None:
        resources = MagicMock()
        resources.engine = MagicMock()
        resources.engine.dispose = AsyncMock(
            side_effect=RuntimeError("dispose failed")
        )
        conn = MagicMock()
        conn.exec_driver_sql = AsyncMock()
        conn.run_sync = AsyncMock()
        resources.engine.begin.return_value.__aenter__ = AsyncMock(return_value=conn)
        resources.engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)
        facade = MagicMock()

        with (
            patch("bridle.cli.create_database_resources", return_value=resources),
            patch("bridle.logging.facade.get_logging_facade", return_value=facade),
            pytest.raises(RuntimeError, match="dispose failed"),
        ):
            await _ensure_database_tables(WorkspaceConfig(workspace))

        assert facade.error_event.call_args.args == (
            "cli.database_resources",
            "dispose_failed",
        )
        assert (
            facade.error_event.call_args.kwargs["error_code"]
            == "database_dispose_failed"
        )

