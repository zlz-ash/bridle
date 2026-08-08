"""Tests for module container lifecycle cleanup semantics."""
from __future__ import annotations

import logging
import subprocess
from dataclasses import replace

import pytest

from bridle.agent.container import lifecycle as lifecycle_module
from bridle.agent.container.container_identity import owner_label, owner_scoped_project_id
from bridle.agent.container.lifecycle import (
    ModuleContainerManager,
    ModuleContainerOwnershipError,
    ModuleContainerRecord,
    ModuleContainerRegistry,
    ModuleContainerState,
    ModuleTransactionCleanupError,
    ModuleTransactionCreateError,
    ModuleTransactionFailure,
    build_module_container_name,
    strict_cleanup_container,
)
from bridle.agent.container.runner import (
    ContainerCommandFailedError,
    ContainerInspectFailedError,
    ContainerNotFoundError,
    ContainerOperationTimeoutError,
    ContainerRequest,
    ContainerRuntimeUnavailableError,
    LocalContainerRuntimeRunner,
)
from tests.helpers.container_runner import FakeContainerRunner

OWNER_NAMESPACE = "test-lifecycle-owner"


class StopFailRemoveOkRunner(FakeContainerRunner):
    def stop(self, container_id: str):
        raise OSError("simulated stop failure")

    def remove(self, container_id: str) -> None:
        super().remove(container_id)


class RemoveFailRunner(FakeContainerRunner):
    def remove(self, container_id: str) -> None:
        raise RuntimeError("simulated remove failure")


class StopWeirdFailRemoveOkRunner(FakeContainerRunner):
    def stop(self, container_id: str):
        raise TypeError("simulated non-runtime stop failure")


class RemoveCapabilityMissingRunner(FakeContainerRunner):
    """A runner that does not expose a usable remove capability.

    `remove` is set to a non-callable so that ``getattr(runner, "remove", None)``
    returns a value that fails the ``callable`` check in ``strict_cleanup_container``,
    exercising the fail-closed "capability missing" branch.
    """

    remove = None  # type: ignore[assignment]


class InspectFailureRunner(FakeContainerRunner):
    inspect_failure: Exception | None = None

    def inspect(self, container_id: str):
        failure = self.inspect_failure
        if failure is not None:
            self.inspect_failure = None
            raise failure
        return super().inspect(container_id)


class ReplacementRemoveFailRunner(FakeContainerRunner):
    create_calls = 0

    def create(self, request: ContainerRequest):
        self.create_calls += 1
        return super().create(request)

    def remove(self, container_id: str) -> None:
        raise ContainerCommandFailedError(
            "replacement remove denied",
            operation="remove",
            container_id=container_id,
            exit_code=23,
            stdout="remove-out",
            stderr="remove-err",
        )


