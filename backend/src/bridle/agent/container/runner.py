"""Fail-closed Docker container runner for isolated agent execution."""
from __future__ import annotations

import hashlib
import logging
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Literal, Protocol

from bridle.agent.container.image_identity import require_immutable_image_reference

logger = logging.getLogger("bridle")


class ContainerRuntimeOperationError(RuntimeError):
    """Base class for a failed container runtime operation."""

    error_code = "container_runtime_operation_failed"

    def __init__(
        self,
        message: str | None = None,
        *,
        operation: str,
        container_id: str | None = None,
        name: str | None = None,
        exit_code: int | None = None,
        stdout: str = "",
        stderr: str = "",
        timed_out: bool = False,
    ) -> None:
        detail = (message or "").strip()
        super().__init__(f"{self.error_code}: {detail}" if detail else self.error_code)
        self.operation = operation
        self.container_id = container_id
        self.name = name
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.timed_out = timed_out


class ContainerRuntimeUnavailableError(ContainerRuntimeOperationError):
    error_code = "container_runtime_unavailable"


class ContainerNotFoundError(ContainerRuntimeOperationError):
    error_code = "container_not_found"


class ContainerCommandFailedError(ContainerRuntimeOperationError):
    error_code = "container_command_failed"


class ContainerInspectFailedError(ContainerRuntimeOperationError):
    error_code = "container_inspect_failed"


class ContainerLogsFailedError(ContainerRuntimeOperationError):
    error_code = "container_logs_failed"


class ContainerOperationTimeoutError(ContainerRuntimeOperationError):
    error_code = "container_operation_timeout"


NetworkMode = Literal["bridge", "none"]
ContainerStatus = Literal["created", "running", "stopped", "failed"]
ContainerRole = Literal["agent", "service"]


@dataclass(frozen=True)
class ContainerMount:
    source: Path
    target: str
    readonly: bool = True


@dataclass(frozen=True)
class ContainerRequest:
    name: str
    image: str
    network_mode: str = "none"
    mounts: list[ContainerMount] = field(default_factory=list)
    environment: dict[str, str] = field(default_factory=dict)
    command: list[str] = field(default_factory=list)
    role: ContainerRole = "agent"
    timeout_seconds: int = 300
    health_check: list[str] = field(default_factory=list)
    privileged: bool = False
    cap_drop: tuple[str, ...] = ("ALL",)
    security_opt: tuple[str, ...] = ("no-new-privileges",)
    allowed_mount_roots: list[str] = field(default_factory=list)
    extra_hosts: list[str] | None = None
    module_id: str = ""
    boundary_fingerprint: str = ""
    image_version: str = "local"
    image_id: str = ""
    run_user: str = "1000:1000"
    read_only_root: bool = True
    memory: str = "512m"
    cpus: str = "1.0"
    pids_limit: int = 256
    module_mount_root: str = ""
    keep_alive: bool = False
    labels: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ContainerResult:
    container_id: str
    name: str
    status: ContainerStatus
    network_mode: NetworkMode
    health: str = "unknown"
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class ContainerRunner(Protocol):
    def readiness(self) -> None:
        ...

    def create(self, request: ContainerRequest) -> ContainerResult:
        ...

    def start(self, container_id: str) -> ContainerResult:
        ...

    def stop(self, container_id: str) -> ContainerResult:
        ...

    def wait(self, container_id: str, timeout_seconds: int) -> ContainerResult:
        ...

    def inspect(self, container_id: str) -> ContainerResult:
        ...

    def collect_logs(self, container_id: str) -> list[str]:
        ...

    def remove(self, container_id: str) -> None:
        ...

    def exec(
        self,
        container_id: str,
        command: list[str],
        *,
        timeout_seconds: int,
        environment: dict[str, str] | None = None,
    ) -> ContainerResult:
        ...

    def find_by_name(self, name: str) -> ContainerResult | None:
        ...

    def rebuild_request_from_inspect(self, container_id: str) -> ContainerRequest | None:
        ...

    def get_stored_request(self, container_id: str) -> ContainerRequest | None:
        ...

    def list_by_module_labels(
        self,
        project_label: str,
        module_id: str,
        owner_namespace: str,
    ) -> list[tuple[str, ContainerRequest, ContainerResult]]:
        ...


