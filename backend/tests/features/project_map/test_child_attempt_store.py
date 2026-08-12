"""RED contracts for durable child attempts in the project-local plan store."""
from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from bridle.api.errors import ConflictError
from bridle.features.project_map.store import ProjectPlanStore
from bridle.logging.facade import LoggingFacade
from bridle.logging.schema import LogEvent


class CapturingSink:
    def __init__(self) -> None:
        self.events: list[LogEvent] = []

    def emit(self, event: LogEvent) -> None:
        self.events.append(event)


def _insert_node(store: ProjectPlanStore, node_id: str) -> None:
    with closing(sqlite3.connect(store.database_path)) as connection:
        connection.execute(
            "INSERT INTO plan_nodes(id, node_type, title, goal, payload, status) "
            "VALUES (?, 'module', ?, 'run child', '{}', 'ready')",
            (node_id, node_id),
        )
        connection.commit()


def _store(
    test_workspace: Path,
    *,
    project_id: str,
    node_ids: tuple[str, ...],
    facade: LoggingFacade | None = None,
) -> ProjectPlanStore:
    store = ProjectPlanStore(test_workspace, project_id=project_id, facade=facade)
    store.ensure_schema()
    for node_id in node_ids:
        _insert_node(store, node_id)
    return store


def _dispatch(
    store: ProjectPlanStore,
    node_id: str,
    *,
    target_role: str = "executing",
    parent_turn_id: str = "turn-1",
    owner_session_id: str = "session-1",
    candidate_id: str = "candidate-1",
) -> dict[str, Any]:
    return store.dispatch_child_agent(
        node_id,
        target_role=target_role,
        parent_turn_id=parent_turn_id,
        owner_session_id=owner_session_id,
        dispatch_parameters={"candidate_id": candidate_id},
    )


def _tables(database_path: Path) -> set[str]:
    with closing(sqlite3.connect(database_path)) as connection:
        return {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }


def _columns(database_path: Path, table: str) -> set[str]:
    with closing(sqlite3.connect(database_path)) as connection:
        return {
            str(row[1])
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }


def _indexes(database_path: Path, table: str) -> dict[str, list[str]]:
    with closing(sqlite3.connect(database_path)) as connection:
        names = {
            str(row[1])
            for row in connection.execute(f"PRAGMA index_list({table})").fetchall()
        }
        return {
            name: [
                str(row[2])
                for row in connection.execute(
                    f"PRAGMA index_info('{name}')"
                ).fetchall()
            ]
            for name in names
        }


def test_legacy_child_tables_are_replaced_by_attempt_schema(test_workspace: Path) -> None:
    store = ProjectPlanStore(test_workspace, project_id="legacy-child-schema")
    store.database_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store.database_path)) as connection:
        connection.executescript(
            """
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO metadata(key, value) VALUES ('project_id', 'legacy-child-schema');
            CREATE TABLE child_spawn_facts (
                message_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL UNIQUE,
                target_role TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
            );
            CREATE TABLE child_result_receipts (
                message_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL,
                result_status TEXT NOT NULL,
                result_json TEXT NOT NULL DEFAULT '{}'
            );
            INSERT INTO child_spawn_facts(message_id, node_id, target_role)
            VALUES ('legacy-spawn', 'legacy-node', 'executing');
            INSERT INTO child_result_receipts(message_id, node_id, result_status)
            VALUES ('legacy-result', 'legacy-node', 'failed');
            """
        )

    store.ensure_schema()

    tables = _tables(store.database_path)
    assert "child_spawn_facts" not in tables
    assert "child_result_receipts" not in tables
    assert {"child_attempts", "child_attempt_results"}.issubset(tables)
    assert {
        "attempt_id",
        "node_id",
        "parent_turn_id",
        "owner_session_id",
        "dispatch_fingerprint",
        "target_role",
        "generation",
        "status",
        "provider_request_state",
        "supersedes_attempt_id",
    }.issubset(_columns(store.database_path, "child_attempts"))
    assert _indexes(store.database_path, "child_attempts")[
        "ix_child_attempts_owner_status_generation"
    ] == ["owner_session_id", "status", "generation"]
    assert {
        "attempt_id",
        "result_message_id",
        "result_status",
        "result_json",
        "node_resolution",
        "node_resolved_at",
    }.issubset(_columns(store.database_path, "child_attempt_results"))