class ReplacementCleanupFailRunner(FakeContainerRunner):
    def __init__(self, *args, cleanup_mode: str, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.cleanup_mode = cleanup_mode
        self.create_calls = 0

    def create(self, request: ContainerRequest):
        self.create_calls += 1
        return super().create(request)

    def stop(self, container_id: str):
        if self.cleanup_mode == "stop_failed_remove_succeeded":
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
        if self.cleanup_mode == "remove_failed":
            raise ContainerCommandFailedError(
                "replacement remove denied",
                operation="remove",
                container_id=container_id,
                exit_code=23,
                stdout="remove-out",
                stderr="remove-err",
            )
        super().remove(container_id)


class SecondInspectMissingRunner(ReplacementCleanupFailRunner):
    def __init__(
        self,
        *args,
        cleanup_mode: str,
        ignore_owner_filter: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(*args, cleanup_mode=cleanup_mode, **kwargs)
        self.ignore_owner_filter = ignore_owner_filter
        self.stop_calls = 0
        self.remove_calls = 0

    def reset_side_effect_counts(self) -> None:
        self.create_calls = 0
        self.stop_calls = 0
        self.remove_calls = 0

    def list_by_module_labels(
        self,
        project_label: str,
        module_id: str,
        owner_namespace: str,
    ):
        if not self.ignore_owner_filter:
            return super().list_by_module_labels(
                project_label,
                module_id,
                owner_namespace,
            )
        return [
            (container_id, request, result)
            for container_id, (request, result) in self._containers.items()
            if request.labels.get("bridle.project") == project_label
            and request.labels.get("bridle.module") == module_id
        ]

    def rebuild_request_from_inspect(self, container_id: str) -> None:
        return None

    def stop(self, container_id: str):
        self.stop_calls += 1
        return super().stop(container_id)

    def remove(self, container_id: str) -> None:
        self.remove_calls += 1
        super().remove(container_id)


def _manager_request(test_workspace) -> ContainerRequest:
    return ContainerRequest(
        name="module-c1",
        image="img",
        role="agent",
        allowed_mount_roots=[str(test_workspace / ".bridle" / "runtime")],
        module_id="module-a",
        boundary_fingerprint="boundary-a",
        image_version="image-a",
        labels={"bridle.owner": OWNER_NAMESPACE},
    )


def _manager_project_id(test_workspace) -> str:
    return owner_scoped_project_id(test_workspace, OWNER_NAMESPACE)


def test_module_container_name_contains_owner_label(test_workspace) -> None:
    name = build_module_container_name(
        project_root=test_workspace,
        owner_namespace=OWNER_NAMESPACE,
        module_id="module-a",
        boundary_fingerprint="boundary-a",
        image_version="image-a",
    )

    assert owner_label(OWNER_NAMESPACE) in name


def test_owner_mismatch_fails_before_runner_side_effects(
    test_workspace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ObservingRunner(FakeContainerRunner):
        create_calls = 0
        discovery_calls = 0
        adoption_calls = 0

        def create(self, request: ContainerRequest):
            self.create_calls += 1
            return super().create(request)

        def list_by_module_labels(
            self,
            project_label: str,
            module_id: str,
            owner_namespace: str,
        ):
            self.discovery_calls += 1
            return super().list_by_module_labels(
                project_label,
                module_id,
                owner_namespace,
            )

        def find_by_name(self, name: str):
            self.adoption_calls += 1
            return super().find_by_name(name)

    caplog.set_level(logging.INFO, logger="bridle")
    runner = ObservingRunner(workspace_root=test_workspace)
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    request = replace(
        _manager_request(test_workspace),
        labels={
            "bridle.project": "project-a",
            "bridle.module": "module-a",
            "bridle.owner": "different-owner",
        },
    )
    key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=request.module_id,
        boundary_fingerprint=request.boundary_fingerprint,
        image_version=request.image_version,
    )

    with pytest.raises(ModuleContainerOwnershipError) as exc_info:
        manager.acquire(request, registry_key=key)

    error = exc_info.value
    assert error.__class__ is ModuleContainerOwnershipError
    assert error.error_code == "container_owner_namespace_mismatch"
    assert error.execution_phase == "create"
    assert error.execution_state == "failed_before_exec"
    assert error.side_effect_possible is False
    assert runner.create_calls == 0
    assert runner.discovery_calls == 0
    assert runner.adoption_calls == 0
    assert manager.registry.records == {}
    assert manager.registry.module_active_key == {}
    failure_logs = [
        record
        for record in caplog.records
        if record.name == "bridle"
        and getattr(record, "action", None)
        == "module_container_owner_namespace_mismatch"
    ]
    assert len(failure_logs) == 1
    assert getattr(failure_logs[0], "status", None) == "failed"
    assert getattr(failure_logs[0], "error_code", None) == (
        "container_owner_namespace_mismatch"
    )


def test_owner_mismatch_adoption_is_rejected_without_cleanup(
    test_workspace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class CleanupObservingRunner(FakeContainerRunner):
        stop_calls = 0
        remove_calls = 0

        def stop(self, container_id: str):
            self.stop_calls += 1
            return super().stop(container_id)

        def remove(self, container_id: str) -> None:
            self.remove_calls += 1
            super().remove(container_id)

    caplog.set_level(logging.INFO, logger="bridle")
    runner = CleanupObservingRunner(workspace_root=test_workspace)
    valid_request = replace(
        _manager_request(test_workspace),
        labels={
            "bridle.project": "project-a",
            "bridle.module": "module-a",
            "bridle.owner": OWNER_NAMESPACE,
        },
    )
    foreign_request = replace(
        valid_request,
        labels={
            **valid_request.labels,
            "bridle.owner": "foreign-owner",
        },
    )
    foreign = runner.create(foreign_request)
    runner.start(foreign.container_id)
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=valid_request.module_id,
        boundary_fingerprint=valid_request.boundary_fingerprint,
        image_version=valid_request.image_version,
    )
    caplog.clear()

    acquired = manager.acquire(valid_request, registry_key=key)

    assert acquired.action.value == "created"
    assert acquired.record.container_id != foreign.container_id
    assert runner.exists(foreign.container_id)
    assert runner.stop_calls == 0
    assert runner.remove_calls == 0
    rejection_logs = [
        record
        for record in caplog.records
        if record.name == "bridle"
        and getattr(record, "action", None) == "module_container_adopt_rejected"
        and getattr(record, "error_code", None)
        == "container_owner_namespace_mismatch"
    ]
    assert len(rejection_logs) == 1


@pytest.mark.parametrize(
    ("request_changes", "replace_existing"),
    [
        pytest.param({}, True, id="same-key"),
        pytest.param(
            {"boundary_fingerprint": "boundary-b"},
            False,
            id="boundary-new-key",
        ),
        pytest.param(
            {"image_version": "image-b"},
            False,
            id="image-new-key",
        ),
    ],
)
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
def test_replacement_cleanup_secondary_blocks_all_key_transitions(
    test_workspace,
    caplog: pytest.LogCaptureFixture,
    request_changes: dict[str, str],
    replace_existing: bool,
    cleanup_mode: str,
    resource_may_remain: bool,
    diagnostic_prefix: str,
) -> None:
    caplog.set_level(logging.INFO, logger="bridle")
    runner = ReplacementCleanupFailRunner(
        workspace_root=test_workspace,
        cleanup_mode=cleanup_mode,
    )
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    original_request = _manager_request(test_workspace)
    original_key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=original_request.module_id,
        boundary_fingerprint=original_request.boundary_fingerprint,
        image_version=original_request.image_version,
    )
    original = manager.acquire(original_request, registry_key=original_key).record
    request = replace(original_request, **request_changes)
    requested_key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=request.module_id,
        boundary_fingerprint=request.boundary_fingerprint,
        image_version=request.image_version,
    )
    module_identity = ModuleContainerRegistry.module_identity_key(
        project_id=_manager_project_id(test_workspace),
        module_id=request.module_id,
    )
    caplog.clear()

    with pytest.raises(ModuleTransactionCleanupError) as exc_info:
        manager.acquire(
            request,
            registry_key=requested_key,
            replace=replace_existing,
        )

    error = exc_info.value
    assert error.error_code == "module_container_replacement_cleanup_failed"
    assert error.container_id == original.container_id
    assert error.resource_may_remain is resource_may_remain
    assert error.secondary_error_code == "module_container_replacement_cleanup_failed"
    assert error.secondary_diagnostics is not None
    if diagnostic_prefix == "stop":
        assert error.secondary_diagnostics["stop_failed"] is True
    else:
        assert error.secondary_diagnostics["remove_outcome"] == "failed"
    assert error.secondary_diagnostics[f"{diagnostic_prefix}_error_code"] == (
        "container_command_failed"
    )
    assert error.secondary_diagnostics[f"{diagnostic_prefix}_operation"] == (
        diagnostic_prefix
    )
    assert manager.registry.get(original_key) is original
    if requested_key != original_key:
        assert manager.registry.get(requested_key) is None
    assert manager.registry.module_active_key[module_identity] == original_key
    assert original.state == ModuleContainerState.TAINTED
    assert original.taint_reason == "replacement_cleanup_failed"
    assert runner.create_calls == 1
    assert runner.exists(original.container_id) is resource_may_remain

    failure_logs = [
        record
        for record in caplog.records
        if record.name == "bridle"
        and getattr(record, "action", None)
        == "module_container_replacement_cleanup_incomplete"
    ]
    assert len(failure_logs) == 1
    assert getattr(failure_logs[0], "status", None) == "failed"
    assert getattr(failure_logs[0], "error_code", None) == (
        "module_container_replacement_cleanup_failed"
    )
    assert not any(
        getattr(record, "action", None)
        in {"module_container_created", "module_container_reused"}
        for record in caplog.records
        if record.name == "bridle"
    )


