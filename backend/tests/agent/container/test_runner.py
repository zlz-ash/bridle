"""Tests for agent container runner abstractions."""
from __future__ import annotations

import hashlib
import json
import logging
import subprocess
from pathlib import Path

import pytest

from bridle.agent.container.container_identity import validate_container_identity
from bridle.agent.container.docker_inspect import request_from_inspect_data
from bridle.agent.container.runner import (
    ContainerCommandFailedError,
    ContainerInspectFailedError,
    ContainerLogsFailedError,
    ContainerMount,
    ContainerNotFoundError,
    ContainerOperationTimeoutError,
    ContainerRequest,
    ContainerRuntimeOperationError,
    ContainerRuntimeUnavailableError,
    LocalContainerRuntimeRunner,
)
from bridle.agent.container.runner_factory import resolve_container_runner
from tests.helpers.container_runner import FakeContainerRunner

IMAGE_ID = f"sha256:{'a' * 64}"


def _agent_request(workspace_dir: Path, **overrides) -> ContainerRequest:
    defaults = dict(
        name="agent-run-1",
        image=IMAGE_ID,
        network_mode="none",
        mounts=[ContainerMount(source=workspace_dir, target="/container", readonly=False)],
        environment={"BRIDLE_RUN_ID": "run-1"},
        command=["bridle-agent"],
        role="agent",
        allowed_mount_roots=[str(workspace_dir)],
        module_id="mod-a",
        boundary_fingerprint="fp-1",
        image_version="local",
    )
    defaults.update(overrides)
    return ContainerRequest(**defaults)


