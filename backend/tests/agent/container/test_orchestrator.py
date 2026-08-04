"""Tests for agent container orchestration."""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from bridle.agent.container.active_slot import (
    ActiveSlotLayout,
    build_slot_mounts,
    prepare_active_slot,
    slot_allowed_mount_roots,
)
from bridle.agent.container.container_identity import (
    build_container_labels,
    owner_scoped_project_id,
)
from bridle.agent.container.lifecycle import ModuleContainerRegistry, build_module_container_name
from bridle.agent.container.orchestrator import ContainerOrchestrator, OrchestrationError
from bridle.agent.container.runner import (
    ContainerCommandFailedError,
    ContainerInspectFailedError,
    ContainerLogsFailedError,
    ContainerMount,
    ContainerOperationTimeoutError,
    ContainerRequest,
    ContainerRuntimeUnavailableError,
)
from tests.helpers.container_runner import FakeContainerRunner

OWNER_NAMESPACE = "test-orchestrator-owner"


def _project_id(test_workspace: Path) -> str:
    return owner_scoped_project_id(test_workspace, OWNER_NAMESPACE)


def _orchestrator(
    runner: FakeContainerRunner,
    test_workspace: Path,
) -> ContainerOrchestrator:
    return ContainerOrchestrator(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )


def _module_layout(
    test_workspace: Path,
    *,
    module_id: str = "mod-a",
    candidate_id: str = "c1",
) -> tuple[Path, str, Path]:
    module_root = test_workspace / ".bridle" / "runtime" / "modules" / module_id
    candidate_rel = f"candidates/{candidate_id}"
    candidate = module_root / candidate_rel
    candidate.mkdir(parents=True, exist_ok=True)
    (candidate / "diagnostics").mkdir(parents=True, exist_ok=True)
    return module_root, candidate_rel, candidate


def _module_request(
    test_workspace: Path,
    module_root: Path,
    *,
    fp: str = "fp-1",
    timeout_seconds: int = 60,
    module_id: str = "mod-a",
    candidate: Path | None = None,
) -> ContainerRequest:
    layout: ActiveSlotLayout | None = None
    if candidate is not None:
        layout = prepare_active_slot(
            module_root,
            candidate,
            project_root=test_workspace,
            candidate_rel=f"candidates/{candidate.name}",
            run_id="orch-test",
        )
    else:
        from bridle.agent.container.active_slot import active_slot_dir, slot_layout

        slot = active_slot_dir(module_root)
        slot.mkdir(parents=True, exist_ok=True)
        for name in ("project", "baseline", "contracts", "output", "diagnostics"):
            (slot / name).mkdir(parents=True, exist_ok=True)
        layout = slot_layout(slot)
    slot_mounts = build_slot_mounts(layout)
    labels = build_container_labels(
        project_root=test_workspace,
        owner_namespace=OWNER_NAMESPACE,
        module_id=module_id,
        boundary_fingerprint=fp,
        image_version="local",
        mounts=slot_mounts,
    )
    return ContainerRequest(
        name=build_module_container_name(
            project_root=test_workspace,
            owner_namespace=OWNER_NAMESPACE,
            module_id=module_id,
            boundary_fingerprint=fp,
            image_version="local",
        ),
        image="bridle-agent:local",
        network_mode="none",
        mounts=slot_mounts,
        role="agent",
        allowed_mount_roots=slot_allowed_mount_roots(layout),
        timeout_seconds=timeout_seconds,
        module_id=module_id,
        boundary_fingerprint=fp,
        image_version="local",
        module_mount_root=str(layout.slot_root),
        keep_alive=True,
        labels=labels,
    )