@pytest.mark.parametrize(
    ("cleanup_mode", "resource_may_remain"),
    [
        pytest.param(
            "stop_failed_remove_succeeded",
            False,
            id="stop-failed-remove-succeeded",
        ),
        pytest.param("remove_failed", True, id="remove-failed"),
    ],
)
def test_discovered_container_cleanup_secondary_is_not_swallowed(
    test_workspace,
    caplog: pytest.LogCaptureFixture,
    cleanup_mode: str,
    resource_may_remain: bool,
) -> None:
    caplog.set_level(logging.INFO, logger="bridle")
    runner = ReplacementCleanupFailRunner(
        workspace_root=test_workspace,
        cleanup_mode=cleanup_mode,
    )
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    labels = {
        "bridle.project": "project-a",
        "bridle.module": "module-a",
        "bridle.owner": OWNER_NAMESPACE,
    }
    discovered_request = replace(
        _manager_request(test_workspace),
        labels=labels,
    )
    discovered = runner.create(discovered_request)
    runner.start(discovered.container_id)
    rebuilt_request = runner.rebuild_request_from_inspect(discovered.container_id)
    assert rebuilt_request is not None
    discovered_key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=rebuilt_request.module_id,
        boundary_fingerprint=rebuilt_request.boundary_fingerprint,
        image_version=rebuilt_request.image_version,
    )
    module_identity = ModuleContainerRegistry.module_identity_key(
        project_id=_manager_project_id(test_workspace),
        module_id=rebuilt_request.module_id,
    )
    requested = replace(
        discovered_request,
        boundary_fingerprint="boundary-b",
    )
    requested_key = ModuleContainerRegistry.registry_key(
        project_id="local",
        module_id=requested.module_id,
        boundary_fingerprint=requested.boundary_fingerprint,
        image_version=requested.image_version,
    )
    caplog.clear()

    with pytest.raises(ModuleTransactionCleanupError) as exc_info:
        manager.acquire(requested, registry_key=requested_key)

    error = exc_info.value
    assert error.__class__ is ModuleTransactionCleanupError
    assert error.error_code == "module_container_replacement_cleanup_failed"
    assert error.container_id == discovered.container_id
    assert error.resource_may_remain is resource_may_remain
    assert error.secondary_error_code == "module_container_replacement_cleanup_failed"
    assert error.secondary_diagnostics is not None
    if cleanup_mode == "stop_failed_remove_succeeded":
        assert error.secondary_diagnostics["stop_failed"] is True
        assert error.secondary_diagnostics["stop_error_code"] == (
            "container_command_failed"
        )
        assert error.secondary_diagnostics["stop_operation"] == "stop"
        assert error.secondary_diagnostics["remove_outcome"] == "success"
    else:
        assert error.secondary_diagnostics["remove_outcome"] == "failed"
        assert error.secondary_diagnostics["remove_error_code"] == (
            "container_command_failed"
        )
        assert error.secondary_diagnostics["remove_operation"] == "remove"
    old_record = manager.registry.get(discovered_key)
    assert old_record is not None
    assert old_record.container_id == discovered.container_id
    assert old_record.state == ModuleContainerState.TAINTED
    assert old_record.taint_reason == "replacement_cleanup_failed"
    assert manager.registry.module_active_key[module_identity] == discovered_key
    assert runner.create_calls == 1
    assert runner.exists(discovered.container_id) is resource_may_remain
    failure_logs = [
        record
        for record in caplog.records
        if record.name == "bridle"
        and getattr(record, "action", None)
        == "module_container_replacement_cleanup_incomplete"
    ]
    assert len(failure_logs) == 1
    assert getattr(failure_logs[0], "status", None) == "failed"
    assert getattr(failure_logs[0], "error_code", None) == (
        "module_container_replacement_cleanup_failed"
    )
    assert not any(
        getattr(record, "action", None)
        in {"module_container_created", "module_container_reused"}
        for record in caplog.records
        if record.name == "bridle"
    )