class TestFakeContainerRunner:
    def test_records_container_lifecycle(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        workspace_dir = test_workspace / ".bridle" / "runtime" / "candidates" / "run-1"
        workspace_dir.mkdir(parents=True)
        request = _agent_request(workspace_dir)

        created = runner.create(request)
        started = runner.start(created.container_id)
        inspected = runner.inspect(created.container_id)

        assert created.container_id == "fake-container-1"
        assert started.status == "running"
        assert inspected.health == "healthy"
        assert inspected.network_mode == "none"
        assert runner.collect_logs(created.container_id) == ["created agent-run-1", "started fake-container-1"]

    def test_exec_records_command(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        workspace_dir = test_workspace / ".bridle" / "runtime" / "candidates" / "run-1"
        workspace_dir.mkdir(parents=True)
        created = runner.create(_agent_request(workspace_dir))
        runner.start(created.container_id)
        result = runner.exec(created.container_id, ["python", "-m", "pytest"], timeout_seconds=30)
        assert result.exit_code == 0
        assert "exec:python -m pytest" in runner.collect_logs(created.container_id)[-1]

    def test_rejects_host_network(self) -> None:
        runner = FakeContainerRunner()
        with pytest.raises(ValueError, match="bridge or none"):
            runner.create(ContainerRequest(name="bad", image="img", network_mode="host"))

    def test_rejects_node_with_empty_allowlist(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        workspace_dir = test_workspace / ".bridle" / "runtime" / "candidates" / "run-1"
        workspace_dir.mkdir(parents=True)
        with pytest.raises(ValueError, match="allowed_mount_roots must not be empty"):
            runner.create(
                ContainerRequest(
                    name="bad",
                    image="img",
                    mounts=[ContainerMount(source=workspace_dir, target="/container", readonly=False)],
                    role="agent",
                    allowed_mount_roots=[],
                )
            )

    def test_rejects_workspace_root_mount(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        with pytest.raises(ValueError, match="workspace root"):
            runner.create(
                ContainerRequest(
                    name="bad",
                    image="img",
                    mounts=[ContainerMount(source=test_workspace, target="/workspace", readonly=True)],
                    role="agent",
                    allowed_mount_roots=[str(test_workspace)],
                )
            )

    def test_rejects_docker_socket_mount(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        workspace_dir = test_workspace / ".bridle" / "runtime" / "candidates" / "run-1"
        workspace_dir.mkdir(parents=True)
        with pytest.raises(ValueError, match="Docker socket|sensitive target"):
            runner.create(
                ContainerRequest(
                    name="bad",
                    image="img",
                    mounts=[ContainerMount(source=Path("/var/run/docker.sock"), target="/var/run/docker.sock")],
                    role="agent",
                    allowed_mount_roots=[str(workspace_dir)],
                )
            )

    def test_local_runtime_builds_hardened_docker_command(self, test_workspace: Path) -> None:
        runner = LocalContainerRuntimeRunner(workspace_root=test_workspace, executable="docker")
        workspace_dir = test_workspace / ".bridle" / "runtime" / "candidates" / "run-1"
        workspace_dir.mkdir(parents=True)
        command = runner.build_create_command(_agent_request(workspace_dir, timeout_seconds=120))

        assert command[:6] == ["docker", "create", "--pull", "never", "--name", "agent-run-1"]
        assert "--network" in command
        assert "--network none" in " ".join(command)
        assert "--read-only" in command
        assert "--cap-drop" in command
        assert "--security-opt" in command
        assert "--pids-limit" in command
        assert "--memory" in command
        assert "--cpus" in command
        assert "--privileged" not in command
        assert IMAGE_ID in command
        assert "--user 1000:1000" in " ".join(command)

    def test_missing_docker_runtime_reports_unavailable(self, test_workspace: Path) -> None:
        runner = LocalContainerRuntimeRunner(
            workspace_root=test_workspace,
            executable="bridle-missing-docker-for-test",
        )
        workspace_dir = test_workspace / ".bridle" / "runtime" / "candidates" / "run-1"
        workspace_dir.mkdir(parents=True)
        with pytest.raises(ContainerRuntimeUnavailableError) as exc_info:
            runner.create(
                ContainerRequest(
                    name="agent-run-1",
                    image=IMAGE_ID,
                    mounts=[ContainerMount(source=workspace_dir, target="/container", readonly=False)],
                    role="agent",
                    allowed_mount_roots=[str(workspace_dir)],
                )
            )
        assert exc_info.value.error_code == "container_runtime_unavailable"
        assert exc_info.value.operation == "create"
        assert exc_info.value.name == "agent-run-1"
        assert exc_info.value.exit_code is None
        assert exc_info.value.timed_out is False

    def test_create_command_includes_labels(self, test_workspace: Path) -> None:
        runner = LocalContainerRuntimeRunner(workspace_root=test_workspace, executable="docker")
        workspace_dir = test_workspace / ".bridle" / "runtime" / "candidates" / "run-1"
        workspace_dir.mkdir(parents=True)
        labels = {"bridle.module": "mod-a", "bridle.project": "abc123"}
        command = runner.build_create_command(
            _agent_request(workspace_dir, labels=labels)
        )
        assert "bridle.module=mod-a" in " ".join(command)

    def test_bind_mount_format_uses_readonly_flag_not_rw_suffix(self, test_workspace: Path) -> None:
        runner = LocalContainerRuntimeRunner(workspace_root=test_workspace, executable="docker")
        rw_dir = test_workspace / "slot-rw"
        ro_dir = test_workspace / "slot-ro"
        rw_dir.mkdir(parents=True)
        ro_dir.mkdir(parents=True)
        request = _agent_request(
            rw_dir,
            mounts=[
                ContainerMount(source=rw_dir, target="/workspace/project", readonly=False),
                ContainerMount(source=ro_dir, target="/workspace/baseline", readonly=True),
            ],
            allowed_mount_roots=[str(rw_dir), str(ro_dir)],
        )
        command = runner.build_create_command(request)
        mounts = [part for idx, part in enumerate(command) if command[idx - 1] == "--mount"]
        rw_mount = next(m for m in mounts if "/workspace/project" in m)
        ro_mount = next(m for m in mounts if "/workspace/baseline" in m)
        assert rw_mount.endswith("/workspace/project")
        assert ",rw" not in rw_mount
        assert not rw_mount.endswith(",readonly")
        assert ro_mount.endswith(",readonly")

    def test_list_by_module_labels(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        workspace_dir = test_workspace / ".bridle" / "runtime" / "modules" / "mod-a" / "_active"
        workspace_dir.mkdir(parents=True)
        owner_namespace = "app-owner-a"
        labels = {
            "bridle.project": "proj-1",
            "bridle.owner": owner_namespace,
            "bridle.module": "mod-a",
            "bridle.boundary_fp": "fp-1",
        }
        created = runner.create(
            _agent_request(workspace_dir, labels=labels, module_id="mod-a")
        )
        other = runner.create(
            _agent_request(
                workspace_dir,
                name="other-owner-container",
                labels={**labels, "bridle.owner": "app-owner-b"},
                module_id="mod-a",
            )
        )
        legacy = runner.create(
            _agent_request(
                workspace_dir,
                name="legacy-ownerless-container",
                labels={
                    key: value
                    for key, value in labels.items()
                    if key != "bridle.owner"
                },
                module_id="mod-a",
            )
        )
        for container in (created, other, legacy):
            runner.start(container.container_id)

        found = runner.list_by_module_labels(
            "proj-1",
            "mod-a",
            owner_namespace,
        )

        assert len(found) == 1
        assert found[0][0] == created.container_id

    def test_local_list_filters_exact_owner_and_logs_only_owner_label(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        raw_owner = "app-owner-raw-value"
        captured_commands: list[list[str]] = []
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")

        def successful(argv, **kwargs):
            captured_commands.append(list(argv))
            return subprocess.CompletedProcess(
                args=argv,
                returncode=0,
                stdout="",
                stderr="",
            )

        monkeypatch.setattr(subprocess, "run", successful)
        caplog.set_level(logging.INFO, logger="bridle")

        assert runner.list_by_module_labels("proj-1", "mod-a", raw_owner) == []

        assert captured_commands == [
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                "label=bridle.module=mod-a",
                "--filter",
                "label=bridle.project=proj-1",
                "--filter",
                f"label=bridle.owner={raw_owner}",
            ]
        ]
        records = [
            record
            for record in caplog.records
            if getattr(record, "action", None) == "container_runtime_operation"
            and getattr(record, "detail", {}).get("operation") == "list"
        ]
        assert [record.status for record in records] == ["started", "completed"]
        expected_owner_label = hashlib.sha256(
            raw_owner.encode("utf-8")
        ).hexdigest()[:16]
        assert {
            record.detail.get("owner_label")
            for record in records
        } == {expected_owner_label}
        serialized_records = "\n".join(
            f"{record.getMessage()} {record.__dict__!r}" for record in records
        )
        assert raw_owner not in serialized_records

    def test_local_list_failure_logs_owner_label_without_raw_namespace(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        raw_owner = "app-owner-failure-raw"
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")

        def unavailable(*args, **kwargs):
            raise OSError("docker unavailable")

        monkeypatch.setattr(subprocess, "run", unavailable)
        caplog.set_level(logging.INFO, logger="bridle")

        with pytest.raises(ContainerRuntimeUnavailableError):
            runner.list_by_module_labels("proj-1", "mod-a", raw_owner)

        records = [
            record
            for record in caplog.records
            if getattr(record, "action", None) == "container_runtime_operation"
            and getattr(record, "detail", {}).get("operation") == "list"
        ]
        assert [record.status for record in records] == ["started", "failed"]
        expected_owner_label = hashlib.sha256(
            raw_owner.encode("utf-8")
        ).hexdigest()[:16]
        assert {
            record.detail.get("owner_label")
            for record in records
        } == {expected_owner_label}
        serialized_records = "\n".join(
            f"{record.getMessage()} {record.__dict__!r}" for record in records
        )
        assert raw_owner not in serialized_records

    @pytest.mark.parametrize("raw_owner", ["", "   "])
    def test_list_rejects_empty_owner_namespace(
        self,
        raw_owner: str,
        test_workspace: Path,
    ) -> None:
        fake = FakeContainerRunner(workspace_root=test_workspace)
        local = LocalContainerRuntimeRunner(test_workspace, executable="docker")

        with pytest.raises(ValueError, match="owner_namespace_required"):
            fake.list_by_module_labels("proj-1", "mod-a", raw_owner)
        with pytest.raises(ValueError, match="owner_namespace_required"):
            local.list_by_module_labels("proj-1", "mod-a", raw_owner)

    def test_inspect_missing_container_raises_typed_error(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(workspace_root=test_workspace, executable="docker")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: subprocess.CompletedProcess(
                args=args[0],
                returncode=1,
                stdout="",
                stderr="Error: No such object: gone-container-id",
            ),
        )

        with pytest.raises(ContainerNotFoundError) as exc_info:
            runner.inspect("gone-container-id")

        assert exc_info.value.error_code == "container_not_found"
        assert exc_info.value.operation == "inspect"
        assert exc_info.value.container_id == "gone-container-id"
        assert exc_info.value.exit_code == 1
        assert exc_info.value.stderr == "Error: No such object: gone-container-id"


class TestContainerRunnerFactory:
    def test_explicit_test_runner_is_preserved(self, test_workspace: Path) -> None:
        explicit = FakeContainerRunner(test_workspace)
        assert (
            resolve_container_runner(test_workspace, runner=explicit)
            is explicit
        )

    def test_default_runner_is_real_local_runtime(self, test_workspace: Path) -> None:
        resolved = resolve_container_runner(test_workspace)
        assert isinstance(resolved, LocalContainerRuntimeRunner)
        assert resolved.executable == "docker"


def _invoke_runtime_operation(
    runner: LocalContainerRuntimeRunner,
    operation: str,
    request: ContainerRequest,
) -> object:
    if operation == "create":
        return runner.create(request)
    if operation == "start":
        return runner.start("container-1")
    if operation == "inspect":
        return runner.inspect("container-1")
    if operation == "stop":
        return runner.stop("container-1")
    if operation == "wait":
        return runner.wait("container-1", 30)
    if operation == "logs":
        return runner.collect_logs("container-1")
    if operation == "remove":
        return runner.remove("container-1")
    if operation == "find":
        return runner.find_by_name("agent-run-1")
    raise AssertionError(f"unknown operation: {operation}")


class TestLocalRuntimeFailures:
    @pytest.mark.parametrize(
        ("operation", "expected_error"),
        [
            ("create", ContainerCommandFailedError),
            ("start", ContainerCommandFailedError),
            ("inspect", ContainerInspectFailedError),
            ("stop", ContainerCommandFailedError),
            ("wait", ContainerCommandFailedError),
            ("logs", ContainerLogsFailedError),
            ("remove", ContainerCommandFailedError),
            ("find", ContainerCommandFailedError),
        ],
    )
    def test_non_zero_runtime_operations_raise_typed_failure(
        self,
        operation: str,
        expected_error: type[ContainerRuntimeOperationError],
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        workspace_dir = test_workspace / "candidate"
        workspace_dir.mkdir()
        request = _agent_request(workspace_dir)
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: subprocess.CompletedProcess(
                args=args[0],
                returncode=17,
                stdout="stdout detail",
                stderr="command rejected",
            ),
        )

        with pytest.raises(expected_error) as exc_info:
            _invoke_runtime_operation(runner, operation, request)

        error = exc_info.value
        assert error.operation == operation
        assert error.exit_code == 17
        assert error.stdout == "stdout detail"
        assert error.stderr == "command rejected"
        assert error.timed_out is False

    @pytest.mark.parametrize(
        "operation",
        ["create", "start", "inspect", "stop", "wait", "logs", "remove", "find"],
    )
    def test_missing_container_is_never_converted_to_success(
        self,
        operation: str,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        workspace_dir = test_workspace / "candidate"
        workspace_dir.mkdir()
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: subprocess.CompletedProcess(
                args=args[0],
                returncode=1,
                stdout="",
                stderr="Error: No such container: container-1",
            ),
        )

        with pytest.raises(ContainerNotFoundError):
            _invoke_runtime_operation(runner, operation, _agent_request(workspace_dir))

    @pytest.mark.parametrize(
        "operation",
        ["create", "start", "inspect", "stop", "wait", "logs", "remove", "find"],
    )
    def test_runtime_os_error_is_unavailable(
        self,
        operation: str,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        workspace_dir = test_workspace / "candidate"
        workspace_dir.mkdir()
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")

        def unavailable(*args, **kwargs):
            raise OSError("binary unavailable")

        monkeypatch.setattr(subprocess, "run", unavailable)
        with pytest.raises(ContainerRuntimeUnavailableError) as exc_info:
            _invoke_runtime_operation(runner, operation, _agent_request(workspace_dir))
        assert exc_info.value.operation == operation
        assert exc_info.value.error_code == "container_runtime_unavailable"

    @pytest.mark.parametrize(
        "operation",
        ["create", "start", "inspect", "stop", "wait", "logs", "remove", "find"],
    )
    def test_runtime_timeout_is_typed(
        self,
        operation: str,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        workspace_dir = test_workspace / "candidate"
        workspace_dir.mkdir()
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")

        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(
                cmd=args[0],
                timeout=kwargs["timeout"],
                output="partial stdout",
                stderr="partial stderr",
            )

        monkeypatch.setattr(subprocess, "run", timeout)
        with pytest.raises(ContainerOperationTimeoutError) as exc_info:
            _invoke_runtime_operation(runner, operation, _agent_request(workspace_dir))
        assert exc_info.value.operation == operation
        assert exc_info.value.timed_out is True
        assert exc_info.value.stdout == "partial stdout"
        assert exc_info.value.stderr == "partial stderr"

    def test_find_returns_none_only_for_successful_empty_result(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: subprocess.CompletedProcess(
                args=args[0],
                returncode=0,
                stdout="",
                stderr="",
            ),
        )
        assert runner.find_by_name("not-running") is None

    def test_inspect_invalid_json_is_typed_failure(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: subprocess.CompletedProcess(
                args=args[0],
                returncode=0,
                stdout="{invalid",
                stderr="",
            ),
        )
        with pytest.raises(ContainerInspectFailedError) as exc_info:
            runner.inspect("container-1")
        assert exc_info.value.error_code == "container_inspect_failed"

    def test_logs_empty_success_does_not_replay_cached_lines(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: subprocess.CompletedProcess(
                args=args[0],
                returncode=0,
                stdout="",
                stderr="",
            ),
        )
        assert runner.collect_logs("container-1") == []

    def test_exec_non_zero_test_exit_remains_a_result(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: subprocess.CompletedProcess(
                args=args[0],
                returncode=5,
                stdout="1 failed",
                stderr="",
            ),
        )
        result = runner.exec("container-1", ["pytest"], timeout_seconds=30)
        assert result.exit_code == 5
        assert result.health == "failed"
        assert result.stdout == "1 failed"

    @pytest.mark.parametrize(
        "stderr",
        [
            "application request failed: Connection refused",
            "application assertion: No such container: logical-resource",
        ],
    )
    def test_exec_user_stderr_markers_remain_a_result(
        self,
        stderr: str,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: subprocess.CompletedProcess(
                args=args[0],
                returncode=23,
                stdout="user command stdout",
                stderr=stderr,
            ),
        )

        result = runner.exec("container-1", ["test-command"], timeout_seconds=30)

        assert result.exit_code == 23
        assert result.stderr == stderr

    @pytest.mark.parametrize(
        ("stderr", "expected_error", "error_code"),
        [
            (
                "Error response from daemon: No such container: container-1",
                ContainerNotFoundError,
                "container_not_found",
            ),
            (
                "Error response from daemon: Container container-1 is not running",
                ContainerCommandFailedError,
                "container_command_failed",
            ),
            (
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                "Is the docker daemon running?",
                ContainerRuntimeUnavailableError,
                "container_runtime_unavailable",
            ),
            (
                "Error response from daemon: dial unix /var/run/docker.sock: "
                "connect: connection refused",
                ContainerRuntimeUnavailableError,
                "container_runtime_unavailable",
            ),
        ],
    )
    def test_exec_explicit_docker_errors_raise_typed_failure(
        self,
        stderr: str,
        expected_error: type[ContainerRuntimeOperationError],
        error_code: str,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: subprocess.CompletedProcess(
                args=args[0],
                returncode=1,
                stdout="",
                stderr=stderr,
            ),
        )

        with pytest.raises(expected_error) as exc_info:
            runner.exec("container-1", ["test-command"], timeout_seconds=30)

        assert exc_info.value.error_code == error_code
        assert exc_info.value.operation == "exec"
        assert exc_info.value.container_id == "container-1"

    def test_exec_os_error_is_runtime_unavailable(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")

        def unavailable(*args, **kwargs):
            raise OSError("docker executable unavailable")

        monkeypatch.setattr(subprocess, "run", unavailable)
        with pytest.raises(ContainerRuntimeUnavailableError) as exc_info:
            runner.exec("container-1", ["test-command"], timeout_seconds=30)
        assert exc_info.value.operation == "exec"
        assert exc_info.value.container_id == "container-1"

    def test_exec_timeout_is_typed(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")

        def timeout(*args, **kwargs):
            raise subprocess.TimeoutExpired(
                cmd=args[0],
                timeout=kwargs["timeout"],
                output="partial stdout",
                stderr="partial stderr",
            )

        monkeypatch.setattr(subprocess, "run", timeout)
        with pytest.raises(ContainerOperationTimeoutError) as exc_info:
            runner.exec("container-1", ["test-command"], timeout_seconds=30)
        assert exc_info.value.operation == "exec"
        assert exc_info.value.timed_out is True
        assert exc_info.value.stdout == "partial stdout"
        assert exc_info.value.stderr == "partial stderr"

    @pytest.mark.parametrize(
        ("operation", "payload"),
        [
            (
                "inspect_request",
                {"Config": [], "HostConfig": {}, "Mounts": []},
            ),
            (
                "list",
                {"Config": {}, "HostConfig": {}, "Mounts": [1]},
            ),
        ],
    )
    def test_invalid_inspect_shapes_are_wrapped_as_typed_failure(
        self,
        operation: str,
        payload: dict[str, object],
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")
        responses = iter(
            [
                subprocess.CompletedProcess(
                    args=["docker", "ps"],
                    returncode=0,
                    stdout="container-1\n",
                    stderr="",
                ),
                subprocess.CompletedProcess(
                    args=["docker", "inspect"],
                    returncode=0,
                    stdout=json.dumps(payload),
                    stderr="",
                ),
            ]
            if operation == "list"
            else [
                subprocess.CompletedProcess(
                    args=["docker", "inspect"],
                    returncode=0,
                    stdout=json.dumps(payload),
                    stderr="",
                )
            ]
        )
        with monkeypatch.context() as scoped_monkeypatch:
            scoped_monkeypatch.setattr(
                subprocess,
                "run",
                lambda *args, **kwargs: next(responses),
            )
            with pytest.raises(ContainerInspectFailedError) as exc_info:
                if operation == "list":
                    runner.list_by_module_labels(
                        "project-1",
                        "module-1",
                        "app-owner-1",
                    )
                else:
                    runner.rebuild_request_from_inspect("container-1")

        assert exc_info.value.error_code == "container_inspect_failed"
        assert exc_info.value.operation == operation
        assert exc_info.value.container_id == "container-1"

    def test_successful_operation_logs_started_then_completed_without_secrets(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")
        secret_argument = "argv-secret-value-7f31"
        secret_environment = "env-secret-value-2a91"
        captured_commands: list[list[str]] = []

        def successful(argv, **kwargs):
            captured_commands.append(list(argv))
            return subprocess.CompletedProcess(
                args=argv,
                returncode=0,
                stdout="ok",
                stderr="",
            )

        monkeypatch.setattr(subprocess, "run", successful)
        caplog.set_level(logging.INFO, logger="bridle")
        result = runner.exec(
            "container-1",
            ["test-command", secret_argument],
            timeout_seconds=30,
            environment={"SECRET_TOKEN": secret_environment},
        )

        assert result.exit_code == 0
        assert secret_argument in captured_commands[0]
        assert f"SECRET_TOKEN={secret_environment}" in captured_commands[0]
        records = [
            record
            for record in caplog.records
            if getattr(record, "action", None) == "container_runtime_operation"
            and getattr(record, "detail", {}).get("operation") == "exec"
        ]
        assert [record.status for record in records] == [
            "started",
            "completed",
        ]
        serialized_records = "\n".join(
            f"{record.getMessage()} {record.__dict__!r}" for record in records
        )
        assert secret_argument not in serialized_records
        assert secret_environment not in serialized_records

    def test_failed_operation_logs_started_then_failed_without_secrets(
        self,
        test_workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        runner = LocalContainerRuntimeRunner(test_workspace, executable="docker")
        secret_argument = "argv-secret-value-e8c4"
        secret_environment = "env-secret-value-bd12"
        captured_commands: list[list[str]] = []

        def failed(argv, **kwargs):
            captured_commands.append(list(argv))
            return subprocess.CompletedProcess(
                args=argv,
                returncode=1,
                stdout="",
                stderr=(
                    "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                    "Is the docker daemon running?"
                ),
            )

        monkeypatch.setattr(
            subprocess,
            "run",
            failed,
        )
        caplog.set_level(logging.INFO, logger="bridle")
        with pytest.raises(ContainerRuntimeUnavailableError):
            runner.exec(
                "container-1",
                ["test-command", secret_argument],
                timeout_seconds=30,
                environment={"SECRET_TOKEN": secret_environment},
            )

        assert secret_argument in captured_commands[0]
        assert f"SECRET_TOKEN={secret_environment}" in captured_commands[0]
        records = [
            record
            for record in caplog.records
            if getattr(record, "action", None) == "container_runtime_operation"
            and getattr(record, "detail", {}).get("operation") == "exec"
        ]
        assert [record.status for record in records] == [
            "started",
            "failed",
        ]
        failure_detail = records[-1].detail
        assert failure_detail["error_code"] == "container_runtime_unavailable"
        assert failure_detail["timed_out"] is False
        serialized_records = "\n".join(
            f"{record.getMessage()} {record.__dict__!r}" for record in records
        )
        assert secret_argument not in serialized_records
        assert secret_environment not in serialized_records


class TestInspectIdentity:
    def test_request_from_inspect_rebuilds_mount_readonly(self, test_workspace: Path) -> None:
        slot = test_workspace / "slot" / "baseline"
        slot.mkdir(parents=True)
        payload = {
            "Name": "/bridle-test",
            "Image": "sha256:abc123",
            "Config": {
                "Labels": {
                    "bridle.schema": "v1",
                    "bridle.project": "proj123",
                    "bridle.module": "mod-a",
                    "bridle.boundary_fp": "fp-1",
                    "bridle.image_version": "local",
                    "bridle.mount_id": "abcd",
                },
                "Cmd": ["python", "-m", "bridle.agent.container.entrypoint", "--keep-alive"],
                "User": "1000:1000",
            },
            "HostConfig": {"NetworkMode": "none", "ReadonlyRootfs": True},
            "Mounts": [
                {"Source": str(slot), "Destination": "/workspace/baseline", "RW": False},
            ],
        }
        rebuilt = request_from_inspect_data(payload)
        assert rebuilt is not None
        assert rebuilt.image_id == "sha256:abc123"
        assert rebuilt.run_user == "1000:1000"
        assert rebuilt.network_mode == "none"
        assert rebuilt.keep_alive is True
        assert rebuilt.read_only_root is True
        assert len(rebuilt.mounts) == 1
        assert rebuilt.mounts[0].readonly is True

    def test_validate_identity_rejects_boundary_mismatch(self, test_workspace: Path) -> None:
        workspace_dir = test_workspace / "ws"
        workspace_dir.mkdir(parents=True)
        mount = ContainerMount(source=workspace_dir, target="/workspace/project", readonly=False)
        base_labels = {
            "bridle.schema": "v1",
            "bridle.project": "proj",
            "bridle.module": "mod",
            "bridle.image_version": "local",
            "bridle.mount_id": "mount1",
        }
        expected = ContainerRequest(
            name="n1",
            image="img:1",
            network_mode="none",
            mounts=[mount],
            labels={**base_labels, "bridle.boundary_fp": "fp-a"},
            module_id="mod",
            boundary_fingerprint="fp-a",
            keep_alive=True,
        )
        actual = ContainerRequest(
            name="n1",
            image="img:1",
            network_mode="none",
            mounts=[mount],
            labels={**base_labels, "bridle.boundary_fp": "fp-b"},
            module_id="mod",
            boundary_fingerprint="fp-b",
            keep_alive=True,
        )
        errors = validate_container_identity(expected, actual)
        assert "label_mismatch:boundary_fp" in errors