def test_active_dispatch_is_fingerprint_idempotent_and_cross_role_conflicts(
    test_workspace: Path,
) -> None:
    store = _store(test_workspace, project_id="active-idempotency", node_ids=("worker",))

    first = _dispatch(store, "worker")
    duplicate = _dispatch(store, "worker")

    assert duplicate["attempt_id"] == first["attempt_id"]
    assert duplicate["generation"] == first["generation"] == 1
    assert duplicate["provider_request_state"] == "queued"
    with pytest.raises(ConflictError) as exc:
        _dispatch(store, "worker", target_role="mapping")
    assert exc.value.api_error.code == "child_attempt_conflict"


def test_plan_node_returns_current_execution_summary(test_workspace: Path) -> None:
    store = _store(
        test_workspace,
        project_id="current-execution-summary",
        node_ids=("worker", "never-dispatched"),
    )
    assert store.get_node("never-dispatched")["current_execution"] is None

    first = _dispatch(store, "worker")
    store.persist_child_result(
        first["attempt_id"],
        result_message_id="current-result-1",
        status="failed",
        result={"error_code": "first_failed"},
    )
    second = _dispatch(store, "worker")

    active = store.get_node("worker")["current_execution"]
    assert set(active) == {
        "attempt_id",
        "target_role",
        "generation",
        "status",
        "provider_request_state",
        "started_at",
        "finished_at",
        "result_status",
    }
    assert active["attempt_id"] == second["attempt_id"]
    assert active["generation"] == 2
    assert active["status"] == "queued"
    assert active["result_status"] is None

    store.persist_child_result(
        second["attempt_id"],
        result_message_id="current-result-2",
        status="completed",
        result={"summary": "done"},
    )
    terminal = store.get_node("worker")["current_execution"]

    assert set(terminal) == {
        "attempt_id",
        "target_role",
        "generation",
        "status",
        "provider_request_state",
        "started_at",
        "finished_at",
        "result_status",
    }
    assert terminal["attempt_id"] == second["attempt_id"]
    assert terminal["generation"] == 2
    assert terminal["status"] == "completed"
    assert terminal["result_status"] == "completed"

    with (
        closing(sqlite3.connect(store.database_path)) as connection,
        pytest.raises(
            sqlite3.IntegrityError,
            match="UNIQUE constraint failed: child_attempts.node_id, child_attempts.generation",
        ),
    ):
        connection.execute(
            "INSERT INTO child_attempts("
            "attempt_id, node_id, parent_turn_id, owner_session_id, "
            "dispatch_fingerprint, target_role, generation, status, "
            "provider_request_state, supersedes_attempt_id, created_at, "
            "started_at, finished_at"
            ") SELECT ?, node_id, parent_turn_id, owner_session_id, "
            "dispatch_fingerprint, target_role, generation, status, "
            "provider_request_state, supersedes_attempt_id, created_at, "
            "started_at, finished_at FROM child_attempts WHERE attempt_id = ?",
            ("duplicate-generation", second["attempt_id"]),
        )
    assert len(store.list_child_attempts_for_recovery()) == 2

    with closing(sqlite3.connect(store.database_path)) as connection:
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT attempt_id FROM child_attempts "
            "WHERE owner_session_id = ? AND status = ? ORDER BY generation",
            ("owner-session", "queued"),
        ).fetchall()
    details = [str(row[3]) for row in plan]
    assert any("ix_child_attempts_owner_status_generation" in item for item in details)
    assert all("SCAN child_attempts" not in item for item in details)
    assert all("USE TEMP B-TREE" not in item for item in details)