def test_registered_discovered_cleanup_failure_restores_missing_active_key(
    test_workspace,
) -> None:
    runner = ReplacementCleanupFailRunner(
        workspace_root=test_workspace,
        cleanup_mode="remove_failed",
    )
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    discovered_request = replace(
        _manager_request(test_workspace),
        name="daemon-old-name",
        labels={
            "bridle.project": "project-a",
            "bridle.module": "module-a",
            "bridle.owner": OWNER_NAMESPACE,
        },
    )
    discovered = runner.create(discovered_request)
    runner.start(discovered.container_id)
    rebuilt_request = runner.rebuild_request_from_inspect(discovered.container_id)
    assert rebuilt_request is not None
    discovered_key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=rebuilt_request.module_id,
        boundary_fingerprint=rebuilt_request.boundary_fingerprint,
        image_version=rebuilt_request.image_version,
    )
    module_identity = ModuleContainerRegistry.module_identity_key(
        project_id=_manager_project_id(test_workspace),
        module_id=rebuilt_request.module_id,
    )
    registered = ModuleContainerRecord(
        container_id=discovered.container_id,
        name=rebuilt_request.name,
        module_id=rebuilt_request.module_id,
        boundary_fingerprint=rebuilt_request.boundary_fingerprint,
        image_version=rebuilt_request.image_version,
    )
    manager.registry.upsert(discovered_key, registered)
    requested = replace(discovered_request, name="requested-new-name")

    with pytest.raises(ModuleTransactionCleanupError):
        manager.acquire(requested, registry_key=discovered_key)

    assert manager.registry.get(discovered_key) is registered
    assert registered.state == ModuleContainerState.TAINTED
    assert registered.taint_reason == "replacement_cleanup_failed"
    assert manager.registry.module_active_key[module_identity] == discovered_key
    assert runner.create_calls == 1


@pytest.mark.parametrize(
    ("cleanup_mode", "resource_may_remain"),
    [
        pytest.param(
            "stop_failed_remove_succeeded",
            False,
            id="stop-failed-remove-succeeded",
        ),
        pytest.param("remove_failed", True, id="remove-failed"),
    ],
)
def test_discovered_cleanup_failure_refreshes_stale_same_key_record(
    test_workspace,
    cleanup_mode: str,
    resource_may_remain: bool,
) -> None:
    class CleanupTargetTrackingRunner(ReplacementCleanupFailRunner):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.stop_container_ids: list[str] = []
            self.remove_container_ids: list[str] = []

        def stop(self, container_id: str):
            self.stop_container_ids.append(container_id)
            return super().stop(container_id)

        def remove(self, container_id: str) -> None:
            self.remove_container_ids.append(container_id)
            super().remove(container_id)

    runner = CleanupTargetTrackingRunner(
        workspace_root=test_workspace,
        cleanup_mode=cleanup_mode,
    )
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    daemon_request = replace(
        _manager_request(test_workspace),
        name="daemon-actual-name",
        labels={
            "bridle.project": "project-a",
            "bridle.module": "module-a",
            "bridle.owner": OWNER_NAMESPACE,
        },
    )
    discovered = runner.create(daemon_request)
    runner.start(discovered.container_id)
    rebuilt_request = runner.rebuild_request_from_inspect(discovered.container_id)
    assert rebuilt_request is not None
    identity_key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=rebuilt_request.module_id,
        boundary_fingerprint=rebuilt_request.boundary_fingerprint,
        image_version=rebuilt_request.image_version,
    )
    module_identity = ModuleContainerRegistry.module_identity_key(
        project_id=_manager_project_id(test_workspace),
        module_id=rebuilt_request.module_id,
    )
    stale_record = ModuleContainerRecord(
        container_id="stale-registry-container-id",
        name="stale-registry-name",
        module_id="stale-registry-module",
        boundary_fingerprint="stale-registry-boundary",
        image_version="stale-registry-image",
    )
    manager.registry.upsert(identity_key, stale_record)
    manager.registry.module_active_key[module_identity] = identity_key
    create_calls_before_acquire = runner.create_calls
    requested = replace(daemon_request, name="requested-new-name")

    with pytest.raises(ModuleTransactionCleanupError) as exc_info:
        manager.acquire(requested, registry_key=identity_key)

    assert exc_info.value.container_id == discovered.container_id
    assert exc_info.value.resource_may_remain is resource_may_remain
    assert runner.stop_container_ids == [discovered.container_id]
    assert runner.remove_container_ids == [discovered.container_id]
    assert runner.create_calls == create_calls_before_acquire
    retained = manager.registry.get(identity_key)
    assert retained is stale_record
    assert retained.state == ModuleContainerState.TAINTED
    assert retained.taint_reason == "replacement_cleanup_failed"
    assert retained.container_id == discovered.container_id
    assert retained.name == rebuilt_request.name
    assert retained.module_id == rebuilt_request.module_id
    assert retained.boundary_fingerprint == rebuilt_request.boundary_fingerprint
    assert retained.image_version == rebuilt_request.image_version
    assert manager.registry.module_active_key[module_identity] == identity_key
    assert runner.exists(discovered.container_id) is resource_may_remain


