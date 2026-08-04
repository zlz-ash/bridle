"""Task 5 — module interfaces, dispatch, dual gates, drift."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from bridle.agent.runtime.modification_workflow import ModificationEvent, ModificationWorkflow
from bridle.agent.safety.sandbox_policy import SandboxPolicy
from bridle.api.errors import ConflictError
from bridle.features.project_map.modify_loop_service import CONSISTENCY_GATE_ERROR, TDD_GATE_ERROR
from bridle.features.project_map.store import ProjectPlanStore
from tests.helpers.modification_workflow import freeze_test_contract_for_workflow

pytestmark = pytest.mark.usefixtures("test_workspace")


def _write(workspace: Path, rel: str, content: str) -> None:
    target = workspace / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _advance_modification(
    store: ProjectPlanStore,
    node_id: str,
    events: tuple[ModificationEvent, ...],
) -> None:
    workflow = ModificationWorkflow(store)
    for sequence, event in enumerate(events, start=1):
        if (
            event is ModificationEvent.TEST_CONTRACT_APPROVED
            and workflow.active_test_contract(node_id) is None
        ):
            freeze_test_contract_for_workflow(
                workflow,
                node_id,
                int(workflow.get(node_id)["revision"]),
            )
        workflow.apply(
            node_id,
            event=event,
            event_id=f"{node_id}-{sequence}-{event.value}",
        )


def test_mock_path_is_readonly_for_patch_policy(test_workspace: Path) -> None:
    policy = SandboxPolicy.for_run(
        run_id="r1",
        node_id="n1",
        workspace_root=test_workspace,
        allowed_files=["src/a.py", ".bridle/contracts/mod.json"],
        node_tests=[],
    ).with_readonly_files({".bridle/contracts/mod.json"})

    errors = policy.validate_patch_path(".bridle/contracts/mod.json")
    assert errors
    assert "readonly" in errors[0].lower()


def test_consistency_gate_rejects_undeclared_exposed_symbols(test_workspace: Path) -> None:
    store = ProjectPlanStore(test_workspace, project_id="consistency")
    store.initialize()
    store.declare_module_interface(
        from_module="consumer",
        to_module="provider",
        symbol="fetch",
        signature={"params": []},
        contract={"file_path": ".bridle/contracts/fetch.json", "returns": {}},
    )

    with pytest.raises(ConflictError) as error:
        store.verify_node("consumer", exposed_symbols={"fetch", "secret_leak"})
    assert error.value.api_error.code == CONSISTENCY_GATE_ERROR


def test_consistency_gate_rejects_exposed_symbols_when_no_interface_map(test_workspace: Path) -> None:
    store = ProjectPlanStore(test_workspace, project_id="consistency-empty")
    store.initialize()

    connection = sqlite3.connect(store.database_path)
    try:
        connection.execute(
            "INSERT INTO plan_nodes(id, node_type, title, goal, payload, status) "
            "VALUES ('n-empty', 'module', 'n', 'g', '{}', 'verifying')"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(ConflictError) as error:
        store.verify_node("n-empty", exposed_symbols={"anything"})
    assert error.value.api_error.code == CONSISTENCY_GATE_ERROR

    connection = sqlite3.connect(store.database_path)
    try:
        status = connection.execute(
            "SELECT status FROM plan_nodes WHERE id = 'n-empty'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert status == "failed"


def test_tdd_gate_rejects_red_without_green(test_workspace: Path) -> None:
    store = ProjectPlanStore(test_workspace, project_id="tdd-red-only")
    store.initialize()

    connection = sqlite3.connect(store.database_path)
    try:
        connection.execute(
            "INSERT INTO plan_nodes(id, node_type, title, goal, payload, status) "
            "VALUES ('n-red', 'module', 'n', 'g', '{}', 'verifying')"
        )
        connection.commit()
    finally:
        connection.close()

    _advance_modification(
        store,
        "n-red",
        (
            ModificationEvent.START,
            ModificationEvent.TEST_CONTRACT_APPROVED,
            ModificationEvent.RED_ALLOWED,
            ModificationEvent.RED_VERIFICATION_STARTED,
            ModificationEvent.RED_CONFIRMED,
            ModificationEvent.IMPLEMENTATION_STARTED,
        ),
    )

    with pytest.raises(ConflictError) as error:
        store.verify_node("n-red", exposed_symbols=set())
    assert error.value.api_error.code == TDD_GATE_ERROR

    connection = sqlite3.connect(store.database_path)
    try:
        status = connection.execute(
            "SELECT status FROM plan_nodes WHERE id = 'n-red'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert status == "verifying"


def test_tdd_gate_rejects_without_red(test_workspace: Path) -> None:
    store = ProjectPlanStore(test_workspace, project_id="tdd-gate")
    store.initialize()

    connection = sqlite3.connect(store.database_path)
    try:
        connection.execute(
            "INSERT INTO plan_nodes(id, node_type, title, goal, payload, status) "
            "VALUES ('n1', 'module', 'n', 'g', '{}', 'verifying')"
        )
        connection.commit()
    finally:
        connection.close()

    _advance_modification(store, "n1", (ModificationEvent.START,))

    with pytest.raises(ConflictError) as error:
        store.verify_node("n1", exposed_symbols=set())
    assert error.value.api_error.code == TDD_GATE_ERROR
    assert store.get_node("n1")["status"] == "verifying"


def test_dispatch_and_complete_node_flow(test_workspace: Path) -> None:
    _write(test_workspace, "svc.py", "def run():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="dispatch-flow")
    store.initialize()

    connection = sqlite3.connect(store.database_path)
    try:
        connection.execute(
            "INSERT INTO plan_nodes(id, node_type, title, goal, payload, status) "
            "VALUES ('svc', 'module', 'svc', 'run service', ?, 'ready')",
            (json.dumps({"files": ["svc.py"]}),),
        )
        connection.commit()
    finally:
        connection.close()

    dispatched = store.dispatch_child_agent(
        "svc",
        target_role="executing",
        parent_turn_id="turn-flow",
        owner_session_id="session-flow",
    )
    assert dispatched["status"] == "queued"
    assert store.get_node("svc")["status"] == "executing"

    _advance_modification(
        store,
        "svc",
        (
            ModificationEvent.START,
            ModificationEvent.TEST_CONTRACT_APPROVED,
            ModificationEvent.RED_ALLOWED,
            ModificationEvent.RED_VERIFICATION_STARTED,
            ModificationEvent.RED_CONFIRMED,
            ModificationEvent.IMPLEMENTATION_STARTED,
            ModificationEvent.SUBMITTED,
            ModificationEvent.FINAL_VERIFICATION_STARTED,
            ModificationEvent.FINAL_VERIFICATION_PASSED,
        ),
    )

    node = store.verify_node("svc", exposed_symbols=set())
    assert node["status"] == "completed"


def test_dispatch_persists_plan_state_and_spawn_fact_atomically(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(test_workspace, "worker.py", "def run():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="spawn-atomic")
    store.initialize()
    with closing(sqlite3.connect(store.database_path)) as connection:
        connection.execute(
            "INSERT INTO plan_nodes(id, node_type, title, goal, payload, status) "
            "VALUES ('worker', 'module', 'worker', 'run', ?, 'ready')",
            (json.dumps({"files": ["worker.py"]}),),
        )
        connection.commit()
    before_seq = store.latest_change_seq()

    original_record_change = store._record_change

    def fail_record_change(*args, **kwargs):
        raise RuntimeError("commit_failed")

    monkeypatch.setattr(store, "_record_change", fail_record_change)
    with pytest.raises(RuntimeError, match="commit_failed"):
        store.dispatch_child_agent(
            "worker",
            target_role="executing",
            parent_turn_id="turn-atomic",
            owner_session_id="session-atomic",
        )
    with closing(sqlite3.connect(store.database_path)) as connection:
        assert connection.execute(
            "SELECT status FROM plan_nodes WHERE id='worker'"
        ).fetchone()[0] == "ready"
        assert connection.execute(
            "SELECT COUNT(*) FROM child_attempts WHERE node_id='worker'"
        ).fetchone()[0] == 0
    assert store.latest_change_seq() == before_seq

    monkeypatch.setattr(store, "_record_change", original_record_change)
    dispatched = store.dispatch_child_agent(
        "worker",
        target_role="executing",
        parent_turn_id="turn-atomic",
        owner_session_id="session-atomic",
    )
    with closing(sqlite3.connect(store.database_path)) as connection:
        fact = connection.execute(
            "SELECT attempt_id, target_role, parent_turn_id, owner_session_id, status "
            "FROM child_attempts WHERE node_id='worker'"
        ).fetchone()
    assert dispatched["status"] == "queued"
    assert tuple(fact) == (
        dispatched["attempt_id"],
        "executing",
        "turn-atomic",
        "session-atomic",
        "queued",
    )
    assert store.latest_change_seq() == before_seq + 1


def test_child_result_updates_plan_and_receipt_atomically_and_idempotently(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(test_workspace, "child.py", "def run():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="child-result-atomic")
    store.initialize()
    with closing(sqlite3.connect(store.database_path)) as connection:
        connection.execute(
            "INSERT INTO plan_nodes(id, node_type, title, goal, payload, status) "
            "VALUES ('child', 'module', 'child', 'run', '{}', 'ready')"
        )
        connection.commit()
    attempt = store.dispatch_child_agent(
        "child",
        target_role="executing",
        parent_turn_id="turn-result",
        owner_session_id="session-result",
    )
    assert store.mark_child_provider_started(
        attempt["attempt_id"],
        owner_parent_active=True,
    )
    result_message_id = f"child-result-{attempt['attempt_id']}"
    store.persist_child_result(
        attempt["attempt_id"],
        result_message_id=result_message_id,
        status="completed",
        result={"summary": "done"},
    )
    before_seq = store.latest_change_seq()

    original_record_change = store._record_change

    def fail_record_change(*args, **kwargs):
        raise RuntimeError("result_commit_failed")

    monkeypatch.setattr(store, "_record_change", fail_record_change)
    with pytest.raises(RuntimeError, match="result_commit_failed"):
        store.resolve_child_result(
            attempt["attempt_id"],
            owner_parent_status="running",
        )
    with closing(sqlite3.connect(store.database_path)) as connection:
        assert connection.execute(
            "SELECT status FROM plan_nodes WHERE id='child'"
        ).fetchone()[0] == "executing"
        assert connection.execute(
            "SELECT node_resolution FROM child_attempt_results WHERE attempt_id = ?",
            (attempt["attempt_id"],),
        ).fetchone()[0] == "pending"

    monkeypatch.setattr(store, "_record_change", original_record_change)
    first = store.resolve_child_result(
        attempt["attempt_id"],
        owner_parent_status="running",
    )
    duplicate = store.resolve_child_result(
        attempt["attempt_id"],
        owner_parent_status="interrupted",
    )

    assert first["node_resolution"] == "applied"
    assert duplicate["node_resolution"] == "applied"
    assert store.get_node("child")["status"] == "completed"
    assert store.latest_change_seq() == before_seq + 1
    with closing(sqlite3.connect(store.database_path)) as connection:
        assert connection.execute(
            "SELECT attempt_id, result_message_id, result_status, node_resolution "
            "FROM child_attempt_results"
        ).fetchone() == (
            attempt["attempt_id"],
            result_message_id,
            "completed",
            "applied",
        )
        assert connection.execute(
            "SELECT status FROM child_attempts WHERE node_id='child'"
        ).fetchone()[0] == "completed"


def test_external_code_change_marks_drifted_node(test_workspace: Path) -> None:
    _write(test_workspace, "node.py", "def run():\n    return 1\n")
    store = ProjectPlanStore(test_workspace, project_id="drift")
    store.initialize()

    connection = sqlite3.connect(store.database_path)
    try:
        connection.execute(
            "INSERT INTO plan_nodes(id, node_type, title, goal, payload, status) "
            "VALUES ('n-drift', 'module', 'n', 'g', ?, 'ready')",
            (json.dumps({"files": ["node.py", "missing.py"]}),),
        )
        connection.commit()
    finally:
        connection.close()

    _write(test_workspace, "node.py", "def run():\n    return 2\n")
    store.refresh_code_paths(["node.py"])

    connection = sqlite3.connect(store.database_path)
    try:
        status = connection.execute(
            "SELECT status FROM plan_nodes WHERE id = 'n-drift'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert status == "drifted"
