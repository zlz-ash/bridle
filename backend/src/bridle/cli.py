"""Bridle CLI entry point."""
from __future__ import annotations

import asyncio
import concurrent.futures
import ipaddress
import json
import logging
import os
import socket
import sys
import time
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import Any

import typer
from dotenv import load_dotenv

from bridle.config import WorkspaceConfig
from bridle.database import create_database_resources
from bridle.models.schema import ensure_application_schema

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_loopback_host(host: str) -> tuple[bool, str]:
    """Classify a bind host. Returns ``(is_loopback, reason)``.

    The API has no auth/authorization contract, so non-loopback binds are
    fail-closed. ``0.0.0.0`` / ``::`` and any host that resolves to a
    non-loopback address are rejected.
    """
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h in _LOOPBACK_HOSTS:
        return True, "loopback literal"
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_loopback, f"ip={ip} is_loopback={ip.is_loopback}"
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(h, None)
    except socket.gaierror as exc:
        return False, f"unresolvable host {host!r}: {exc}"
    for _fam, _type, _proto, _canon, sockaddr in infos:
        addr = sockaddr[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False, f"non-IP resolved address {addr!r}"
        if not ip.is_loopback:
            return False, f"resolves to non-loopback {ip}"
    return True, "resolved to loopback only"


def _load_env_files(workspace: Path) -> list[Path]:
    """Load .env files. Priority: workspace/.env > backend/.env (does not override real env)."""
    loaded: list[Path] = []
    # backend/.env sits at repo root: cli.py -> bridle -> src -> backend
    backend_env = Path(__file__).resolve().parents[2] / ".env"
    for candidate in (workspace / ".env", backend_env):
        if candidate.is_file():
            load_dotenv(candidate, override=False)
            loaded.append(candidate)
    return loaded

app = typer.Typer(name="bridle", help="Project-map runtime for Bridle workspaces")

obs_app = typer.Typer(name="obs", help="Observability diagnostics")
app.add_typer(obs_app, name="obs")
code_app = typer.Typer(name="code", help="Deterministic candidate code observation")
app.add_typer(code_app, name="code")

@app.command()
def version() -> None:
    """Show version."""
    from bridle import __version__

    typer.echo(f"bridle {__version__}")


def get_control_service(workspace: Path):
    """Return the shared application-service facade for one workspace."""
    from bridle.features.project_map.service import ControlService

    return ControlService(workspace)


def _read_control_payload() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("control_payload_must_be_object")
    return parsed


def _invoke_control(operation: str, workspace: Path, *, json_output: bool) -> None:
    try:
        payload = _read_control_payload()
        result = get_control_service(workspace).invoke(operation, payload)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        result = {
            "status": "failed",
            "operation": operation,
            "error_code": "invalid_control_input",
            "message": str(exc),
            "changed_ids": [],
            "artifact_ref": None,
        }
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False, default=str))
    else:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    if result.get("status") != "completed":
        raise typer.Exit(code=2)


@code_app.command("inspect")
def code_inspect(
    workspace: Path = typer.Option(..., "--workspace", "-w", exists=True, file_okay=False),  # noqa: B008
    json_output: bool = typer.Option(False, "--json"),  # noqa: B008
) -> None:
    """Inspect bounded candidate code metadata."""
    _invoke_control("code.inspect", workspace, json_output=json_output)


@code_app.command("search")
def code_search(
    workspace: Path = typer.Option(..., "--workspace", "-w", exists=True, file_okay=False),  # noqa: B008
    json_output: bool = typer.Option(False, "--json"),  # noqa: B008
) -> None:
    """Search bounded candidate code metadata."""
    _invoke_control("code.search", workspace, json_output=json_output)


@code_app.command("graph")
def code_graph(
    workspace: Path = typer.Option(..., "--workspace", "-w", exists=True, file_okay=False),  # noqa: B008
    json_output: bool = typer.Option(False, "--json"),  # noqa: B008
) -> None:
    """Read a bounded code graph slice."""
    _invoke_control("code.graph", workspace, json_output=json_output)