_SENSITIVE_DIR_NAMES = frozenset({".git", ".ssh", ".docker"})
_SENSITIVE_TARGETS = frozenset({"/proc", "/sys", "/dev", "/etc", "/var/run/docker.sock"})


def _is_subpath(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _log_mount_rejected(
    mount: ContainerMount,
    request: ContainerRequest | None,
    reason: str,
) -> None:
    logger.info(
        "container_mount_rejected",
        extra={
            "action": "container_mount_rejected",
            "status": "rejected",
            "detail": {
                "role": request.role if request else "agent",
                "source": str(mount.source),
                "target": mount.target,
                "reason": reason,
            },
        },
    )


def _validate_agent_target(mount: ContainerMount) -> None:
    target_lower = mount.target.lower()
    for sensitive in _SENSITIVE_TARGETS:
        if target_lower == sensitive or target_lower.startswith(f"{sensitive}/"):
            _log_mount_rejected(mount, None, f"sensitive target: {mount.target}")
            raise ValueError(f"Agent container must not mount sensitive target: {mount.target}")


def _validate_agent_mount(
    mount: ContainerMount,
    request: ContainerRequest,
    workspace_root: Path | None,
) -> None:
    try:
        resolved_source = mount.source.resolve()
    except OSError:
        resolved_source = mount.source

    if workspace_root is not None:
        try:
            if resolved_source == workspace_root.resolve():
                _log_mount_rejected(mount, request, "workspace root")
                raise ValueError("Agent container must not mount workspace root")
        except OSError:
            pass

    if resolved_source.anchor == str(resolved_source):
        _log_mount_rejected(mount, request, "host root")
        raise ValueError("Agent container must not mount host root")

    home_dir = Path.home()
    try:
        if resolved_source == home_dir or any(
            resolved_source == (home_dir / directory).resolve()
            for directory in _SENSITIVE_DIR_NAMES
        ):
            _log_mount_rejected(mount, request, f"sensitive path: {mount.source}")
            raise ValueError(f"Agent container must not mount sensitive path: {mount.source}")
    except OSError:
        pass

    if workspace_root is not None:
        try:
            if resolved_source == workspace_root.resolve() / ".git":
                _log_mount_rejected(mount, request, f"sensitive path: {mount.source}")
                raise ValueError(f"Agent container must not mount sensitive path: {mount.source}")
        except OSError:
            pass

    allowed = any(
        resolved_source == Path(root).resolve()
        or _is_subpath(resolved_source, Path(root).resolve())
        for root in request.allowed_mount_roots
    )
    if not allowed:
        _log_mount_rejected(
            mount,
            request,
            f"not in allowed_mount_roots: {mount.source}",
        )
        raise ValueError(
            f"Agent container mount source {mount.source} is not in allowed_mount_roots"
        )


def validate_container_request(
    request: ContainerRequest,
    *,
    workspace_root: str | Path | None = None,
) -> NetworkMode:
    """Validate request safety for both production and test-only runners."""
    if request.network_mode not in {"bridge", "none"}:
        raise ValueError("Container network_mode must be bridge or none")
    for mount in request.mounts:
        if not mount.target.startswith("/"):
            raise ValueError("Container mount target must be absolute")
        if not str(mount.source).strip():
            raise ValueError("Container mount source is required")
    if request.privileged:
        raise ValueError("Container must not be privileged")
    if request.timeout_seconds <= 0 or request.timeout_seconds > 3600:
        raise ValueError("Container timeout_seconds must be between 1 and 3600")
    if request.role == "agent" and not request.allowed_mount_roots:
        logger.info(
            "container_mount_rejected",
            extra={
                "action": "container_mount_rejected",
                "status": "rejected",
                "detail": {
                    "role": request.role,
                    "reject_reason": "allowed_mount_roots_empty",
                },
            },
        )
        raise ValueError("Agent container allowed_mount_roots must not be empty")

    resolved_workspace = Path(workspace_root).resolve() if workspace_root is not None else None
    for mount in request.mounts:
        if request.role == "agent":
            _validate_agent_target(mount)
        source_text = mount.source.as_posix().lower()
        target_text = mount.target.lower()
        if source_text.endswith("/var/run/docker.sock") or target_text == "/var/run/docker.sock":
            raise ValueError("Docker socket mount is not allowed")
        if request.role == "agent":
            _validate_agent_mount(mount, request, resolved_workspace)
        logger.info(
            "container_mount_allowed",
            extra={
                "action": "container_mount_allowed",
                "status": "completed",
                "detail": {
                    "role": request.role,
                    "source": str(mount.source),
                    "target": mount.target,
                    "readonly": mount.readonly,
                },
            },
        )
    return request.network_mode  # type: ignore[return-value]


def _format_bind_mount(mount: ContainerMount) -> str:
    source = mount.source.resolve()
    if mount.readonly:
        return f"type=bind,src={source},dst={mount.target},readonly"
    return f"type=bind,src={source},dst={mount.target}"


@dataclass
class _OperationLogState:
    container_id: str | None
    name: str | None
    exit_code: int | None = None
    timed_out: bool = False
    owner_label: str | None = None


def _stream_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _normalized_cli_error(stderr: str) -> str:
    return stderr.strip().lower()


def _is_container_not_found_error(stderr: str) -> bool:
    detail = _normalized_cli_error(stderr)
    direct_prefixes = (
        "error: no such container:",
        "error: no such object:",
    )
    if detail.startswith(direct_prefixes):
        return True
    daemon_prefixes = (
        "error response from daemon:",
        "docker: error response from daemon:",
    )
    return detail.startswith(daemon_prefixes) and (
        "no such container:" in detail or "no such object:" in detail
    )


def _is_runtime_unavailable_error(stderr: str) -> bool:
    detail = _normalized_cli_error(stderr)
    prefixes = (
        "cannot connect to the docker daemon",
        "docker: cannot connect to the docker daemon",
        "error during connect:",
        "docker: error during connect:",
    )
    if detail.startswith(prefixes):
        return True
    if not _is_daemon_error_envelope(stderr):
        return False
    return any(
        marker in detail
        for marker in (
            "connect: connection refused",
            "docker daemon is not running",
            "failed to connect to the docker api",
        )
    )


def _is_daemon_error_envelope(stderr: str) -> bool:
    detail = _normalized_cli_error(stderr)
    return detail.startswith(
        (
            "error response from daemon:",
            "docker: error response from daemon:",
        )
    )


class LocalContainerRuntimeRunner:
    """Execute every container operation through an explicit Docker CLI."""

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        executable: str = "docker",
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.executable = executable
        self._requests: dict[str, ContainerRequest] = {}

    @contextmanager
    def _operation(
        self,
        operation: str,
        *,
        container_id: str | None = None,
        name: str | None = None,
        owner_label: str | None = None,
    ) -> Iterator[_OperationLogState]:
        started_at = monotonic()
        state = _OperationLogState(
            container_id=container_id,
            name=name,
            owner_label=owner_label,
        )
        self._log_operation("started", operation, state, None, 0)
        try:
            yield state
        except ContainerRuntimeOperationError as exc:
            failed_state = _OperationLogState(
                container_id=exc.container_id or state.container_id,
                name=exc.name or state.name,
                exit_code=exc.exit_code,
                timed_out=exc.timed_out,
                owner_label=state.owner_label,
            )
            self._log_operation(
                "failed",
                operation,
                failed_state,
                exc.error_code,
                int((monotonic() - started_at) * 1000),
            )
            raise
        except Exception as exc:
            self._log_operation(
                "failed",
                operation,
                state,
                getattr(exc, "error_code", "container_operation_failed"),
                int((monotonic() - started_at) * 1000),
            )
            raise
        else:
            self._log_operation(
                "completed",
                operation,
                state,
                None,
                int((monotonic() - started_at) * 1000),
            )

    @staticmethod
    def _log_operation(
        status: str,
        operation: str,
        state: _OperationLogState,
        error_code: str | None,
        duration_ms: int,
    ) -> None:
        detail: dict[str, object] = {
            "operation": operation,
            "container_id": state.container_id,
            "name": state.name,
            "error_code": error_code,
            "exit_code": state.exit_code,
            "timed_out": state.timed_out,
            "duration_ms": duration_ms,
        }
        if state.owner_label is not None:
            detail["owner_label"] = state.owner_label
        logger.info(
            "container_runtime_operation",
            extra={
                "action": "container_runtime_operation",
                "status": status,
                "detail": detail,
            },
        )

    def _run_process(
        self,
        command: list[str],
        *,
        operation: str,
        timeout: int,
        container_id: str | None = None,
        name: str | None = None,
        failure_type: type[ContainerRuntimeOperationError] = ContainerCommandFailedError,
        allow_command_failure: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        if timeout <= 0:
            raise ContainerOperationTimeoutError(
                operation=operation,
                container_id=container_id,
                name=name,
                timed_out=True,
            )
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ContainerOperationTimeoutError(
                operation=operation,
                container_id=container_id,
                name=name,
                stdout=_stream_text(exc.stdout),
                stderr=_stream_text(exc.stderr),
                timed_out=True,
            ) from exc
        except OSError as exc:
            raise ContainerRuntimeUnavailableError(
                str(exc),
                operation=operation,
                container_id=container_id,
                name=name,
            ) from exc

        stdout = result.stdout or ""
        stderr = result.stderr or ""
        if result.returncode != 0 and _is_runtime_unavailable_error(stderr):
            raise ContainerRuntimeUnavailableError(
                stderr.strip() or stdout.strip(),
                operation=operation,
                container_id=container_id,
                name=name,
                exit_code=int(result.returncode),
                stdout=stdout,
                stderr=stderr,
            )
        if result.returncode != 0 and _is_container_not_found_error(stderr):
            raise ContainerNotFoundError(
                stderr.strip() or stdout.strip(),
                operation=operation,
                container_id=container_id,
                name=name,
                exit_code=int(result.returncode),
                stdout=stdout,
                stderr=stderr,
            )
        if (
            result.returncode != 0
            and allow_command_failure
            and _is_daemon_error_envelope(stderr)
        ):
            raise ContainerCommandFailedError(
                stderr.strip(),
                operation=operation,
                container_id=container_id,
                name=name,
                exit_code=int(result.returncode),
                stdout=stdout,
                stderr=stderr,
            )
        if result.returncode != 0 and not allow_command_failure:
            raise failure_type(
                stderr.strip() or stdout.strip(),
                operation=operation,
                container_id=container_id,
                name=name,
                exit_code=int(result.returncode),
                stdout=stdout,
                stderr=stderr,
            )
        return result

    def readiness(self) -> None:
        """Fail closed unless the Docker CLI can reach its daemon."""
        with self._operation("readiness") as state:
            result = self._run_process(
                [self.executable, "info", "--format", "{{.ServerVersion}}"],
                operation="readiness",
                timeout=5,
                failure_type=ContainerRuntimeUnavailableError,
            )
            state.exit_code = int(result.returncode)

    def build_create_command(self, request: ContainerRequest) -> list[str]:
        validate_container_request(request, workspace_root=self.workspace_root)
        image = require_immutable_image_reference(request.image)
        command = [
            self.executable,
            "create",
            "--pull",
            "never",
            "--name",
            request.name,
            "--network",
            request.network_mode,
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(request.pids_limit),
            "--memory",
            request.memory,
            "--cpus",
            request.cpus,
        ]
        if request.read_only_root:
            command.extend(
                [
                    "--read-only",
                    "--tmpfs",
                    "/tmp:rw,noexec,nosuid,size=64m",
                ]
            )
        if request.run_user:
            command.extend(["--user", request.run_user])
        for key, value in sorted(request.environment.items()):
            command.extend(["--env", f"{key}={value}"])
        for label_key, label_value in sorted(request.labels.items()):
            command.extend(["--label", f"{label_key}={label_value}"])
        for mount in request.mounts:
            command.extend(["--mount", _format_bind_mount(mount)])
        for host_mapping in request.extra_hosts or []:
            command.extend(["--add-host", host_mapping])
        if request.health_check:
            command.extend(["--health-cmd", " ".join(request.health_check)])
        command.extend(["--stop-timeout", str(request.timeout_seconds)])
        command.append(image)
        command.extend(request.command)
        return command

    def _inspect_data(
        self,
        container_id: str,
        *,
        operation: str,
    ) -> dict[str, object]:
        from bridle.agent.container.docker_inspect import parse_docker_inspect_json

        result = self._run_process(
            [
                self.executable,
                "inspect",
                "--format",
                "{{json .}}",
                container_id,
            ],
            operation=operation,
            timeout=30,
            container_id=container_id,
            failure_type=ContainerInspectFailedError,
        )
        try:
            return parse_docker_inspect_json(result.stdout)
        except (TypeError, ValueError) as exc:
            raise ContainerInspectFailedError(
                str(exc),
                operation=operation,
                container_id=container_id,
                exit_code=int(result.returncode),
                stdout=result.stdout,
                stderr=result.stderr,
            ) from exc

    @staticmethod
    def _request_from_inspect_payload(
        data: dict[str, object],
        *,
        operation: str,
        container_id: str,
    ) -> ContainerRequest:
        from bridle.agent.container.docker_inspect import request_from_inspect_data

        try:
            request = request_from_inspect_data(data)
        except (TypeError, ValueError) as exc:
            raise ContainerInspectFailedError(
                str(exc),
                operation=operation,
                container_id=container_id,
            ) from exc
        if request is None:
            raise ContainerInspectFailedError(
                "inspect payload did not contain a request",
                operation=operation,
                container_id=container_id,
            )
        return request

    @staticmethod
    def _result_from_inspect_data(
        data: dict[str, object],
        *,
        requested_id: str,
    ) -> ContainerResult:
        config = data.get("Config")
        config_data = config if isinstance(config, dict) else {}
        host_config = data.get("HostConfig")
        host_data = host_config if isinstance(host_config, dict) else {}
        state = data.get("State")
        state_data = state if isinstance(state, dict) else {}

        raw_status = str(state_data.get("Status") or "").lower()
        try:
            exit_code = int(state_data["ExitCode"]) if "ExitCode" in state_data else None
        except (TypeError, ValueError):
            exit_code = None
        if raw_status == "created":
            status: ContainerStatus = "created"
            health = "starting"
        elif raw_status == "running":
            status = "running"
            health_data = state_data.get("Health")
            health_mapping = health_data if isinstance(health_data, dict) else {}
            health = str(health_mapping.get("Status") or "healthy")
        elif raw_status == "exited" and exit_code == 0:
            status = "stopped"
            health = "stopped"
        else:
            status = "failed"
            health = raw_status or "unknown"

        network_mode = str(host_data.get("NetworkMode") or "bridge")
        name = str(data.get("Name") or config_data.get("Hostname") or "").lstrip("/")
        return ContainerResult(
            container_id=str(data.get("Id") or requested_id),
            name=name,
            status=status,
            network_mode="none" if network_mode == "none" else "bridge",
            health=health,
            exit_code=exit_code,
        )

    def create(self, request: ContainerRequest) -> ContainerResult:
        with self._operation("create", name=request.name) as state:
            command = self.build_create_command(request)
            created = self._run_process(
                command,
                operation="create",
                timeout=120,
                name=request.name,
            )
            container_id = next(
                (line.strip() for line in created.stdout.splitlines() if line.strip()),
                "",
            )
            if not container_id:
                raise ContainerCommandFailedError(
                    "runtime returned no container id",
                    operation="create",
                    name=request.name,
                    exit_code=int(created.returncode),
                    stdout=created.stdout,
                    stderr=created.stderr,
                )
            data = self._inspect_data(container_id, operation="create")
            result = self._result_from_inspect_data(data, requested_id=container_id)
            self._requests[result.container_id] = request
            state.container_id = result.container_id
            state.exit_code = int(created.returncode)
            return result

    def start(self, container_id: str) -> ContainerResult:
        with self._operation("start", container_id=container_id) as state:
            started = self._run_process(
                [self.executable, "start", container_id],
                operation="start",
                timeout=120,
                container_id=container_id,
            )
            data = self._inspect_data(container_id, operation="start")
            result = replace(
                self._result_from_inspect_data(data, requested_id=container_id),
                started_at=datetime.now(UTC),
            )
            state.container_id = result.container_id
            state.name = result.name
            state.exit_code = int(started.returncode)
            return result

    def inspect(self, container_id: str) -> ContainerResult:
        with self._operation("inspect", container_id=container_id) as state:
            data = self._inspect_data(container_id, operation="inspect")
            result = self._result_from_inspect_data(data, requested_id=container_id)
            state.container_id = result.container_id
            state.name = result.name
            state.exit_code = 0
            return result

    def stop(self, container_id: str) -> ContainerResult:
        with self._operation("stop", container_id=container_id) as state:
            stopped = self._run_process(
                [self.executable, "stop", "-t", "1", container_id],
                operation="stop",
                timeout=30,
                container_id=container_id,
            )
            data = self._inspect_data(container_id, operation="stop")
            result = replace(
                self._result_from_inspect_data(data, requested_id=container_id),
                finished_at=datetime.now(UTC),
            )
            if result.status == "running":
                raise ContainerCommandFailedError(
                    "container remained running after stop",
                    operation="stop",
                    container_id=result.container_id,
                    name=result.name,
                    exit_code=int(stopped.returncode),
                    stdout=stopped.stdout,
                    stderr=stopped.stderr,
                )
            state.container_id = result.container_id
            state.name = result.name
            state.exit_code = int(stopped.returncode)
            return result

    def wait(self, container_id: str, timeout_seconds: int) -> ContainerResult:
        with self._operation("wait", container_id=container_id) as state:
            waited = self._run_process(
                [self.executable, "wait", container_id],
                operation="wait",
                timeout=timeout_seconds,
                container_id=container_id,
            )
            try:
                exit_code = int(waited.stdout.strip())
            except ValueError as exc:
                raise ContainerCommandFailedError(
                    "runtime returned an invalid exit code",
                    operation="wait",
                    container_id=container_id,
                    exit_code=int(waited.returncode),
                    stdout=waited.stdout,
                    stderr=waited.stderr,
                ) from exc
            data = self._inspect_data(container_id, operation="wait")
            inspected = self._result_from_inspect_data(data, requested_id=container_id)
            result = replace(
                inspected,
                status="stopped" if exit_code == 0 else "failed",
                health="stopped" if exit_code == 0 else "failed",
                exit_code=exit_code,
                finished_at=datetime.now(UTC),
            )
            state.container_id = result.container_id
            state.name = result.name
            state.exit_code = exit_code
            return result

    def collect_logs(self, container_id: str) -> list[str]:
        with self._operation("logs", container_id=container_id) as state:
            result = self._run_process(
                [self.executable, "logs", container_id],
                operation="logs",
                timeout=120,
                container_id=container_id,
                failure_type=ContainerLogsFailedError,
            )
            state.exit_code = int(result.returncode)
            return [
                line
                for stream in (result.stdout, result.stderr)
                for line in stream.splitlines()
                if line
            ]

    def remove(self, container_id: str) -> None:
        with self._operation("remove", container_id=container_id) as state:
            result = self._run_process(
                [self.executable, "rm", "-f", container_id],
                operation="remove",
                timeout=120,
                container_id=container_id,
            )
            state.exit_code = int(result.returncode)
            self._requests.pop(container_id, None)

    def exec(
        self,
        container_id: str,
        command: list[str],
        *,
        timeout_seconds: int,
        environment: dict[str, str] | None = None,
    ) -> ContainerResult:
        with self._operation("exec", container_id=container_id) as state:
            runtime_command = [self.executable, "exec"]
            for key, value in sorted((environment or {}).items()):
                runtime_command.extend(["-e", f"{key}={value}"])
            runtime_command.extend([container_id, *command])
            executed = self._run_process(
                runtime_command,
                operation="exec",
                timeout=timeout_seconds,
                container_id=container_id,
                allow_command_failure=True,
            )
            request = self._requests.get(container_id)
            exit_code = int(executed.returncode)
            state.exit_code = exit_code
            state.name = request.name if request is not None else None
            return ContainerResult(
                container_id=container_id,
                name=request.name if request is not None else "",
                status="running",
                network_mode=(
                    "none"
                    if request is None or request.network_mode == "none"
                    else "bridge"
                ),
                health="healthy" if exit_code == 0 else "failed",
                stdout=executed.stdout,
                stderr=executed.stderr,
                exit_code=exit_code,
                finished_at=datetime.now(UTC),
            )

    def find_by_name(self, name: str) -> ContainerResult | None:
        with self._operation("find", name=name) as state:
            found = self._run_process(
                [
                    self.executable,
                    "ps",
                    "-aq",
                    "--filter",
                    f"name=^{name}$",
                    "--filter",
                    "status=running",
                ],
                operation="find",
                timeout=30,
                name=name,
            )
            state.exit_code = int(found.returncode)
            container_id = next(
                (line.strip() for line in found.stdout.splitlines() if line.strip()),
                "",
            )
            if not container_id:
                return None
            data = self._inspect_data(container_id, operation="find")
            result = self._result_from_inspect_data(data, requested_id=container_id)
            state.container_id = result.container_id
            state.name = result.name
            return result

    def rebuild_request_from_inspect(self, container_id: str) -> ContainerRequest | None:
        with self._operation("inspect_request", container_id=container_id) as state:
            data = self._inspect_data(container_id, operation="inspect_request")
            request = self._request_from_inspect_payload(
                data,
                operation="inspect_request",
                container_id=container_id,
            )
            state.container_id = str(data.get("Id") or container_id)
            state.name = request.name
            state.exit_code = 0
            return request

    def get_stored_request(self, container_id: str) -> ContainerRequest | None:
        return self.rebuild_request_from_inspect(container_id)

    def list_by_module_labels(
        self,
        project_label: str,
        module_id: str,
        owner_namespace: str,
    ) -> list[tuple[str, ContainerRequest, ContainerResult]]:
        owner_log_label = hashlib.sha256(
            owner_namespace.encode("utf-8")
        ).hexdigest()[:16]
        with self._operation("list", owner_label=owner_log_label) as state:
            if not owner_namespace.strip():
                raise ValueError("owner_namespace_required")
            listed = self._run_process(
                [
                    self.executable,
                    "ps",
                    "-aq",
                    "--filter",
                    f"label=bridle.module={module_id}",
                    "--filter",
                    f"label=bridle.project={project_label}",
                    "--filter",
                    f"label=bridle.owner={owner_namespace}",
                ],
                operation="list",
                timeout=30,
            )
            state.exit_code = int(listed.returncode)
            matches: list[tuple[str, ContainerRequest, ContainerResult]] = []
            for container_id in (
                line.strip() for line in listed.stdout.splitlines() if line.strip()
            ):
                data = self._inspect_data(container_id, operation="list")
                request = self._request_from_inspect_payload(
                    data,
                    operation="list",
                    container_id=container_id,
                )
                result = self._result_from_inspect_data(
                    data,
                    requested_id=container_id,
                )
                matches.append((result.container_id, request, result))
            return matches

    def exists(self, container_id: str) -> bool:
        try:
            self.inspect(container_id)
        except ContainerNotFoundError:
            return False
        return True