def test_two_connections_create_one_active_attempt_and_one_provider_claim(
    test_workspace: Path,
) -> None:
    first_store = _store(
        test_workspace,
        project_id="concurrent-active",
        node_ids=("worker",),
    )
    second_store = ProjectPlanStore(test_workspace, project_id="concurrent-active")
    second_store.ensure_schema()
    dispatch_barrier = threading.Barrier(2)

    def dispatch(store: ProjectPlanStore) -> dict[str, Any]:
        dispatch_barrier.wait(timeout=5)
        return _dispatch(store, "worker")

    with ThreadPoolExecutor(max_workers=2) as executor:
        attempts = list(executor.map(dispatch, (first_store, second_store)))

    assert {attempt["attempt_id"] for attempt in attempts} == {attempts[0]["attempt_id"]}
    with closing(sqlite3.connect(first_store.database_path)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM child_attempts").fetchone()[0] == 1

    claim_barrier = threading.Barrier(2)

    def claim(store: ProjectPlanStore) -> bool:
        claim_barrier.wait(timeout=5)
        return store.mark_child_provider_started(
            attempts[0]["attempt_id"],
            owner_parent_active=True,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(executor.map(claim, (first_store, second_store)))

    assert sorted(claims) == [False, True]
    persisted = first_store.get_child_attempt(attempts[0]["attempt_id"])
    assert persisted["provider_request_state"] == "started"


def test_concurrent_terminal_retry_creates_one_new_generation(test_workspace: Path) -> None:
    first_store = _store(
        test_workspace,
        project_id="concurrent-retry",
        node_ids=("worker",),
    )
    original = _dispatch(first_store, "worker")
    assert first_store.mark_child_provider_started(
        original["attempt_id"], owner_parent_active=True
    )
    first_store.persist_child_result(
        original["attempt_id"],
        result_message_id="result-generation-1",
        status="failed",
        result={"error_code": "child_failed"},
    )

    second_store = ProjectPlanStore(test_workspace, project_id="concurrent-retry")
    second_store.ensure_schema()
    barrier = threading.Barrier(2)

    def retry(store: ProjectPlanStore) -> dict[str, Any]:
        barrier.wait(timeout=5)
        return _dispatch(store, "worker", parent_turn_id="turn-2")

    with ThreadPoolExecutor(max_workers=2) as executor:
        retries = list(executor.map(retry, (first_store, second_store)))

    assert {attempt["attempt_id"] for attempt in retries} == {retries[0]["attempt_id"]}
    assert retries[0]["attempt_id"] != original["attempt_id"]
    assert retries[0]["generation"] == 2
    assert retries[0]["supersedes_attempt_id"] == original["attempt_id"]
    with closing(sqlite3.connect(first_store.database_path)) as connection:
        rows = connection.execute(
            "SELECT generation, status FROM child_attempts ORDER BY generation"
        ).fetchall()
    assert rows == [(1, "failed"), (2, "queued")]


def test_queued_attempt_is_interrupted_when_owner_parent_is_not_active(
    test_workspace: Path,
) -> None:
    captured = CapturingSink()
    store = _store(
        test_workspace,
        project_id="owner-interrupted",
        node_ids=("worker",),
        facade=LoggingFacade(sinks=[captured]),
    )
    attempt = _dispatch(store, "worker")

    claimed = store.mark_child_provider_started(
        attempt["attempt_id"],
        owner_parent_active=False,
    )
    duplicate = store.mark_child_provider_started(
        attempt["attempt_id"],
        owner_parent_active=False,
    )

    assert claimed is False
    assert duplicate is False
    persisted = store.get_child_attempt(attempt["attempt_id"])
    assert persisted["status"] == "interrupted"
    assert persisted["provider_request_state"] == "queued"
    interrupted = [
        event
        for event in captured.events
        if event.action == "runtime_child.attempt_interrupted"
    ]
    assert [event.status for event in interrupted] == ["completed", "existing"]
    for event in interrupted:
        assert event.detail["attempt_id"] == attempt["attempt_id"]
        assert event.detail["provider_request_state"] == "queued"
        assert event.detail["reason"] == "owner_parent_inactive"


@pytest.mark.parametrize("provider_started", (False, True))
def test_restart_interrupts_orphan_without_replaying_provider(
    test_workspace: Path,
    provider_started: bool,
) -> None:
    captured = CapturingSink()
    store = _store(
        test_workspace,
        project_id=f"restart-orphan-{provider_started}",
        node_ids=("worker",),
        facade=LoggingFacade(sinks=[captured]),
    )
    attempt = _dispatch(store, "worker")
    if provider_started:
        assert store.mark_child_provider_started(
            attempt["attempt_id"],
            owner_parent_active=True,
        )

    first = store.recover_child_attempt_after_restart(
        attempt["attempt_id"],
        result_message_id=f"child-result-{attempt['attempt_id']}",
    )
    duplicate = store.recover_child_attempt_after_restart(
        attempt["attempt_id"],
        result_message_id="must-not-replace-the-frozen-result",
    )

    expected_request_state = "started" if provider_started else "queued"
    assert first == duplicate
    assert first["attempt"]["status"] == "interrupted"
    assert first["attempt"]["provider_request_state"] == expected_request_state
    assert first["result"]["result_status"] == "interrupted"
    assert first["result"]["result_message_id"] == (
        f"child-result-{attempt['attempt_id']}"
    )
    assert first["result"]["result"] == {
        "error_code": "child_provider_result_unknown_after_restart",
        "provider_request_state": expected_request_state,
    }
    recoverable = store.list_child_attempts_for_recovery()
    assert [item["attempt"]["attempt_id"] for item in recoverable] == [
        attempt["attempt_id"]
    ]
    interrupted = [
        event
        for event in captured.events
        if event.action == "runtime_child.attempt_interrupted"
    ]
    assert [event.status for event in interrupted] == ["completed", "existing"]
    for event in interrupted:
        assert event.detail["attempt_id"] == attempt["attempt_id"]
        assert event.detail["provider_request_state"] == expected_request_state
        assert event.detail["reason"] == "restart_provider_result_unknown"


def test_restart_preserves_existing_durable_child_result(test_workspace: Path) -> None:
    store = _store(
        test_workspace,
        project_id="restart-existing-result",
        node_ids=("worker",),
    )
    attempt = _dispatch(store, "worker")
    assert store.mark_child_provider_started(
        attempt["attempt_id"],
        owner_parent_active=True,
    )
    original = store.persist_child_result(
        attempt["attempt_id"],
        result_message_id="result-before-restart",
        status="completed",
        result={"summary": "provider completed once"},
    )

    recovered = store.recover_child_attempt_after_restart(
        attempt["attempt_id"],
        result_message_id="replacement-must-not-win",
    )

    assert recovered["attempt"]["status"] == "completed"
    assert recovered["attempt"]["provider_request_state"] == "finished"
    assert recovered["result"] == original


def test_late_old_result_is_immutable_and_resolves_stale_without_mutating_new_attempt(
    test_workspace: Path,
) -> None:
    store = _store(test_workspace, project_id="late-old-result", node_ids=("worker",))
    old = _dispatch(store, "worker")
    assert store.mark_child_provider_started(old["attempt_id"], owner_parent_active=True)
    store.persist_child_result(
        old["attempt_id"],
        result_message_id="result-old",
        status="failed",
        result={"value": "original"},
    )
    current = _dispatch(store, "worker", parent_turn_id="turn-2")

    store.persist_child_result(
        old["attempt_id"],
        result_message_id="result-old",
        status="completed",
        result={"value": "late-overwrite"},
    )
    stale = store.resolve_child_result(
        old["attempt_id"],
        owner_parent_status="running",
    )

    assert stale["node_resolution"] == "skipped_stale"
    with closing(sqlite3.connect(store.database_path)) as connection:
        old_result = connection.execute(
            "SELECT result_status, result_json, node_resolution "
            "FROM child_attempt_results WHERE attempt_id = ?",
            (old["attempt_id"],),
        ).fetchone()
        current_row = connection.execute(
            "SELECT generation, status FROM child_attempts WHERE attempt_id = ?",
            (current["attempt_id"],),
        ).fetchone()
        node_status = connection.execute(
            "SELECT status FROM plan_nodes WHERE id = 'worker'"
        ).fetchone()[0]
    assert old_result[0] == "failed"
    assert json.loads(old_result[1]) == {"value": "original"}
    assert old_result[2] == "skipped_stale"
    assert current_row == (2, "queued")
    assert node_status == "executing"


@pytest.mark.parametrize(
    ("owner_parent_status", "expected_resolution"),
    (("running", "applied"), ("interrupted", "skipped_owner_terminal")),
)
def test_node_resolution_is_persisted_once(
    test_workspace: Path,
    owner_parent_status: str,
    expected_resolution: str,
) -> None:
    node_id = f"worker-{owner_parent_status}"
    store = _store(
        test_workspace,
        project_id=f"node-resolution-{owner_parent_status}",
        node_ids=(node_id,),
    )
    attempt = _dispatch(store, node_id)
    assert store.mark_child_provider_started(attempt["attempt_id"], owner_parent_active=True)
    store.persist_child_result(
        attempt["attempt_id"],
        result_message_id=f"result-{owner_parent_status}",
        status="completed",
        result={"summary": "done"},
    )

    first = store.resolve_child_result(
        attempt["attempt_id"],
        owner_parent_status=owner_parent_status,
    )
    duplicate = store.resolve_child_result(
        attempt["attempt_id"],
        owner_parent_status="running" if owner_parent_status != "running" else "interrupted",
    )

    assert first["node_resolution"] == expected_resolution
    assert duplicate["node_resolution"] == expected_resolution
    with closing(sqlite3.connect(store.database_path)) as connection:
        resolution = connection.execute(
            "SELECT node_resolution, node_resolved_at "
            "FROM child_attempt_results WHERE attempt_id = ?",
            (attempt["attempt_id"],),
        ).fetchone()
        node_status = connection.execute(
            "SELECT status FROM plan_nodes WHERE id = ?",
            (node_id,),
        ).fetchone()[0]
    assert resolution[0] == expected_resolution
    assert resolution[1] is not None
    assert node_status == ("completed" if expected_resolution == "applied" else "executing")


def test_sidecar_dispatch_uses_attempt_contract_and_moves_node_to_verifying(
    test_workspace: Path,
) -> None:
    store = _store(test_workspace, project_id="sidecar-attempt", node_ids=("worker",))

    attempt = _dispatch(store, "worker", target_role="sidecar")

    assert attempt["target_role"] == "sidecar"
    assert attempt["generation"] == 1
    with closing(sqlite3.connect(store.database_path)) as connection:
        node_status = connection.execute(
            "SELECT status FROM plan_nodes WHERE id = 'worker'"
        ).fetchone()[0]
    assert node_status == "verifying"


def test_cancelled_attempt_result_is_immutable_and_resolves_cancelled(
    test_workspace: Path,
) -> None:
    store = _store(test_workspace, project_id="cancelled-attempt", node_ids=("worker",))
    attempt = _dispatch(store, "worker")

    cancelled = store.cancel_child_attempt(
        attempt["attempt_id"],
        result_message_id="result-cancelled",
    )
    duplicate = store.cancel_child_attempt(
        attempt["attempt_id"],
        result_message_id="result-cancelled-duplicate",
    )
    late = store.persist_child_result(
        attempt["attempt_id"],
        result_message_id="result-late-provider",
        status="completed",
        result={"summary": "must not overwrite cancellation"},
    )

    assert cancelled["status"] == duplicate["status"] == "cancelled"
    assert late["result_message_id"] == "result-cancelled"
    durable = store.get_child_attempt_result(attempt["attempt_id"])
    assert durable["result_status"] == "cancelled"
    assert durable["result"] == {"error_code": "child_cancelled"}
    assert durable["node_resolution"] == "pending"

    resolved = store.resolve_child_result(
        attempt["attempt_id"],
        owner_parent_status="cancelled",
    )

    assert resolved["node_resolution"] == "skipped_cancelled"
    assert store.get_child_attempt_result(attempt["attempt_id"])[
        "node_resolution"
    ] == "skipped_cancelled"
    with closing(sqlite3.connect(store.database_path)) as connection:
        node_status = connection.execute(
            "SELECT status FROM plan_nodes WHERE id = 'worker'"
        ).fetchone()[0]
    assert node_status == "executing"