def _control_command(operation: str, workspace: Path, json_output: bool) -> None:
    _invoke_control(operation, workspace, json_output=json_output)


@app.command("plan")
def plan_command(
    workspace: Path = typer.Option(..., "--workspace", "-w", exists=True, file_okay=False),  # noqa: B008
    json_output: bool = typer.Option(False, "--json"),  # noqa: B008
) -> None:
    """Read or query the project plan through the shared control service."""
    _control_command("plan", workspace, json_output)


@app.command("agent")
def agent_command(
    workspace: Path = typer.Option(..., "--workspace", "-w", exists=True, file_okay=False),  # noqa: B008
    json_output: bool = typer.Option(False, "--json"),  # noqa: B008
) -> None:
    """Read agent workflow events through the shared control service."""
    _control_command("agent", workspace, json_output)


@app.command("candidate")
def candidate_command(
    workspace: Path = typer.Option(..., "--workspace", "-w", exists=True, file_okay=False),  # noqa: B008
    json_output: bool = typer.Option(False, "--json"),  # noqa: B008
) -> None:
    """Read candidate submission summaries through the shared control service."""
    _control_command("candidate", workspace, json_output)


@app.command("verify")
def verify_command(
    workspace: Path = typer.Option(..., "--workspace", "-w", exists=True, file_okay=False),  # noqa: B008
    json_output: bool = typer.Option(False, "--json"),  # noqa: B008
) -> None:
    """Read verification status through the shared control service."""
    _control_command("verify", workspace, json_output)