def test_discovery_defense_rejects_foreign_owner_without_cleanup(
    test_workspace,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class OwnerFilterIgnoringRunner(FakeContainerRunner):
        stop_calls = 0
        remove_calls = 0

        def list_by_module_labels(
            self,
            project_label: str,
            module_id: str,
            owner_namespace: str,
        ):
            return [
                (container_id, request, result)
                for container_id, (request, result) in self._containers.items()
                if request.labels.get("bridle.project") == project_label
                and request.labels.get("bridle.module") == module_id
            ]

        def stop(self, container_id: str):
            self.stop_calls += 1
            return super().stop(container_id)

        def remove(self, container_id: str) -> None:
            self.remove_calls += 1
            super().remove(container_id)

    caplog.set_level(logging.INFO, logger="bridle")
    runner = OwnerFilterIgnoringRunner(workspace_root=test_workspace)
    foreign_request = replace(
        _manager_request(test_workspace),
        name="foreign-container",
        boundary_fingerprint="foreign-boundary",
        labels={
            "bridle.project": "project-a",
            "bridle.module": "module-a",
            "bridle.owner": "foreign-owner",
        },
    )
    foreign = runner.create(foreign_request)
    runner.start(foreign.container_id)
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    requested = replace(
        _manager_request(test_workspace),
        labels={
            "bridle.project": "project-a",
            "bridle.module": "module-a",
            "bridle.owner": OWNER_NAMESPACE,
        },
    )
    requested_key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=requested.module_id,
        boundary_fingerprint=requested.boundary_fingerprint,
        image_version=requested.image_version,
    )
    caplog.clear()

    acquired = manager.acquire(requested, registry_key=requested_key)

    assert acquired.record.container_id != foreign.container_id
    assert runner.exists(foreign.container_id)
    assert runner.stop_calls == 0
    assert runner.remove_calls == 0
    rejection_logs = [
        record
        for record in caplog.records
        if record.name == "bridle"
        and getattr(record, "action", None)
        == "module_container_discovery_rejected"
    ]
    assert len(rejection_logs) == 1
    assert getattr(rejection_logs[0], "status", None) == "rejected"
    assert getattr(rejection_logs[0], "error_code", None) == (
        "container_owner_namespace_mismatch"
    )
    assert getattr(rejection_logs[0], "detail", {})["actual_owner_label"] == (
        owner_label("foreign-owner")
    )


def test_discovery_second_inspect_missing_foreign_owner_fails_closed(
    test_workspace,
) -> None:
    runner = SecondInspectMissingRunner(
        workspace_root=test_workspace,
        cleanup_mode="success",
        ignore_owner_filter=True,
    )
    foreign_request = replace(
        _manager_request(test_workspace),
        name="foreign-container",
        boundary_fingerprint="foreign-boundary",
        labels={
            "bridle.project": "project-a",
            "bridle.module": "module-a",
            "bridle.owner": "foreign-owner",
        },
    )
    foreign = runner.create(foreign_request)
    runner.start(foreign.container_id)
    runner.reset_side_effect_counts()
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    requested = replace(
        _manager_request(test_workspace),
        labels={
            "bridle.project": "project-a",
            "bridle.module": "module-a",
            "bridle.owner": OWNER_NAMESPACE,
        },
    )
    requested_key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=requested.module_id,
        boundary_fingerprint=requested.boundary_fingerprint,
        image_version=requested.image_version,
    )
    module_identity = ModuleContainerRegistry.module_identity_key(
        project_id=_manager_project_id(test_workspace),
        module_id=requested.module_id,
    )
    acquired = manager.acquire(requested, registry_key=requested_key)
    record = acquired.record

    assert runner.stop_calls == 0
    assert runner.remove_calls == 0
    assert runner.create_calls == 1
    assert runner.exists(foreign.container_id)
    assert record.container_id != foreign.container_id
    assert manager.registry.get(requested_key) is record
    assert manager.registry.module_active_key[module_identity] == requested_key
    stored = runner.get_stored_request(record.container_id)
    assert stored is not None
    assert stored.labels["bridle.owner"] == OWNER_NAMESPACE