class TestContainerOrchestrator:
    @pytest.mark.parametrize(
        ("cleanup_mode", "resource_may_remain", "diagnostic_prefix"),
        [
            pytest.param(
                "stop_failed_remove_succeeded",
                False,
                "stop",
                id="stop-failed-remove-succeeded",
            ),
            pytest.param("remove_failed", True, "remove", id="remove-failed"),
        ],
    )
    def test_replacement_cleanup_error_has_stable_orchestration_contract(
        self,
        test_workspace: Path,
        caplog: pytest.LogCaptureFixture,
        cleanup_mode: str,
        resource_may_remain: bool,
        diagnostic_prefix: str,
    ) -> None:
        import logging

        class CleanupFailingRunner(FakeContainerRunner):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.create_calls = 0
                self.exec_calls = 0

            def create(self, request: ContainerRequest):
                self.create_calls += 1
                return super().create(request)

            def exec(
                self,
                container_id: str,
                command: list[str],
                *,
                timeout_seconds: int,
                environment: dict[str, str] | None = None,
            ):
                self.exec_calls += 1
                return super().exec(
                    container_id,
                    command,
                    timeout_seconds=timeout_seconds,
                    environment=environment,
                )

            def stop(self, container_id: str):
                if cleanup_mode == "stop_failed_remove_succeeded":
                    raise ContainerCommandFailedError(
                        "replacement stop denied",
                        operation="stop",
                        container_id=container_id,
                        exit_code=22,
                        stdout="stop-out",
                        stderr="stop-err",
                    )
                return super().stop(container_id)

            def remove(self, container_id: str) -> None:
                if cleanup_mode == "remove_failed":
                    raise ContainerCommandFailedError(
                        "replacement remove denied",
                        operation="remove",
                        container_id=container_id,
                        exit_code=23,
                        stdout="remove-out",
                        stderr="remove-err",
                    )
                super().remove(container_id)

        caplog.set_level(logging.INFO, logger="bridle")
        runner = CleanupFailingRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(
            test_workspace,
            candidate_id=f"cleanup-{cleanup_mode}",
        )
        request = _module_request(
            test_workspace,
            module_root,
            candidate=candidate,
        )
        first = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="initial",
            command=["echo", "initial"],
            diag_dir=candidate / "diagnostics",
        )
        registry_key = ModuleContainerRegistry.registry_key(
            project_id=_project_id(test_workspace),
            module_id=request.module_id,
            boundary_fingerprint=request.boundary_fingerprint,
            image_version=request.image_version,
        )
        original = orch.module_manager.registry.get(registry_key)
        assert original is not None
        caplog.clear()

        with pytest.raises(OrchestrationError) as exc_info:
            orch.run_module_exec(
                request,
                module_root=module_root,
                candidate_rel=candidate_rel,
                run_id="replacement",
                command=["echo", "replacement"],
                diag_dir=candidate / "diagnostics",
                replace_container=True,
            )

        error = exc_info.value
        assert error.error_code == "module_container_replacement_cleanup_failed"
        assert error.container_id == first.container_id
        assert error.execution_phase == "cleanup"
        assert error.execution_state == "failed_before_exec"
        assert error.side_effect_possible is True
        assert error.resource_may_remain is resource_may_remain
        assert error.secondary_error_code == (
            "module_container_replacement_cleanup_failed"
        )
        assert error.secondary_diagnostics is not None
        if diagnostic_prefix == "stop":
            assert error.secondary_diagnostics["stop_failed"] is True
        else:
            assert error.secondary_diagnostics["remove_outcome"] == "failed"
        assert error.secondary_diagnostics[f"{diagnostic_prefix}_error_code"] == (
            "container_command_failed"
        )
        assert error.detail["secondary_diagnostics"] == error.secondary_diagnostics
        assert error.detail.get("resource_may_remain", False) is resource_may_remain
        assert runner.create_calls == 1
        assert runner.exec_calls == 1
        assert orch.module_manager.registry.get(registry_key) is original
        assert original.state.value == "tainted"
        assert original.taint_reason == "replacement_cleanup_failed"
        assert not any(
            getattr(record, "action", None)
            in {
                "module_container_created",
                "module_container_reused",
                "container_module_exec_completed",
            }
            for record in caplog.records
            if record.name == "bridle"
        )

    def test_owner_mismatch_has_stable_orchestration_contract(
        self,
        test_workspace: Path,
    ) -> None:
        class CreateObservingRunner(FakeContainerRunner):
            create_calls = 0

            def create(self, request: ContainerRequest):
                self.create_calls += 1
                return super().create(request)

        runner = CreateObservingRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(
            test_workspace,
            candidate_id="owner-mismatch",
        )
        valid_request = _module_request(
            test_workspace,
            module_root,
            candidate=candidate,
        )
        request = replace(
            valid_request,
            labels={
                **valid_request.labels,
                "bridle.owner": "different-owner",
            },
        )

        with pytest.raises(OrchestrationError) as exc_info:
            orch.run_module_exec(
                request,
                module_root=module_root,
                candidate_rel=candidate_rel,
                run_id="owner-mismatch",
                command=["echo", "unreachable"],
                diag_dir=candidate / "diagnostics",
            )

        error = exc_info.value
        assert error.error_code == "container_owner_namespace_mismatch"
        assert error.execution_phase == "create"
        assert error.execution_state == "failed_before_exec"
        assert error.side_effect_possible is False
        assert error.container_id is None
        assert runner.create_calls == 0
        assert orch.module_manager.registry.records == {}
        assert orch.module_manager.registry.module_active_key == {}

    def test_run_and_wait_collects_logs_and_writes_diagnostics(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        workspace = test_workspace / ".bridle" / "runtime" / "container-workspaces" / "run-1"
        workspace.mkdir(parents=True)
        diag = workspace / "diagnostics"
        result = orch.run_and_wait(_module_request(test_workspace, workspace), diag_dir=diag)
        assert result.status == "stopped"
        assert result.health == "healthy"
        assert result.exit_code == 0
        assert (diag / "container.log").is_file()

    def test_run_and_wait_preserves_typed_logs_failure_fields(
        self,
        test_workspace: Path,
    ) -> None:
        class LogsFailingRunner(FakeContainerRunner):
            def collect_logs(self, container_id: str) -> list[str]:
                raise ContainerLogsFailedError(
                    "logs unavailable",
                    operation="logs",
                    container_id=container_id,
                    exit_code=19,
                    stdout="logs-out",
                    stderr="logs-err",
                )

        runner = LogsFailingRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        workspace = test_workspace / ".bridle" / "runtime" / "container-workspaces" / "logs-fail"
        workspace.mkdir(parents=True)
        diag = workspace / "diagnostics"

        with pytest.raises(OrchestrationError) as exc_info:
            orch.run_and_wait(
                _module_request(test_workspace, workspace),
                diag_dir=diag,
            )

        error = exc_info.value
        assert error.error_code == "container_logs_failed"
        assert error.operation == "logs"
        assert error.exit_code == 19
        assert error.stdout == "logs-out"
        assert error.stderr == "logs-err"
        assert error.timed_out is False
        assert error.detail["container_id"] == error.container_id
        assert (diag / "logs.error").is_file()

    def test_run_and_wait_cleans_container_when_create_inspect_fails(
        self,
        test_workspace: Path,
    ) -> None:
        class CreateInspectFailingRunner(FakeContainerRunner):
            failed_container_id: str | None = None

            def create(self, request: ContainerRequest):
                created = super().create(request)
                self.failed_container_id = created.container_id
                raise ContainerInspectFailedError(
                    "inspect after create failed",
                    operation="create",
                    container_id=created.container_id,
                    stderr="invalid inspect payload",
                )

        runner = CreateInspectFailingRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        workspace = test_workspace / ".bridle" / "runtime" / "container-workspaces" / "create-inspect-fail"
        workspace.mkdir(parents=True)

        with pytest.raises(OrchestrationError) as exc_info:
            orch.run_and_wait(
                _module_request(test_workspace, workspace),
                diag_dir=workspace / "diagnostics",
            )

        error = exc_info.value
        assert error.error_code == "container_inspect_failed"
        assert error.operation == "create"
        assert error.container_id == runner.failed_container_id
        assert error.side_effect_possible is True
        assert runner.failed_container_id is not None
        assert not runner.exists(runner.failed_container_id)

    def test_module_exec_does_not_convert_logs_failure_to_successful_log_line(
        self,
        test_workspace: Path,
    ) -> None:
        class LogsFailingRunner(FakeContainerRunner):
            def collect_logs(self, container_id: str) -> list[str]:
                raise ContainerLogsFailedError(
                    operation="logs",
                    container_id=container_id,
                    stderr="daemon unavailable",
                )

        runner = LogsFailingRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(
            test_workspace,
            candidate_id="logs-fail",
        )
        (candidate / "diagnostics" / "test-request.json").write_text(
            '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
            encoding="utf-8",
        )

        with pytest.raises(OrchestrationError) as exc_info:
            orch.run_module_exec(
                _module_request(
                    test_workspace,
                    module_root,
                    candidate=candidate,
                ),
                module_root=module_root,
                candidate_rel=candidate_rel,
                run_id="run-logs-fail",
                command=["echo", "one"],
                diag_dir=candidate / "diagnostics",
            )

        assert exc_info.value.error_code == "container_logs_failed"
        assert exc_info.value.stderr == "daemon unavailable"

    def test_typed_primary_failure_keeps_structured_cleanup_secondary(
        self,
        test_workspace: Path,
    ) -> None:
        class WaitAndRemoveFailingRunner(FakeContainerRunner):
            def wait(self, container_id: str, timeout_seconds: int):
                raise ContainerRuntimeUnavailableError(
                    "wait infrastructure failed",
                    operation="wait",
                    container_id=container_id,
                    stderr="wait-primary",
                )

            def remove(self, container_id: str) -> None:
                raise ContainerCommandFailedError(
                    "remove infrastructure failed",
                    operation="remove",
                    container_id=container_id,
                    exit_code=29,
                    stderr="remove-secondary",
                )

        runner = WaitAndRemoveFailingRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        workspace = test_workspace / ".bridle" / "runtime" / "container-workspaces" / "cleanup-fail"
        workspace.mkdir(parents=True)

        with pytest.raises(OrchestrationError) as exc_info:
            orch.run_and_wait(
                _module_request(test_workspace, workspace),
                diag_dir=workspace / "diagnostics",
            )

        error = exc_info.value
        assert error.error_code == "container_runtime_unavailable"
        assert error.operation == "wait"
        assert error.stderr == "wait-primary"
        assert error.retryable is True
        assert error.secondary_execution_phase == "cleanup"
        assert error.secondary_error_code == "container_cleanup_failed"
        assert error.secondary_diagnostics == {
            "container_id": error.container_id,
            "stop_failed": False,
            "remove_executed": True,
            "remove_outcome": "failed",
            "resource_may_remain": True,
            "remove_detail": (
                "error_code=container_command_failed operation=remove "
                "exit_code=29 stderr=remove-secondary"
            ),
            "remove_exit_code": 29,
            "remove_error_code": "container_command_failed",
            "remove_operation": "remove",
            "remove_stdout": "",
            "remove_stderr": "remove-secondary",
            "remove_timed_out": False,
        }

    def test_untyped_primary_failure_keeps_structured_cleanup_secondary(
        self,
        test_workspace: Path,
    ) -> None:
        class WaitAndRemoveFailingRunner(FakeContainerRunner):
            def wait(self, container_id: str, timeout_seconds: int):
                raise OSError("wait failed")

            def remove(self, container_id: str) -> None:
                raise ContainerCommandFailedError(
                    "remove infrastructure failed",
                    operation="remove",
                    container_id=container_id,
                    exit_code=31,
                    stderr="remove-secondary",
                )

        runner = WaitAndRemoveFailingRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        workspace = test_workspace / ".bridle" / "runtime" / "container-workspaces" / "generic-cleanup-fail"
        workspace.mkdir(parents=True)

        with pytest.raises(OrchestrationError) as exc_info:
            orch.run_and_wait(
                _module_request(test_workspace, workspace),
                diag_dir=workspace / "diagnostics",
            )

        error = exc_info.value
        assert error.error_code == "container_wait_failed"
        assert error.secondary_execution_phase == "cleanup"
        assert error.secondary_error_code == "container_cleanup_failed"
        assert error.resource_may_remain is True
        assert error.secondary_diagnostics["remove_error_code"] == "container_command_failed"
        assert error.secondary_diagnostics["remove_operation"] == "remove"
        assert error.secondary_diagnostics["remove_exit_code"] == 31
        assert error.secondary_diagnostics["remove_stderr"] == "remove-secondary"

    def test_module_exec_timeout_taints_and_replaces_container(
        self,
        test_workspace: Path,
    ) -> None:
        class TimeoutOnceRunner(FakeContainerRunner):
            def __init__(self, workspace_root: Path) -> None:
                super().__init__(workspace_root=workspace_root)
                self.created_container_ids: list[str] = []
                self.exec_attempts = 0

            def create(self, request: ContainerRequest):
                created = super().create(request)
                self.created_container_ids.append(created.container_id)
                return created

            def exec(
                self,
                container_id: str,
                command: list[str],
                *,
                timeout_seconds: int,
                environment: dict[str, str] | None = None,
            ):
                self.exec_attempts += 1
                if self.exec_attempts == 1:
                    raise ContainerOperationTimeoutError(
                        "exec timed out",
                        operation="exec",
                        container_id=container_id,
                        stdout="exec-out",
                        stderr="exec-timeout",
                        timed_out=True,
                    )
                return super().exec(
                    container_id,
                    command,
                    timeout_seconds=timeout_seconds,
                    environment=environment,
                )

        runner = TimeoutOnceRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(
            test_workspace,
            candidate_id="exec-timeout",
        )
        request = _module_request(test_workspace, module_root, candidate=candidate)

        with pytest.raises(OrchestrationError) as exc_info:
            orch.run_module_exec(
                request,
                module_root=module_root,
                candidate_rel=candidate_rel,
                run_id="run-timeout",
                command=["echo", "first"],
                diag_dir=candidate / "diagnostics",
            )

        error = exc_info.value
        assert error.error_code == "container_operation_timeout"
        assert error.operation == "exec"
        assert error.stdout == "exec-out"
        assert error.stderr == "exec-timeout"
        assert error.timed_out is True
        assert error.retryable is True
        assert error.execution_state == "timed_out"
        first_container_id = runner.created_container_ids[0]
        record = next(iter(orch.module_manager.registry.records.values()))
        assert record.container_id == first_container_id
        assert record.state.value == "tainted"

        result = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-after-timeout",
            command=["echo", "second"],
            diag_dir=candidate / "diagnostics",
        )

        assert result.container_id != first_container_id
        assert runner.created_container_ids == [first_container_id, result.container_id]
        assert not runner.exists(first_container_id)

    def test_wait_timeout_cleans_up_and_writes_diag(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        workspace = test_workspace / ".bridle" / "runtime" / "container-workspaces" / "run-1"
        workspace.mkdir(parents=True)
        diag = workspace / "diagnostics"
        with pytest.raises(OrchestrationError) as err:
            orch.run_and_wait(_module_request(test_workspace, workspace, timeout_seconds=0), diag_dir=diag)
        assert err.value.error_code == "container_start_failed"
        assert (diag / "startup.error").is_file()

    def test_module_exec_reuses_same_container_id(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(test_workspace)
        (candidate / "diagnostics" / "test-request.json").write_text(
            '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
            encoding="utf-8",
        )
        request = _module_request(test_workspace, module_root, candidate=candidate)
        first = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-1",
            command=["python", "-m", "bridle.agent.container.entrypoint"],
            diag_dir=candidate / "diagnostics",
        )
        second = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-2",
            command=["python", "-m", "bridle.agent.container.entrypoint"],
            diag_dir=candidate / "diagnostics",
        )
        assert first.container_id == second.container_id
        assert second.reused is True

    def test_boundary_change_replaces_container(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(test_workspace, candidate_id="c2")
        (candidate / "diagnostics" / "test-request.json").write_text(
            '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
            encoding="utf-8",
        )
        first = orch.run_module_exec(
            _module_request(test_workspace, module_root, fp="fp-a", candidate=candidate),
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-1",
            command=["echo", "one"],
            diag_dir=candidate / "diagnostics",
        )
        second = orch.run_module_exec(
            _module_request(test_workspace, module_root, fp="fp-b", candidate=candidate),
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-2",
            command=["echo", "two"],
            diag_dir=candidate / "diagnostics",
            replace_container=True,
        )
        assert first.container_id != second.container_id
        assert not runner.exists(first.container_id)

    def test_registry_clear_adopts_existing_container(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(test_workspace, candidate_id="adopt-1")
        (candidate / "diagnostics" / "test-request.json").write_text(
            '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
            encoding="utf-8",
        )
        request = _module_request(test_workspace, module_root, candidate=candidate)
        first = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-1",
            command=["echo", "one"],
            diag_dir=candidate / "diagnostics",
        )
        orch.module_manager.registry.records.clear()
        orch.module_manager.registry.module_active_key.clear()
        second = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-2",
            command=["echo", "two"],
            diag_dir=candidate / "diagnostics",
        )
        assert second.container_id == first.container_id
        assert second.reused is True

    def test_retire_removes_duplicate_container_with_wrong_name(self, test_workspace: Path) -> None:
        from dataclasses import replace

        runner = FakeContainerRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(test_workspace, candidate_id="dup-1")
        (candidate / "diagnostics" / "test-request.json").write_text(
            '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
            encoding="utf-8",
        )
        request = _module_request(test_workspace, module_root, candidate=candidate)
        first = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-1",
            command=["echo", "one"],
            diag_dir=candidate / "diagnostics",
        )
        duplicate = replace(request, name=f"{request.name}-duplicate")
        dup_result = runner.create(duplicate)
        runner.start(dup_result.container_id)
        second = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-2",
            command=["echo", "two"],
            diag_dir=candidate / "diagnostics",
        )
        assert second.container_id == first.container_id
        assert not runner.exists(dup_result.container_id)

    def test_slot_root_link_blocks_exec_and_taints_container(
        self,
        test_workspace: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging
        import shutil

        if os.name == "nt":
            pytest.skip("POSIX directory symlink required")

        class CountingFakeRunner(FakeContainerRunner):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.exec_calls = 0

            def exec(self, container_id, command, *, timeout_seconds, environment=None):
                self.exec_calls += 1
                return super().exec(
                    container_id,
                    command,
                    timeout_seconds=timeout_seconds,
                    environment=environment,
                )

        from bridle.agent.container.lifecycle import ModuleContainerState

        caplog.set_level(logging.INFO, logger="bridle")
        runner = CountingFakeRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(test_workspace, candidate_id="root-link")
        (candidate / "project" / "tests").mkdir(parents=True, exist_ok=True)
        (candidate / "project" / "tests" / "test_ok.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
        (candidate / "diagnostics" / "test-request.json").write_text(
            '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
            encoding="utf-8",
        )
        request = _module_request(test_workspace, module_root, candidate=candidate)
        first = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-ok",
            command=["echo", "ok"],
            diag_dir=candidate / "diagnostics",
            exec_environment={"BRIDLE_ACTIVE_SLOT": "1"},
        )
        assert runner.exec_calls == 1

        outside = test_workspace / "outside-root-orchestrator"
        outside.mkdir(parents=True)
        sentinel = outside / "sentinel.txt"
        sentinel.write_text("keep\n", encoding="utf-8")
        layout = prepare_active_slot(
            module_root,
            candidate,
            project_root=test_workspace,
            candidate_rel=candidate_rel,
            run_id="setup",
        )
        project_root = layout.project
        shutil.rmtree(project_root)
        project_root.symlink_to(outside, target_is_directory=True)

        with pytest.raises(OrchestrationError) as err:
            orch.run_candidate_test_transaction(
                module_id=request.module_id,
                module_root=module_root,
                candidate_root=candidate,
                candidate_rel=candidate_rel,
                run_id="run-blocked",
                boundary_fingerprint=request.boundary_fingerprint,
                image_version=request.image_version,
                build_request=lambda slot: _module_request(test_workspace, module_root, candidate=candidate),
                command=["echo", "blocked"],
                diag_dir=candidate / "diagnostics",
            )
        assert err.value.error_code == "active_slot_root_link"
        assert runner.exec_calls == 1
        assert runner.exists(first.container_id)
        assert len(runner._containers) == 1
        record = orch.module_manager.registry.get(
            ModuleContainerRegistry.registry_key(
            project_id=_project_id(test_workspace),
                module_id=request.module_id,
                boundary_fingerprint=request.boundary_fingerprint,
                image_version=request.image_version,
            )
        )
        assert record is not None
        assert record.state == ModuleContainerState.TAINTED
        assert record.container_id == first.container_id
        assert sentinel.read_text(encoding="utf-8") == "keep\n"
        assert any(
            rec.message == "active_slot_root_link_rejected"
            for rec in caplog.records
            if rec.name == "bridle"
        )

    def test_active_parent_symlink_blocks_exec_and_taints_container(
        self,
        test_workspace: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging
        import shutil

        if os.name == "nt":
            pytest.skip("POSIX directory symlink required")

        class CountingFakeRunner(FakeContainerRunner):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.exec_calls = 0
                self.create_calls = 0

            def create(self, request):
                self.create_calls += 1
                return super().create(request)

            def exec(self, container_id, command, *, timeout_seconds, environment=None):
                self.exec_calls += 1
                return super().exec(
                    container_id,
                    command,
                    timeout_seconds=timeout_seconds,
                    environment=environment,
                )

        from bridle.agent.container.lifecycle import ModuleContainerState

        caplog.set_level(logging.INFO, logger="bridle")
        runner = CountingFakeRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(test_workspace, candidate_id="active-parent")
        (candidate / "project" / "tests").mkdir(parents=True, exist_ok=True)
        (candidate / "diagnostics" / "test-request.json").write_text(
            '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
            encoding="utf-8",
        )
        request = _module_request(test_workspace, module_root, candidate=candidate)
        first = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-ok",
            command=["echo", "ok"],
            diag_dir=candidate / "diagnostics",
            exec_environment={"BRIDLE_ACTIVE_SLOT": "1"},
        )
        outside = test_workspace / "outside-active-orchestrator"
        for name in ("project", "baseline", "contracts", "output", "diagnostics"):
            (outside / name).mkdir(parents=True, exist_ok=True)
        (outside / "project" / "sentinel.txt").write_text("keep\n", encoding="utf-8")
        slot = module_root / "_active"
        shutil.rmtree(slot)
        slot.symlink_to(outside, target_is_directory=True)

        with pytest.raises(OrchestrationError) as err:
            orch.run_candidate_test_transaction(
                module_id=request.module_id,
                module_root=module_root,
                candidate_root=candidate,
                candidate_rel=candidate_rel,
                run_id="run-blocked-active",
                boundary_fingerprint=request.boundary_fingerprint,
                image_version=request.image_version,
                build_request=lambda slot: _module_request(test_workspace, module_root, candidate=candidate),
                command=["echo", "blocked"],
                diag_dir=candidate / "diagnostics",
            )
        assert err.value.error_code == "active_slot_root_link"
        assert runner.exec_calls == 1
        assert runner.create_calls == 1
        assert runner.exists(first.container_id)
        assert len(runner._containers) == 1
        record = orch.module_manager.registry.get(
            ModuleContainerRegistry.registry_key(
            project_id=_project_id(test_workspace),
                module_id=request.module_id,
                boundary_fingerprint=request.boundary_fingerprint,
                image_version=request.image_version,
            )
        )
        assert record is not None
        assert record.state == ModuleContainerState.TAINTED
        assert (outside / "project" / "sentinel.txt").read_text(encoding="utf-8") == "keep\n"

    def test_dangling_project_symlink_blocks_exec_and_taints_container(
        self,
        test_workspace: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging
        import shutil

        if os.name == "nt":
            pytest.skip("POSIX dangling symlink required")

        class CountingFakeRunner(FakeContainerRunner):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.exec_calls = 0
                self.create_calls = 0

            def create(self, request):
                self.create_calls += 1
                return super().create(request)

            def exec(self, container_id, command, *, timeout_seconds, environment=None):
                self.exec_calls += 1
                return super().exec(
                    container_id,
                    command,
                    timeout_seconds=timeout_seconds,
                    environment=environment,
                )

        from bridle.agent.container.lifecycle import ModuleContainerState

        caplog.set_level(logging.INFO, logger="bridle")
        runner = CountingFakeRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(test_workspace, candidate_id="dangling-project")
        (candidate / "project" / "tests").mkdir(parents=True, exist_ok=True)
        (candidate / "diagnostics" / "test-request.json").write_text(
            '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
            encoding="utf-8",
        )
        request = _module_request(test_workspace, module_root, candidate=candidate)
        first = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-ok",
            command=["echo", "ok"],
            diag_dir=candidate / "diagnostics",
            exec_environment={"BRIDLE_ACTIVE_SLOT": "1"},
        )
        layout = prepare_active_slot(
            module_root,
            candidate,
            project_root=test_workspace,
            candidate_rel=candidate_rel,
            run_id="setup",
        )
        project_root = layout.project
        shutil.rmtree(project_root)
        project_root.symlink_to(test_workspace / "missing-dangling-target", target_is_directory=True)

        with pytest.raises(OrchestrationError) as err:
            orch.run_candidate_test_transaction(
                module_id=request.module_id,
                module_root=module_root,
                candidate_root=candidate,
                candidate_rel=candidate_rel,
                run_id="run-blocked-dangling",
                boundary_fingerprint=request.boundary_fingerprint,
                image_version=request.image_version,
                build_request=lambda slot: _module_request(test_workspace, module_root, candidate=candidate),
                command=["echo", "blocked"],
                diag_dir=candidate / "diagnostics",
            )
        assert err.value.error_code == "active_slot_root_link"
        assert runner.exec_calls == 1
        assert runner.create_calls == 1
        record = orch.module_manager.registry.get(
            ModuleContainerRegistry.registry_key(
            project_id=_project_id(test_workspace),
                module_id=request.module_id,
                boundary_fingerprint=request.boundary_fingerprint,
                image_version=request.image_version,
            )
        )
        assert record is not None
        assert record.state == ModuleContainerState.TAINTED
        assert record.container_id == first.container_id
        assert any(
            rec.message == "active_slot_root_link_rejected"
            for rec in caplog.records
            if rec.name == "bridle"
        )

    @pytest.mark.skipif(os.name == "nt", reason="POSIX chmod required")
    def test_rw_root_permission_poison_recoverable_continues_exec(
        self,
        test_workspace: Path,
    ) -> None:
        class CountingFakeRunner(FakeContainerRunner):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.exec_calls = 0

            def exec(self, container_id, command, *, timeout_seconds, environment=None):
                self.exec_calls += 1
                return super().exec(
                    container_id,
                    command,
                    timeout_seconds=timeout_seconds,
                    environment=environment,
                )

        runner = CountingFakeRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, rel_a, cand_a = _module_layout(test_workspace, candidate_id="perm-a")
        _, rel_b, cand_b = _module_layout(test_workspace, candidate_id="perm-b")
        for candidate in (cand_a, cand_b):
            (candidate / "project" / "tests").mkdir(parents=True, exist_ok=True)
            (candidate / "diagnostics" / "test-request.json").write_text(
                '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
                encoding="utf-8",
            )
        request = _module_request(test_workspace, module_root, candidate=cand_a)
        first = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=rel_a,
            run_id="run-a",
            command=["echo", "a"],
            diag_dir=cand_a / "diagnostics",
            exec_environment={"BRIDLE_ACTIVE_SLOT": "1"},
        )
        layout = prepare_active_slot(
            module_root,
            cand_a,
            project_root=test_workspace,
            candidate_rel=rel_a,
            run_id="setup",
        )
        for root_name in ("project", "output", "diagnostics"):
            os.chmod(getattr(layout, root_name), 0)

        second = orch.run_candidate_test_transaction(
            module_id=request.module_id,
            module_root=module_root,
            candidate_root=cand_b,
            candidate_rel=rel_b,
            run_id="run-b",
            boundary_fingerprint=request.boundary_fingerprint,
            image_version=request.image_version,
            build_request=lambda slot: _module_request(test_workspace, module_root, candidate=cand_b),
            command=["echo", "b"],
            diag_dir=cand_b / "diagnostics",
        )
        assert second.container_id == first.container_id
        assert runner.exec_calls == 2

    @pytest.mark.skipif(os.name == "nt", reason="POSIX chmod required")
    def test_unrecoverable_rw_root_permission_blocks_exec_and_taints(
        self,
        test_workspace: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import logging

        class CountingFakeRunner(FakeContainerRunner):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.exec_calls = 0
                self.create_calls = 0

            def create(self, request):
                self.create_calls += 1
                return super().create(request)

            def exec(self, container_id, command, *, timeout_seconds, environment=None):
                self.exec_calls += 1
                return super().exec(
                    container_id,
                    command,
                    timeout_seconds=timeout_seconds,
                    environment=environment,
                )

        from bridle.agent.container.lifecycle import ModuleContainerState

        caplog.set_level(logging.INFO, logger="bridle")
        runner = CountingFakeRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(test_workspace, candidate_id="perm-fail")
        (candidate / "project" / "tests").mkdir(parents=True, exist_ok=True)
        (candidate / "diagnostics" / "test-request.json").write_text(
            '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
            encoding="utf-8",
        )
        request = _module_request(test_workspace, module_root, candidate=candidate)
        first = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-ok",
            command=["echo", "ok"],
            diag_dir=candidate / "diagnostics",
            exec_environment={"BRIDLE_ACTIVE_SLOT": "1"},
        )
        layout = prepare_active_slot(
            module_root,
            candidate,
            project_root=test_workspace,
            candidate_rel=candidate_rel,
            run_id="setup",
        )
        os.chmod(layout.project, 0)
        real_chmod = os.chmod

        def _deny_restore(path: os.PathLike[str] | str, mode: int) -> None:
            if Path(path) == layout.project:
                raise PermissionError("simulated chmod denial")
            real_chmod(path, mode)

        monkeypatch.setattr(os, "chmod", _deny_restore)

        with pytest.raises(OrchestrationError) as err:
            orch.run_candidate_test_transaction(
                module_id=request.module_id,
                module_root=module_root,
                candidate_root=candidate,
                candidate_rel=candidate_rel,
                run_id="run-blocked-perm",
                boundary_fingerprint=request.boundary_fingerprint,
                image_version=request.image_version,
                build_request=lambda slot: _module_request(test_workspace, module_root, candidate=candidate),
                command=["echo", "blocked"],
                diag_dir=candidate / "diagnostics",
            )
        assert err.value.error_code == "active_slot_root_permission"
        assert runner.exec_calls == 1
        assert runner.create_calls == 1
        record = orch.module_manager.registry.get(
            ModuleContainerRegistry.registry_key(
            project_id=_project_id(test_workspace),
                module_id=request.module_id,
                boundary_fingerprint=request.boundary_fingerprint,
                image_version=request.image_version,
            )
        )
        assert record is not None
        assert record.state == ModuleContainerState.TAINTED
        assert record.container_id == first.container_id
        assert any(
            rec.message == "active_slot_root_permission_rejected"
            for rec in caplog.records
            if rec.name == "bridle"
        )

    def test_ab_candidates_isolated_under_same_container(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, rel_a, cand_a = _module_layout(test_workspace, candidate_id="cand-a")
        _, rel_b, cand_b = _module_layout(test_workspace, candidate_id="cand-b")
        for candidate, marker in ((cand_a, "alpha"), (cand_b, "beta")):
            project = candidate / "project"
            project.mkdir(parents=True, exist_ok=True)
            (project / "marker.txt").write_text(marker, encoding="utf-8")
            diag = candidate / "diagnostics"
            diag.mkdir(parents=True, exist_ok=True)
            (diag / "test-request.json").write_text(
                '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
                encoding="utf-8",
            )
        request = _module_request(test_workspace, module_root, candidate=cand_a)
        first = orch.run_module_exec(
            request,
            module_root=module_root,
            candidate_rel=rel_a,
            run_id="run-a",
            command=["echo", "a"],
            diag_dir=cand_a / "diagnostics",
            exec_environment={"BRIDLE_ACTIVE_SLOT": "1"},
        )
        second = orch.run_module_exec(
            _module_request(test_workspace, module_root, candidate=cand_b),
            module_root=module_root,
            candidate_rel=rel_b,
            run_id="run-b",
            command=["echo", "b"],
            diag_dir=cand_b / "diagnostics",
            exec_environment={"BRIDLE_ACTIVE_SLOT": "1"},
        )
        assert first.container_id == second.container_id
        assert (cand_a / "project" / "marker.txt").read_text(encoding="utf-8") == "alpha"
        assert (cand_b / "project" / "marker.txt").read_text(encoding="utf-8") == "beta"

    def test_adopt_rejects_wrong_mount_identity(self, test_workspace: Path) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        orch = _orchestrator(runner, test_workspace)
        module_root, candidate_rel, candidate = _module_layout(test_workspace, candidate_id="adopt-bad")
        (candidate / "diagnostics" / "test-request.json").write_text(
            '{"schema":"bridle.container_test_request/v1","commands":[],"write_set":[]}',
            encoding="utf-8",
        )
        good = _module_request(test_workspace, module_root, fp="fp-same", candidate=candidate)
        first = orch.run_module_exec(
            good,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-1",
            command=["echo", "one"],
            diag_dir=candidate / "diagnostics",
            exec_environment={"BRIDLE_ACTIVE_SLOT": "1"},
        )
        orch.module_manager.registry.records.clear()
        orch.module_manager.registry.module_active_key.clear()
        bad_slot = module_root / "_active_bad"
        bad_slot.mkdir(parents=True, exist_ok=True)
        bad_mount = ContainerMount(source=bad_slot, target="/workspace", readonly=False)
        bad_labels = build_container_labels(
            project_root=test_workspace,
            owner_namespace=OWNER_NAMESPACE,
            module_id="mod-a",
            boundary_fingerprint="fp-same",
            image_version="local",
            mounts=[bad_mount],
        )
        bad_request = ContainerRequest(
            name=good.name,
            image=good.image,
            network_mode=good.network_mode,
            mounts=[bad_mount],
            role="agent",
            allowed_mount_roots=[str(bad_slot)],
            module_id=good.module_id,
            boundary_fingerprint=good.boundary_fingerprint,
            image_version=good.image_version,
            module_mount_root=str(bad_slot),
            keep_alive=True,
            labels=bad_labels,
        )
        second = orch.run_module_exec(
            bad_request,
            module_root=module_root,
            candidate_rel=candidate_rel,
            run_id="run-2",
            command=["echo", "two"],
            diag_dir=candidate / "diagnostics",
            exec_environment={"BRIDLE_ACTIVE_SLOT": "1"},
        )
        assert second.container_id != first.container_id

    def test_registry_key_stable(self, test_workspace: Path) -> None:
        key_a = ModuleContainerRegistry.registry_key(
            project_id=_project_id(test_workspace),
            module_id="mod",
            boundary_fingerprint="abc",
            image_version="local",
        )
        key_b = ModuleContainerRegistry.registry_key(
            project_id=_project_id(test_workspace),
            module_id="mod",
            boundary_fingerprint="abc",
            image_version="local",
        )
        assert key_a == key_b