def _run_asyncio_blocking(coro_factory: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """Run a one-shot coroutine from sync CLI code without leaking coroutines."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        coro = coro_factory()
        try:
            asyncio.run(coro)
        finally:
            if asyncio.iscoroutine(coro) and coro.cr_frame is not None:
                coro.close()
        return

    def _in_thread() -> None:
        asyncio.run(coro_factory())

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(_in_thread).result()


async def _ensure_database_tables(config: WorkspaceConfig) -> None:
    """Create ORM tables with caller-owned database resources."""
    from bridle.logging.facade import get_logging_facade

    facade = get_logging_facade()
    workspace = str(config.workspace)
    started = time.monotonic()
    resources = None
    facade.info_event(
        "cli.database_bootstrap",
        "started",
        workspace=workspace,
    )
    try:
        resources = create_database_resources(config)
        await ensure_application_schema(resources.engine)
    except Exception as exc:
        facade.error_event(
            "cli.database_bootstrap",
            "failed",
            workspace=workspace,
            error_code="database_bootstrap_failed",
            duration_ms=int((time.monotonic() - started) * 1000),
            detail={"error_type": type(exc).__name__},
        )
        raise
    else:
        facade.info_event(
            "cli.database_bootstrap",
            "completed",
            workspace=workspace,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    finally:
        if resources is not None:
            dispose_started = time.monotonic()
            try:
                await resources.engine.dispose()
            except Exception as exc:
                facade.error_event(
                    "cli.database_resources",
                    "dispose_failed",
                    workspace=workspace,
                    error_code="database_dispose_failed",
                    duration_ms=int((time.monotonic() - dispose_started) * 1000),
                    detail={"error_type": type(exc).__name__},
                )
                raise
            else:
                facade.info_event(
                    "cli.database_resources",
                    "disposed",
                    workspace=workspace,
                    duration_ms=int((time.monotonic() - dispose_started) * 1000),
                )


@app.command()
def serve(
    workspace: Path = typer.Option(  # noqa: B008
        ..., "--workspace", "-w",
        help="Path to the workspace directory (required)",
        exists=True, file_okay=False, resolve_path=True,
    ),
    host: str = typer.Option(  # noqa: B008
        "127.0.0.1",
        "--host",
        help="Bind host. Defaults to loopback; non-loopback is rejected without a complete auth contract.",
    ),
    port: int = typer.Option(8900, "--port", help="Bind port."),  # noqa: B008
    no_auto_git_init: bool = typer.Option(
        False,
        "--no-auto-git-init",
        help="不自动把 workspace 初始化为 git 仓库（高级用户）",
    ),
    reload: bool = typer.Option(  # noqa: B008
        False,
        "--reload/--no-reload",
        help="Enable uvicorn reload watcher. Defaults to False; reload forks a worker with no module globals.",
    ),
) -> None:
    """Start the API server anchored to a workspace."""
    is_loopback, reason = _is_loopback_host(host)
    typer.echo(f"Bind decision: host={host!r} loopback={is_loopback} reason={reason}")
    if not is_loopback:
        typer.echo(
            f"Refusing non-loopback bind {host!r}: {reason}. "
            "Bridle API has no auth/authorization/CORS/transport contract; "
            "exposing it would let any network peer read the workspace and "
            "trigger state changes. Bind to 127.0.0.1 / ::1 / localhost, or "
            "front the API with a reverse proxy that enforces auth.",
            err=True,
        )
        raise typer.Exit(code=3)

    workspace_config = WorkspaceConfig(workspace)
    # The factory worker receives only process environment, so propagate the
    # explicit CLI workspace as startup input rather than mutable module state.
    os.environ["BRIDLE_WORKSPACE"] = str(workspace)
    typer.echo(f"Workspace: {workspace}")

    if not no_auto_git_init:
        from bridle.features.workspace.git_initializer import (
            GitWorkspaceInitError,
            GitWorkspaceInitializer,
        )

        try:
            GitWorkspaceInitializer(workspace, log=typer.echo).ensure_repo()
        except GitWorkspaceInitError as exc:
            typer.echo(f"启动失败 [{exc.code}]: {exc}", err=True)
            raise typer.Exit(code=2) from exc

    loaded = _load_env_files(workspace)
    for env_path in loaded:
        typer.echo(f"Loaded env: {env_path}")

    _run_asyncio_blocking(lambda: _ensure_database_tables(workspace_config))
    typer.echo("DB tables ensured")

    provider = os.getenv("BRIDLE_AGENT_PROVIDER")
    if provider:
        typer.echo(
            f"Provider: {provider}  "
            f"Model: {os.getenv('BRIDLE_AGENT_MODEL', '?')}"
        )

    typer.echo(f"Listening on {host}:{port} (loopback only, reload={reload})")
    import uvicorn

    uvicorn.run("bridle.app:create_app", host=host, port=port, reload=reload, factory=True)


@obs_app.command("check")
def obs_check(
    timeout_seconds: float = typer.Option(
        10.0,
        min=0.1,
        max=60.0,
        help="Maximum local trace-query wait in seconds.",
    ),
) -> None:
    """Fail closed unless the complete local Langfuse trace is queryable."""
    from bridle.observability.config import (
        ObservabilityConfig,
        ObservabilityConfigError,
    )
    from bridle.observability.facade import ObservabilityFacade

    load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)

    try:
        config = ObservabilityConfig.from_env()
    except ObservabilityConfigError as exc:
        _obs_check_fail(
            action="observability.config_rejected",
            error_code=exc.code,
            exit_code=2,
        )

    if config.mode != "local_langfuse":
        _obs_check_fail(
            action="observability.config_rejected",
            error_code="observability_mode_not_local",
            exit_code=2,
        )

    typer.echo(f"mode={config.mode}")

    try:
        facade = ObservabilityFacade(config)
    except Exception as exc:
        _obs_check_fail(
            action="observability.readiness",
            error_code=_stable_error_code(
                exc,
                fallback="observability_initialization_failed",
            ),
            exit_code=3,
        )

    try:
        facade.flush(fail_closed=True)
        initial_status = facade.status()
    except Exception as exc:
        _obs_check_fail(
            action="observability.readiness",
            error_code=_stable_error_code(
                exc,
                fallback="observability_server_unreachable",
            ),
            exit_code=3,
        )

    if _status_field(initial_status, "status") != "ready":
        _obs_check_fail(
            action="observability.readiness",
            error_code=str(
                _status_field(
                    initial_status,
                    "last_error_code",
                    "observability_server_unreachable",
                )
                or "observability_server_unreachable"
            ),
            exit_code=3,
        )

    trace = None
    try:
        trace = facade.start_trace("cli.check", phase="obs_check")
        facade.record_generation(
            model="cli-check",
            input_summary={"source": "bridle obs check"},
            output_summary={"status": "ok"},
        )
        trace.end(status="completed")
    except Exception as exc:
        _obs_check_fail(
            action="observability.trace_verified",
            error_code=_stable_error_code(
                exc,
                fallback="observability_trace_write_failed",
            ),
            exit_code=4,
        )

    try:
        facade.flush(fail_closed=True)
    except Exception as exc:
        _obs_check_fail(
            action="observability.flush",
            error_code=_stable_error_code(
                exc,
                fallback="observability_flush_failed",
            ),
            exit_code=4,
        )

    trace_id = str(getattr(trace, "trace_id", "") or "")
    if not trace_id:
        _obs_check_fail(
            action="observability.trace_verified",
            error_code="observability_trace_id_missing",
            exit_code=5,
        )

    try:
        observation_count = int(facade.local_observation_count(trace_id))
        if observation_count <= 0:
            _obs_check_fail(
                action="observability.trace_verified",
                error_code="observability_local_tree_empty",
                exit_code=5,
                trace_id=trace_id,
            )
        verification = facade.verify_trace(
            trace_id,
            expected_observations=observation_count,
            timeout_seconds=timeout_seconds,
        )
    except typer.Exit:
        raise
    except Exception as exc:
        _obs_check_fail(
            action="observability.trace_verified",
            error_code=_stable_error_code(
                exc,
                fallback="observability_trace_verification_failed",
            ),
            exit_code=5,
            trace_id=trace_id,
        )

    if not _verification_succeeded(verification):
        _obs_check_fail(
            action="observability.trace_verified",
            error_code="observability_trace_verification_failed",
            exit_code=5,
            trace_id=trace_id,
        )

    try:
        final_status = facade.status()
        pending_count = int(
            _status_field(final_status, "pending_count", 0) or 0
        )
    except Exception as exc:
        _obs_check_fail(
            action="observability.flush",
            error_code=_stable_error_code(
                exc,
                fallback="observability_status_unavailable",
            ),
            exit_code=6,
            trace_id=trace_id,
        )

    if pending_count != 0 or _status_field(final_status, "status") != "ready":
        _obs_check_fail(
            action="observability.flush",
            error_code="observability_pending_after_flush",
            exit_code=6,
            trace_id=trace_id,
            pending_count=pending_count,
        )

    logging.getLogger("bridle.observability").info(
        "observability.trace_verified",
        extra={
            "detail": {
                "trace_id": trace_id,
                "observation_count": observation_count,
            }
        },
    )
    typer.echo(f"trace_id={trace_id}")
    typer.echo(f"observations={observation_count}")
    typer.echo("status=ready")


def _status_field(status: object, key: str, default: object = None) -> object:
    if isinstance(status, Mapping):
        return status.get(key, default)
    return getattr(status, key, default)


def _verification_succeeded(result: object) -> bool:
    if result is True:
        return True
    if isinstance(result, Mapping) and "verified" in result:
        return result["verified"] is True
    return getattr(result, "verified", False) is True


def _stable_error_code(exc: Exception, *, fallback: str) -> str:
    code = getattr(exc, "code", None)
    return str(code) if code else fallback


def _obs_check_fail(
    *,
    action: str,
    error_code: str,
    exit_code: int,
    trace_id: str | None = None,
    pending_count: int | None = None,
) -> None:
    detail: dict[str, object] = {}
    if pending_count is not None:
        detail["pending_count"] = pending_count
    if trace_id is not None:
        detail["trace_id"] = trace_id
    logging.getLogger("bridle.observability").error(
        action,
        extra={"detail": {**detail, "error_code": error_code}},
    )
    typer.echo(f"error_code={error_code}", err=True)
    raise typer.Exit(code=exit_code)


if __name__ == "__main__":
    app()