@pytest.mark.parametrize(
    ("cleanup_mode", "resource_may_remain"),
    [
        pytest.param(
            "stop_failed_remove_succeeded",
            False,
            id="stop-failed-remove-succeeded",
        ),
        pytest.param("remove_failed", True, id="remove-failed"),
    ],
)
def test_discovery_second_inspect_missing_cleanup_failure_retains_registry(
    test_workspace,
    monkeypatch: pytest.MonkeyPatch,
    cleanup_mode: str,
    resource_may_remain: bool,
) -> None:
    runner = SecondInspectMissingRunner(
        workspace_root=test_workspace,
        cleanup_mode=cleanup_mode,
    )
    discovered_request = replace(
        _manager_request(test_workspace),
        name="daemon-old-name",
        labels={
            "bridle.project": "project-a",
            "bridle.module": "module-a",
            "bridle.owner": OWNER_NAMESPACE,
        },
    )
    discovered = runner.create(discovered_request)
    runner.start(discovered.container_id)
    runner.reset_side_effect_counts()
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    discovered_key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=discovered_request.module_id,
        boundary_fingerprint=discovered_request.boundary_fingerprint,
        image_version=discovered_request.image_version,
    )
    module_identity = ModuleContainerRegistry.module_identity_key(
        project_id=_manager_project_id(test_workspace),
        module_id=discovered_request.module_id,
    )
    requested = replace(
        discovered_request,
        name="requested-new-name",
        boundary_fingerprint="boundary-b",
    )
    requested_key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=requested.module_id,
        boundary_fingerprint=requested.boundary_fingerprint,
        image_version=requested.image_version,
    )
    cleanup_registry_snapshots: list[
        tuple[
            ModuleContainerRecord | None,
            ModuleContainerState | None,
            str | None,
        ]
    ] = []
    strict_cleanup = lifecycle_module.strict_cleanup_container

    def observe_registry_before_cleanup(
        observed_runner,
        container_id: str,
    ) -> lifecycle_module.CleanupOutcome:
        observed_record = manager.registry.get(discovered_key)
        cleanup_registry_snapshots.append(
            (
                observed_record,
                observed_record.state if observed_record is not None else None,
                manager.registry.module_active_key.get(module_identity),
            )
        )
        return strict_cleanup(observed_runner, container_id)

    monkeypatch.setattr(
        lifecycle_module,
        "strict_cleanup_container",
        observe_registry_before_cleanup,
    )

    with pytest.raises(ModuleTransactionCleanupError) as exc_info:
        manager.acquire(requested, registry_key=requested_key)

    assert exc_info.value.container_id == discovered.container_id
    assert exc_info.value.resource_may_remain is resource_may_remain
    assert len(cleanup_registry_snapshots) == 1
    cleanup_record, cleanup_state, cleanup_active_key = cleanup_registry_snapshots[0]
    assert cleanup_record is not None
    assert cleanup_record.container_id == discovered.container_id
    assert cleanup_state == ModuleContainerState.REPLACING
    assert cleanup_active_key == discovered_key
    retained = manager.registry.get(discovered_key)
    assert retained is cleanup_record
    assert retained.state == ModuleContainerState.TAINTED
    assert retained.taint_reason == "replacement_cleanup_failed"
    assert manager.registry.module_active_key[module_identity] == discovered_key
    assert manager.registry.get(requested_key) is None
    assert runner.stop_calls == 1
    assert runner.remove_calls == 1
    assert runner.create_calls == 0
    assert runner.exists(discovered.container_id) is resource_may_remain


@pytest.mark.parametrize(
    "failure_type",
    [
        ContainerRuntimeUnavailableError,
        ContainerOperationTimeoutError,
        ContainerInspectFailedError,
    ],
)
def test_registry_inspect_infrastructure_failure_is_not_synthesized_as_missing(
    test_workspace,
    failure_type,
) -> None:
    runner = InspectFailureRunner(workspace_root=test_workspace)
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    request = _manager_request(test_workspace)
    key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=request.module_id,
        boundary_fingerprint=request.boundary_fingerprint,
        image_version=request.image_version,
    )
    original = manager.acquire(request, registry_key=key).record
    failure = failure_type(
        "inspect failed",
        operation="inspect",
        container_id=original.container_id,
        exit_code=17,
        stdout="inspect-out",
        stderr="inspect-err",
        timed_out=failure_type is ContainerOperationTimeoutError,
    )
    runner.inspect_failure = failure

    with pytest.raises(failure_type) as exc_info:
        manager.acquire(request, registry_key=key)

    assert exc_info.value is failure
    assert manager.registry.get(key) is original
    assert runner.exists(original.container_id)


def test_registry_inspect_explicit_not_found_replaces_missing_container(
    test_workspace,
) -> None:
    runner = InspectFailureRunner(workspace_root=test_workspace)
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    request = _manager_request(test_workspace)
    key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=request.module_id,
        boundary_fingerprint=request.boundary_fingerprint,
        image_version=request.image_version,
    )
    original = manager.acquire(request, registry_key=key).record
    runner.inspect_failure = ContainerNotFoundError(
        "container disappeared",
        operation="inspect",
        container_id=original.container_id,
    )

    replacement = manager.acquire(request, registry_key=key).record

    assert replacement.container_id != original.container_id
    assert manager.registry.get(key) is replacement
    assert not runner.exists(original.container_id)


