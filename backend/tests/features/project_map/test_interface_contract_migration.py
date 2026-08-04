"""Contract tests for the interface-contract naming and legacy schema migration."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from bridle.features.project_map.store import ProjectPlanStore


def _write(workspace: Path, rel: str, content: str) -> None:
    target = workspace / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_semantic_synthesis_publishes_interface_contract_artifacts(test_workspace: Path) -> None:
    _write(test_workspace, "core/lib.py", "def value():\n    return 1\n")
    _write(
        test_workspace,
        "svc/api.py",
        "from core.lib import value\n\n\ndef api():\n    return value()\n",
    )

    store = ProjectPlanStore(test_workspace, project_id="interface-contract-synthesis")
    store.initialize()

    candidate = store.list_module_interface_candidates()["items"][0]
    artifact = store.list_interface_contract_artifacts()["items"][0]

    assert candidate["contract_file_path"].startswith(".bridle/semantic-map/contracts/")
    assert candidate["contract_hash"]
    assert "mock_file_path" not in candidate
    assert "mock_hash" not in candidate
    assert artifact["file_path"] == candidate["contract_file_path"]
    assert artifact["file_hash"] == candidate["contract_hash"]
    assert (test_workspace / Path(*artifact["file_path"].split("/"))).is_file()
    assert (test_workspace / "core" / "lib.py").read_text(encoding="utf-8") == (
        "def value():\n    return 1\n"
    )
    assert (test_workspace / "svc" / "api.py").read_text(encoding="utf-8") == (
        "from core.lib import value\n\n\ndef api():\n    return value()\n"
    )


def test_legacy_interface_schema_migrates_once_without_data_loss(test_workspace: Path) -> None:
    database_path = test_workspace / ".bridle" / "plan.db"
    database_path.parent.mkdir(parents=True)
    contract_payload = {
        "interface_candidate_id": "iface-candidate-1",
        "from_module": "core",
        "to_module": "svc",
    }
    legacy_path = ".bridle/semantic-map/mocks/core__to__svc.json"
    migrated_path = ".bridle/semantic-map/contracts/core__to__svc.json"
    legacy_file = test_workspace / Path(*legacy_path.split("/"))
    legacy_file.parent.mkdir(parents=True)
    legacy_file.write_text("legacy contract\n", encoding="utf-8")
    legacy_hash = hashlib.sha256(legacy_file.read_bytes()).hexdigest()
    legacy_mock_payload = {
        "file_path": legacy_path,
        "mock_hash": legacy_hash,
        "interface_candidate_id": "iface-candidate-1",
    }
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.executescript(
            """
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO metadata(key, value) VALUES
              ('schema_version', '10'), ('store_kind', 'plan'), ('project_id', 'legacy-project');
            CREATE TABLE module_interface_candidates (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL, from_module TEXT NOT NULL,
                to_module TEXT NOT NULL, from_candidate_id TEXT NOT NULL,
                to_candidate_id TEXT NOT NULL, symbol TEXT NOT NULL,
                signature TEXT NOT NULL DEFAULT '{}', evidence TEXT NOT NULL DEFAULT '{}',
                mock_file_path TEXT NOT NULL DEFAULT '', mock_hash TEXT NOT NULL DEFAULT '',
                confidence REAL NOT NULL, status TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, confirmed_at TEXT
            );
            CREATE TABLE interface_mock_artifacts (
                id TEXT PRIMARY KEY, interface_candidate_id TEXT NOT NULL,
                file_path TEXT NOT NULL, file_hash TEXT NOT NULL, status TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE module_interfaces (
                id TEXT PRIMARY KEY, from_module TEXT NOT NULL, to_module TEXT NOT NULL,
                symbol TEXT NOT NULL, signature TEXT, mock TEXT, confidence REAL,
                status TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        connection.execute(
            "INSERT INTO module_interface_candidates("
            "id, run_id, from_module, to_module, from_candidate_id, to_candidate_id, symbol, "
            "signature, evidence, mock_file_path, mock_hash, confidence, status, created_at, confirmed_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "iface-candidate-1",
                "run-1",
                "core",
                "svc",
                "core-candidate",
                "svc-candidate",
                "svc_boundary",
                "{}",
                "{}",
                legacy_mock_payload["file_path"],
                legacy_mock_payload["mock_hash"],
                0.8,
                "confirmed",
                "2026-01-01T00:00:00+00:00",
                "2026-01-01T00:00:01+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO interface_mock_artifacts VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy-artifact",
                "iface-candidate-1",
                legacy_mock_payload["file_path"],
                legacy_mock_payload["mock_hash"],
                "confirmed",
                json.dumps({"mock": contract_payload}),
                "2026-01-01T00:00:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO module_interfaces("
            "id, from_module, to_module, symbol, signature, mock, confidence, status"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "iface-iface-candidate-1",
                "core",
                "svc",
                "svc_boundary",
                "{}",
                json.dumps(legacy_mock_payload),
                0.8,
                "declared",
            ),
        )

    reopened = ProjectPlanStore.open_existing(test_workspace)
    reopened_again = ProjectPlanStore.open_existing(test_workspace)
    candidate = reopened.list_module_interface_candidates()["items"][0]
    artifact = reopened.list_interface_contract_artifacts()["items"][0]
    published = reopened.module_interfaces_for_module("svc")[0]

    assert candidate["contract_file_path"] == migrated_path
    assert candidate["contract_hash"] == legacy_hash
    assert artifact["id"] == "legacy-artifact"
    assert artifact["payload"]["contract"] == contract_payload
    assert published["contract"]["file_path"] == migrated_path
    assert published["contract"]["contract_hash"] == legacy_hash
    assert not legacy_file.exists()
    assert (test_workspace / Path(*migrated_path.split("/"))).read_text(encoding="utf-8") == (
        "legacy contract\n"
    )
    with closing(sqlite3.connect(database_path)) as connection:
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        candidate_columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(module_interface_candidates)")
        }
        published_columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(module_interfaces)")
        }
    assert "interface_contract_artifacts" in tables
    assert "interface_mock_artifacts" not in tables
    assert {"contract_file_path", "contract_hash"} <= candidate_columns
    assert {"mock_file_path", "mock_hash"}.isdisjoint(candidate_columns)
    assert "contract" in published_columns
    assert "mock" not in published_columns
    del reopened_again
    del reopened