def test_replacing_registry_record_cannot_be_adopted_back_to_idle(
    test_workspace,
) -> None:
    runner = FakeContainerRunner(workspace_root=test_workspace)
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    request = _manager_request(test_workspace)
    key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=request.module_id,
        boundary_fingerprint=request.boundary_fingerprint,
        image_version=request.image_version,
    )
    original = manager.acquire(request, registry_key=key).record
    original.state = ModuleContainerState.REPLACING

    replacement = manager.acquire(request, registry_key=key).record

    assert replacement.container_id != original.container_id
    assert replacement.state == ModuleContainerState.IDLE
    assert manager.registry.get(key) is replacement
    assert not runner.exists(original.container_id)


def test_replacement_remove_failure_preserves_old_record_and_blocks_second_create(
    test_workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = ReplacementRemoveFailRunner(workspace_root=test_workspace)
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    request = _manager_request(test_workspace)
    key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=request.module_id,
        boundary_fingerprint=request.boundary_fingerprint,
        image_version=request.image_version,
    )
    original = manager.acquire(request, registry_key=key).record
    cleanup_outcomes: list[lifecycle_module.CleanupOutcome] = []
    strict_cleanup = lifecycle_module.strict_cleanup_container

    def observe_strict_cleanup(
        observed_runner,
        container_id: str,
    ) -> lifecycle_module.CleanupOutcome:
        outcome = strict_cleanup(observed_runner, container_id)
        cleanup_outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(
        lifecycle_module,
        "strict_cleanup_container",
        observe_strict_cleanup,
    )
    replacement_failure: ModuleTransactionFailure | None = None

    try:
        manager.acquire(request, registry_key=key, replace=True)
    except ModuleTransactionFailure as exc:
        replacement_failure = exc

    assert runner.create_calls == 1
    assert manager.registry.get(key) is original
    assert original.state in {
        ModuleContainerState.TAINTED,
        ModuleContainerState.REPLACING,
    }
    assert runner.exists(original.container_id)
    assert len(cleanup_outcomes) == 1
    assert cleanup_outcomes[0].remove_failed is True
    assert cleanup_outcomes[0].resource_may_remain is True
    assert replacement_failure is not None
    assert replacement_failure.resource_may_remain is True
    assert replacement_failure.secondary_diagnostics is not None
    assert replacement_failure.secondary_diagnostics["remove_error_code"] == (
        "container_command_failed"
    )
    assert replacement_failure.secondary_diagnostics["remove_operation"] == "remove"
    assert replacement_failure.secondary_diagnostics["remove_exit_code"] == 23


def test_create_inspect_failure_cleans_unregistered_container(
    test_workspace,
) -> None:
    class CreateInspectFailureRunner(FakeContainerRunner):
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

    runner = CreateInspectFailureRunner(workspace_root=test_workspace)
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    request = _manager_request(test_workspace)
    key = ModuleContainerRegistry.registry_key(
        project_id=_manager_project_id(test_workspace),
        module_id=request.module_id,
        boundary_fingerprint=request.boundary_fingerprint,
        image_version=request.image_version,
    )

    with pytest.raises(ModuleTransactionCreateError) as exc_info:
        manager.acquire(request, registry_key=key)

    assert exc_info.value.runtime_error_code == "container_inspect_failed"
    assert exc_info.value.operation == "create"
    assert exc_info.value.side_effect_possible is True
    assert manager.registry.get(key) is None
    assert runner.failed_container_id is not None
    assert not runner.exists(runner.failed_container_id)


def test_cleanup_preserves_typed_remove_failure_fields(test_workspace) -> None:
    class TypedRemoveFailureRunner(FakeContainerRunner):
        def remove(self, container_id: str) -> None:
            raise ContainerCommandFailedError(
                "remove denied",
                operation="remove",
                container_id=container_id,
                exit_code=23,
                stdout="remove-out",
                stderr="remove-err",
            )

    runner = TypedRemoveFailureRunner(workspace_root=test_workspace)
    container_id = runner.create(
        ContainerRequest(name="cleanup-c1", image="img", role="service")
    ).container_id

    diagnostics = strict_cleanup_container(runner, container_id).to_diagnostics()

    assert diagnostics["container_id"] == container_id
    assert diagnostics["remove_error_code"] == "container_command_failed"
    assert diagnostics["remove_operation"] == "remove"
    assert diagnostics["remove_exit_code"] == 23
    assert diagnostics["remove_stdout"] == "remove-out"
    assert diagnostics["remove_stderr"] == "remove-err"
    assert diagnostics["remove_timed_out"] is False


def test_exec_failure_is_not_replaced_by_recovery_inspect_failure(
    test_workspace,
) -> None:
    class DoubleFailureRunner(FakeContainerRunner):
        fail_operations = False

        def exec(
            self,
            container_id: str,
            command: list[str],
            *,
            timeout_seconds: int,
            environment: dict[str, str] | None = None,
        ):
            if self.fail_operations:
                raise ContainerRuntimeUnavailableError(
                    "exec daemon unavailable",
                    operation="exec",
                    container_id=container_id,
                    stderr="exec-primary",
                )
            return super().exec(
                container_id,
                command,
                timeout_seconds=timeout_seconds,
                environment=environment,
            )

        def inspect(self, container_id: str):
            if self.fail_operations:
                raise ContainerInspectFailedError(
                    "recovery inspect failed",
                    operation="inspect",
                    container_id=container_id,
                    stderr="inspect-secondary",
                )
            return super().inspect(container_id)

    runner = DoubleFailureRunner(workspace_root=test_workspace)
    manager = ModuleContainerManager(
        runner,
        test_workspace,
        owner_namespace=OWNER_NAMESPACE,
    )
    request = _manager_request(test_workspace)
    key = ModuleContainerRegistry.registry_key(
        project_id="local",
        module_id=request.module_id,
        boundary_fingerprint=request.boundary_fingerprint,
        image_version=request.image_version,
    )
    record = manager.acquire(request, registry_key=key).record
    runner.fail_operations = True

    with pytest.raises(ContainerRuntimeUnavailableError) as exc_info:
        manager.exec_task(
            record,
            command=["echo", "value"],
            timeout_seconds=30,
            run_id="run-double-failure",
        )

    assert exc_info.value.operation == "exec"
    assert exc_info.value.stderr == "exec-primary"
    assert record.state.value == "tainted"


class TestStrictCleanupContainer:
    def _create_container(self, runner: FakeContainerRunner) -> str:
        created = runner.create(ContainerRequest(name="c1", image="img", role="service"))
        return created.container_id

    def test_stop_and_remove_success_has_no_secondary(self, test_workspace) -> None:
        runner = FakeContainerRunner(workspace_root=test_workspace)
        container_id = self._create_container(runner)
        outcome = strict_cleanup_container(runner, container_id)
        assert outcome.needs_secondary is False
        assert outcome.resource_may_remain is False
        assert not runner.exists(container_id)

    def test_stop_failure_remove_success_reports_secondary_without_leak(self, test_workspace) -> None:
        runner = StopFailRemoveOkRunner(workspace_root=test_workspace)
        container_id = self._create_container(runner)
        outcome = strict_cleanup_container(runner, container_id)
        assert outcome.needs_secondary is True
        assert outcome.stop_failed is True
        assert outcome.remove_failed is False
        assert outcome.resource_may_remain is False
        assert not runner.exists(container_id)

    def test_remove_failure_reports_leak(self, test_workspace) -> None:
        runner = RemoveFailRunner(workspace_root=test_workspace)
        container_id = self._create_container(runner)
        outcome = strict_cleanup_container(runner, container_id)
        assert outcome.needs_secondary is True
        assert outcome.remove_failed is True
        assert outcome.resource_may_remain is True
        assert runner.exists(container_id)

    def test_non_runtime_stop_exception_is_normalized(self, test_workspace) -> None:
        runner = StopWeirdFailRemoveOkRunner(workspace_root=test_workspace)
        container_id = self._create_container(runner)
        outcome = strict_cleanup_container(runner, container_id)
        assert outcome.stop_failed is True
        assert outcome.remove_failed is False
        assert outcome.resource_may_remain is False
        assert not runner.exists(container_id)

    def test_missing_remove_capability_reports_unknown_and_leak(self, test_workspace) -> None:
        runner = RemoveCapabilityMissingRunner(workspace_root=test_workspace)
        container_id = self._create_container(runner)
        outcome = strict_cleanup_container(runner, container_id)
        assert outcome.needs_secondary is True
        assert outcome.remove_executed is False
        assert outcome.remove_outcome == "unknown"
        assert outcome.remove_failed is True
        assert outcome.resource_may_remain is True
        assert outcome.container_id == container_id
        assert runner.exists(container_id)


class TestLocalContainerRuntimeRunnerRemove:
    def test_nonzero_docker_rm_preserves_registry(
        self,
        test_workspace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(workspace_root=test_workspace)
        request = ContainerRequest(name="c1", image="img")
        container_id = "docker-remove-fail-id"
        runner._requests[container_id] = request
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda command, **_kwargs: subprocess.CompletedProcess(
                ["docker", "rm", "-f", container_id],
                1,
                stdout="",
                stderr="permission denied",
            ),
        )
        with pytest.raises(ContainerCommandFailedError) as exc_info:
            runner.remove(container_id)
        assert exc_info.value.error_code == "container_command_failed"
        assert exc_info.value.operation == "remove"
        assert exc_info.value.exit_code == 1
        assert exc_info.value.stderr == "permission denied"
        assert exc_info.value.container_id == container_id
        assert container_id in runner._requests

    def test_docker_rm_timeout_preserves_registry_and_diagnosis(
        self,
        test_workspace,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        runner = LocalContainerRuntimeRunner(workspace_root=test_workspace)
        request = ContainerRequest(name="c1", image="img")
        container_id = "docker-remove-timeout-id"
        runner._requests[container_id] = request

        def timeout(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(
                cmd=["docker", "rm", "-f", container_id],
                timeout=120,
            )

        monkeypatch.setattr(subprocess, "run", timeout)
        with pytest.raises(ContainerOperationTimeoutError) as exc_info:
            runner.remove(container_id)
        assert exc_info.value.error_code == "container_operation_timeout"
        assert exc_info.value.operation == "remove"
        assert exc_info.value.timed_out is True
        assert exc_info.value.exit_code is None
        assert exc_info.value.container_id == container_id
        assert container_id in runner._requests