@pytest.mark.parametrize(
    ("published_payload", "artifact_payload"),
    [
        ("not-json", json.dumps({"mock": {"value": 1}})),
        (json.dumps(["not", "an", "object"]), json.dumps({"mock": {"value": 1}})),
        ("", json.dumps({"mock": {"value": 1}})),
        (None, json.dumps({"mock": {"value": 1}})),
        (json.dumps({"file_path": "legacy.json"}), "not-json"),
        (json.dumps({"file_path": "legacy.json"}), json.dumps(["not", "an", "object"])),
        (json.dumps({"file_path": "legacy.json"}), ""),
        (json.dumps({"file_path": "legacy.json"}), None),
    ],
)
def test_legacy_interface_schema_rejects_lossy_payload_migration(
    test_workspace: Path,
    published_payload: str | None,
    artifact_payload: str | None,
) -> None:
    database_path = test_workspace / ".bridle" / "plan.db"
    database_path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.executescript(
            """
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO metadata(key, value) VALUES
              ('schema_version', '10'), ('store_kind', 'plan'), ('project_id', 'legacy-project');
            CREATE TABLE module_interface_candidates (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL, from_module TEXT NOT NULL,
                to_module TEXT NOT NULL, from_candidate_id TEXT NOT NULL,
                to_candidate_id TEXT NOT NULL, symbol TEXT NOT NULL,
                signature TEXT NOT NULL DEFAULT '{}', evidence TEXT NOT NULL DEFAULT '{}',
                mock_file_path TEXT NOT NULL DEFAULT '', mock_hash TEXT NOT NULL DEFAULT '',
                confidence REAL NOT NULL, status TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, confirmed_at TEXT
            );
            CREATE TABLE interface_mock_artifacts (
                id TEXT PRIMARY KEY, interface_candidate_id TEXT NOT NULL,
                file_path TEXT NOT NULL, file_hash TEXT NOT NULL, status TEXT NOT NULL,
                payload TEXT DEFAULT '{}', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE module_interfaces (
                id TEXT PRIMARY KEY, from_module TEXT NOT NULL, to_module TEXT NOT NULL,
                symbol TEXT NOT NULL, signature TEXT, mock TEXT, confidence REAL,
                status TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        connection.execute(
            "INSERT INTO module_interfaces(id, from_module, to_module, symbol, mock, status) "
            "VALUES ('iface-1', 'core', 'svc', 'boundary', ?, 'declared')",
            (published_payload,),
        )
        connection.execute(
            "INSERT INTO interface_mock_artifacts("
            "id, interface_candidate_id, file_path, file_hash, status, payload"
            ") VALUES ('artifact-1', 'candidate-1', 'legacy.json', 'hash', 'confirmed', ?)",
            (artifact_payload,),
        )

    with pytest.raises(ValueError, match="legacy_interface_contract_payload_invalid"):
        ProjectPlanStore.open_existing(test_workspace)

    with closing(sqlite3.connect(database_path)) as connection:
        schema_version = connection.execute(
            "SELECT value FROM metadata WHERE key = 'schema_version'"
        ).fetchone()[0]
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        published_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(module_interfaces)")
        }
        candidate_columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(module_interface_candidates)")
        }
        preserved_published = connection.execute(
            "SELECT mock FROM module_interfaces WHERE id = 'iface-1'"
        ).fetchone()[0]
        preserved_artifact = connection.execute(
            "SELECT payload FROM interface_mock_artifacts WHERE id = 'artifact-1'"
        ).fetchone()[0]
        migration_marker = connection.execute(
            "SELECT value FROM metadata WHERE key = 'interface_contract_migration'"
        ).fetchone()

    assert schema_version == "10"
    assert "interface_mock_artifacts" in tables
    assert "interface_contract_artifacts" not in tables
    assert "module_interface_candidates_v10" not in tables
    assert "module_interfaces_v10" not in tables
    assert "mock" in published_columns
    assert "contract" not in published_columns
    assert {"mock_file_path", "mock_hash"} <= candidate_columns
    assert {"contract_file_path", "contract_hash"}.isdisjoint(candidate_columns)
    assert preserved_published == published_payload
    assert preserved_artifact == artifact_payload
    assert migration_marker is None


def test_missing_legacy_contract_file_stays_retryable(
    test_workspace: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    database_path = test_workspace / ".bridle" / "plan.db"
    database_path.parent.mkdir(parents=True)
    legacy_path = ".bridle/semantic-map/mocks/core__to__svc.json"
    migrated_path = ".bridle/semantic-map/contracts/core__to__svc.json"
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.executescript(
            """
            CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO metadata(key, value) VALUES
              ('schema_version', '10'), ('store_kind', 'plan'), ('project_id', 'legacy-project');
            CREATE TABLE module_interface_candidates (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL, from_module TEXT NOT NULL,
                to_module TEXT NOT NULL, from_candidate_id TEXT NOT NULL,
                to_candidate_id TEXT NOT NULL, symbol TEXT NOT NULL,
                signature TEXT NOT NULL DEFAULT '{}', evidence TEXT NOT NULL DEFAULT '{}',
                mock_file_path TEXT NOT NULL DEFAULT '', mock_hash TEXT NOT NULL DEFAULT '',
                confidence REAL NOT NULL, status TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, confirmed_at TEXT
            );
            CREATE TABLE interface_mock_artifacts (
                id TEXT PRIMARY KEY, interface_candidate_id TEXT NOT NULL,
                file_path TEXT NOT NULL, file_hash TEXT NOT NULL, status TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE module_interfaces (
                id TEXT PRIMARY KEY, from_module TEXT NOT NULL, to_module TEXT NOT NULL,
                symbol TEXT NOT NULL, signature TEXT, mock TEXT, confidence REAL,
                status TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        connection.execute(
            "INSERT INTO module_interface_candidates("
            "id, run_id, from_module, to_module, from_candidate_id, to_candidate_id, symbol, "
            "mock_file_path, mock_hash, confidence, status"
            ") VALUES ('candidate-1', 'run-1', 'core', 'svc', 'core-candidate', "
            "'svc-candidate', 'boundary', ?, '', 0.8, 'confirmed')",
            (legacy_path,),
        )

    with caplog.at_level(logging.INFO, logger="bridle"):
        store = ProjectPlanStore.open_existing(test_workspace)
    candidate = store.list_module_interface_candidates()["items"][0]
    assert candidate["contract_file_path"] == legacy_path
    migration_record = next(
        record
        for record in reversed(caplog.records)
        if record.getMessage() == "interface_contract_file_migration"
    )
    assert migration_record.status == "degraded"
    assert migration_record.detail["conflicts"] == 1
    assert store._migrate_interface_contract_files() == {
        "detected": 1,
        "migrated": 0,
        "conflicts": 1,
    }

    legacy_file = test_workspace / Path(*legacy_path.split("/"))
    legacy_file.parent.mkdir(parents=True, exist_ok=True)
    legacy_file.write_text("restored contract\n", encoding="utf-8")

    reopened = ProjectPlanStore.open_existing(test_workspace)
    candidate = reopened.list_module_interface_candidates()["items"][0]
    assert candidate["contract_file_path"] == migrated_path
    assert not legacy_file.exists()
    assert (test_workspace / Path(*migrated_path.split("/"))).read_text(encoding="utf-8") == (
        "restored contract\n"
    )


@pytest.mark.asyncio
async def test_interface_contract_api_replaces_legacy_route(client, test_workspace: Path) -> None:
    root = test_workspace / "interface-contract-api"
    root.mkdir()
    project = (await client.post("/api/v1/projects/open", json={"path": str(root)})).json()

    current = await client.get(f"/api/v1/projects/{project['id']}/map/interface-contracts")
    legacy = await client.get(f"/api/v1/projects/{project['id']}/map/interface-mocks")

    assert current.status_code == 200
    assert current.json() == {"items": []}
    assert legacy.status_code == 404


def test_legacy_interface_vocabulary_is_confined_to_the_migration_block() -> None:
    repository_root = Path(__file__).resolve().parents[4]
    store_path = repository_root / "backend" / "src" / "bridle" / "features" / "project_map" / "store.py"
    store_source = store_path.read_text(encoding="utf-8")
    migration_start = store_source.index("    def _migrate_interface_contract_schema(")
    migration_end = store_source.index("    def _set_metadata(", migration_start)
    production_sources = []
    for source_root in (repository_root / "backend" / "src", repository_root / "frontend" / "src"):
        production_sources.extend(source_root.rglob("*.py"))
        production_sources.extend(source_root.rglob("*.ts"))
        production_sources.extend(source_root.rglob("*.tsx"))

    forbidden = (
        "interface_mock",
        "InterfaceMock",
        "interface-mock",
        "interface mock",
        "mock_file_path",
        "mock_hash",
        "interface_mocks",
        "MapInterfaceMock",
        "mock_readonly_paths",
    )
    findings: list[str] = []
    for path in production_sources:
        source = path.read_text(encoding="utf-8")
        if path == store_path:
            source = source[:migration_start] + source[migration_end:]
        for token in forbidden:
            if token in source:
                findings.append(f"{path.relative_to(repository_root)}:{token}")

    assert findings == []
