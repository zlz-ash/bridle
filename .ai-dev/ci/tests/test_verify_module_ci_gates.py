from __future__ import annotations

import json
import os
import hashlib
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from scripts import verify_module_ci_gates as verifier


def _resolve_source_evidence(project_root: Path, source_reference: str) -> dict[str, object]:
    source_path, separator, fragment = source_reference.partition("#")
    assert separator and fragment
    source_payload = json.loads((project_root / source_path).read_text(encoding="utf-8"))
    if fragment.startswith("cases["):
        source_record = source_payload["cases"][int(fragment.removeprefix("cases[").removesuffix("]"))]
    else:
        source_record = next(
            finding for finding in source_payload["findings"] if finding["id"] == fragment
        )
    assert isinstance(source_record, dict) and source_record
    return source_record


def _assert_source_evidence_matches(
    project_root: Path,
    artifact: dict[str, object],
    contract_case: dict[str, object],
) -> None:
    resolved = [
        _resolve_source_evidence(project_root, source_reference)
        for source_reference in artifact["source_evidence"]
    ]
    result_records = [record for record in resolved if "exit_code" in record]
    red_records = [record for record in result_records if record["exit_code"] != 0]
    green_records = [record for record in result_records if record["exit_code"] == 0]

    assert len(red_records) == 1
    assert len(green_records) == 1
    red_record = red_records[0]
    green_record = green_records[0]
    assert red_record["case_id"] == artifact["case_id"] == contract_case["case_id"]
    assert green_record["case_id"] == artifact["case_id"] == contract_case["case_id"]
    assert red_record["command"] == artifact["red"]["command"] == contract_case["command"]
    assert green_record["command"] == artifact["green"]["command"] == contract_case["command"]
    assert red_record["exit_code"] == artifact["red"]["exit_code"] != 0
    assert red_record["environment_error"] is artifact["red"]["environment_error"] is False
    assert red_record["reason"] == artifact["red"]["reason"]
    assert red_record["reason"].startswith(contract_case["red_reason"])
    assert red_record["failure_assertions"]
    assert green_record["exit_code"] == artifact["green"]["exit_code"] == 0
    assert green_record["assertions"]


@pytest.fixture
def tmp_path(request: pytest.FixtureRequest) -> Path:
    root = (Path.cwd() / ".ai-dev-runtime" / "pytest" / "module-ci-gates").resolve()
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{request.node.name[:48]}-{uuid.uuid4().hex[:8]}"
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project-root"
    (root / "backend").mkdir(parents=True, exist_ok=True)
    (root / "frontend").mkdir(parents=True, exist_ok=True)
    return root


def _case(case_id: str, command: str = "python -m pytest tests/example.py -q") -> dict[str, object]:
    return {
        "case_id": case_id,
        "covers": ["REQ-CI-TEST-001"],
        "level": "contract",
        "real_components": ["contract parser"],
        "mocked_components": ["child process"],
        "command": command,
        "expected": "exit 0",
        "timeout_seconds": 10,
    }


def _contract(*cases: dict[str, object]) -> dict[str, object]:
    return {
        "schema_version": 1,
        "batch_id": "BATCH-MAP-CONTAINER-CI-001",
        "cases": list(cases),
    }


def test_contract_rejects_duplicate_unknown_and_missing_command() -> None:
    contract = _contract(
        _case("CASE-MAP-BACKEND-SUITE"),
        _case("CASE-MAP-BACKEND-SUITE"),
        _case("CASE-UNKNOWN-MODULE"),
        {**_case("CASE-CONT-CONTRACT-SUITE"), "command": ""},
    )

    errors = verifier.validate_contract(contract)

    assert "duplicate_case_id:CASE-MAP-BACKEND-SUITE" in errors
    assert "unknown_case_id:CASE-UNKNOWN-MODULE" in errors
    assert "missing_command:CASE-CONT-CONTRACT-SUITE" in errors


@pytest.mark.parametrize(
    ("gate", "expected_ids"),
    [
        ("map", ["CASE-MAP-BACKEND-SUITE", "CASE-MAP-FRONTEND-SYNC"]),
        ("container-contract", ["CASE-CONT-CONTRACT-SUITE"]),
        ("container-docker-linux", ["CASE-CONT-DOCKER-LINUX"]),
        (
            "all-local",
            ["CASE-MAP-BACKEND-SUITE", "CASE-MAP-FRONTEND-SYNC", "CASE-CONT-CONTRACT-SUITE"],
        ),
    ],
)
def test_select_cases_is_stable(gate: str, expected_ids: list[str]) -> None:
    contract = _contract(
        _case("CASE-CONT-DOCKER-LINUX"),
        _case("CASE-CONT-CONTRACT-SUITE"),
        _case("CASE-MAP-FRONTEND-SYNC"),
        _case("CASE-MAP-BACKEND-SUITE"),
    )

    selected = verifier.select_cases(contract, gate)

    assert [case["case_id"] for case in selected] == expected_ids


def test_success_writes_ordered_jsonl_and_summary(tmp_path: Path) -> None:
    project_root = _project_root(tmp_path)
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(
        json.dumps(
            _contract(
                _case("CASE-MAP-FRONTEND-SYNC", "cd frontend; npm test -- --run map.test.ts"),
                _case("CASE-MAP-BACKEND-SUITE", "cd backend; python -m pytest tests/map -q"),
            )
        ),
        encoding="utf-8",
    )
    calls: list[tuple[list[str], Path]] = []

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        calls.append((argv, cwd))
        return subprocess.CompletedProcess(argv, 0, stdout="2 passed", stderr="")

    summary = verifier.run_gate(
        contract_path,
        gate="map",
        project_root=project_root,
        output_dir=tmp_path / "run",
        runner=runner,
    )

    assert summary["status"] == "passed"
    assert summary["exit_code"] == 0
    assert [row[0] for row in calls] == [
        ["python", "-m", "pytest", "tests/map", "-q"],
        ["npm", "test", "--", "--run", "map.test.ts"],
    ]
    assert [row[1] for row in calls] == [project_root / "backend", project_root / "frontend"]
    records = [json.loads(line) for line in (tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [record["case_id"] for record in records] == [
        "CASE-MAP-BACKEND-SUITE",
        "CASE-MAP-FRONTEND-SYNC",
    ]
    assert all(record["stage"] == "test" for record in records)
    assert all(isinstance(record["duration_ms"], int) and record["duration_ms"] >= 0 for record in records)
    assert all(record["exit_code"] == 0 for record in records)
    assert (tmp_path / "run" / "summary.json").is_file()


def test_failure_is_nonzero_and_redacts_bounded_diagnostics(tmp_path: Path) -> None:
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(
        json.dumps(_contract(_case("CASE-CONT-CONTRACT-SUITE", "cd backend; python -m pytest tests/container -q"))),
        encoding="utf-8",
    )

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv,
            7,
            stdout="x" * 20_000,
            stderr="token=super-secret password=hunter2",
        )

    summary = verifier.run_gate(
        contract_path,
        gate="container-contract",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    assert summary["status"] == "failed"
    assert summary["exit_code"] == 7
    event_text = (tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8")
    assert "super-secret" not in event_text
    assert "hunter2" not in event_text
    assert "[REDACTED]" in event_text
    assert len(event_text) < 12_000


@pytest.mark.parametrize(
    ("raised", "expected_exit", "expected_code"),
    [
        (subprocess.TimeoutExpired(cmd=["python"], timeout=10), 124, "command_timeout"),
        (FileNotFoundError("missing executable"), 127, "executable_missing"),
    ],
)
def test_process_boundary_failures_are_structured(
    tmp_path: Path,
    raised: BaseException,
    expected_exit: int,
    expected_code: str,
) -> None:
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(
        json.dumps(_contract(_case("CASE-CONT-CONTRACT-SUITE", "cd backend; python -m pytest tests/container -q"))),
        encoding="utf-8",
    )

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        raise raised

    summary = verifier.run_gate(
        contract_path,
        gate="container-contract",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    assert summary["exit_code"] == expected_exit
    event = json.loads((tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8"))
    assert event["error_code"] == expected_code


def test_contract_fingerprint_is_stable_for_key_order() -> None:
    first = _contract(_case("CASE-MAP-BACKEND-SUITE"))
    second = json.loads(json.dumps(first, sort_keys=True))

    assert verifier.contract_fingerprint(first) == verifier.contract_fingerprint(second)


def test_successful_command_fails_when_required_test_symbol_is_not_observed(tmp_path: Path) -> None:
    case = _case("CASE-MAP-BACKEND-SUITE", "cd backend; python -m pytest tests/map -vv")
    case["required_test_symbols"] = ["test_required_map_contract"]
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(
        json.dumps(_contract(case, _case("CASE-MAP-FRONTEND-SYNC", "cd frontend; npm test -- --run map.test.ts"))),
        encoding="utf-8",
    )

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout="test_unrelated PASSED", stderr="")

    summary = verifier.run_gate(
        contract_path,
        gate="map",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    assert summary["status"] == "failed"
    assert summary["exit_code"] == 3
    first_line = (tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8").splitlines()[0]
    event = json.loads(first_line)
    assert event["error_code"] == "required_tests_not_observed"
    assert event["missing_test_symbols"] == ["test_required_map_contract"]


def test_diagnostics_redact_before_final_bound(tmp_path: Path) -> None:
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(
        json.dumps(_contract(_case("CASE-CONT-CONTRACT-SUITE", "cd backend; python -m pytest tests/container -q"))),
        encoding="utf-8",
    )
    secret = "s" * (verifier.DIAGNOSTIC_LIMIT + 512)

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 9, stdout="", stderr=f"token={secret}")

    verifier.run_gate(
        contract_path,
        gate="container-contract",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    event = json.loads((tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8"))
    diagnostics = event["diagnostics"]
    assert secret[-128:] not in diagnostics
    assert "[REDACTED]" in diagnostics
    assert len(diagnostics) <= verifier.DIAGNOSTIC_LIMIT


def test_resolve_executable_prefers_workspace_venv_python(tmp_path: Path) -> None:
    scripts_dir = tmp_path / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    scripts_dir.mkdir(parents=True)
    executable = scripts_dir / ("python.exe" if os.name == "nt" else "python")
    executable.write_text("", encoding="utf-8")

    resolved = verifier.resolve_executable(["python", "-m", "pytest"], tmp_path)

    assert Path(resolved[0]) == executable.resolve()
    assert resolved[1:] == ["-m", "pytest"]


@pytest.mark.skipif(os.name != "nt", reason="Windows command shims are Windows-specific")
def test_resolve_executable_uses_cmd_shim_on_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(verifier.shutil, "which", lambda name: "D:/nodejs/npm.cmd" if name == "npm.cmd" else None)

    assert verifier.resolve_executable(["npm", "test"], _project_root(tmp_path)) == [
        "D:/nodejs/npm.cmd",
        "test",
    ]


def test_resolve_executable_prefers_case_working_directory_venv(tmp_path: Path) -> None:
    backend = tmp_path / "backend"
    scripts_dir = backend / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    scripts_dir.mkdir(parents=True)
    executable = scripts_dir / ("python.exe" if os.name == "nt" else "python")
    executable.write_text("", encoding="utf-8")

    resolved = verifier.resolve_executable(["python", "-m", "pytest"], tmp_path, cwd=backend)

    assert Path(resolved[0]) == executable.resolve()


def test_gate_rejects_working_directory_symlink_escape_before_runner(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    external = tmp_path / "external"
    project_root.mkdir()
    external.mkdir()
    try:
        (project_root / "backend").symlink_to(external, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlink unsupported: {exc}")
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(
        json.dumps(_contract(_case("CASE-CONT-CONTRACT-SUITE", "cd backend; python -m pytest -q"))),
        encoding="utf-8",
    )
    runner_called = False

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        nonlocal runner_called
        runner_called = True
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")

    with pytest.raises(verifier.ContractError, match="unsafe_working_directory"):
        verifier.run_gate(
            contract_path,
            gate="container-contract",
            project_root=project_root,
            output_dir=tmp_path / "run",
            runner=runner,
        )

    assert runner_called is False


def test_default_runner_decodes_utf8_with_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        observed.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(verifier.subprocess, "run", fake_run)

    verifier._default_runner(["npm.cmd", "test"], cwd=_project_root(tmp_path), timeout=10)

    assert observed["encoding"] == "utf-8"
    assert observed["errors"] == "replace"


def test_required_symbol_in_skipped_or_stderr_does_not_pass(tmp_path: Path) -> None:
    backend = _case("CASE-MAP-BACKEND-SUITE", "cd backend; python -m pytest tests/map -vv")
    backend["required_test_symbols"] = ["test_required_map_contract"]
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(
        json.dumps(_contract(backend, _case("CASE-MAP-FRONTEND-SYNC", "cd frontend; npm test -- --run map.test.ts"))),
        encoding="utf-8",
    )

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        if cwd.name == "backend":
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="tests/map.py::test_required_map_contract SKIPPED [100%]",
                stderr="forged diagnostic: test_required_map_contract PASSED",
            )
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")

    summary = verifier.run_gate(
        contract_path,
        gate="map",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    first_event = json.loads((tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert summary["exit_code"] == 3
    assert first_event["error_code"] == "required_tests_not_observed"
    assert first_event["missing_test_symbols"] == ["test_required_map_contract"]


def test_duplicate_passed_required_symbol_fails_closed(tmp_path: Path) -> None:
    backend = _case("CASE-MAP-BACKEND-SUITE", "cd backend; python -m pytest tests/map -vv")
    backend["required_test_symbols"] = ["test_required_map_contract"]
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(
        json.dumps(_contract(backend, _case("CASE-MAP-FRONTEND-SYNC", "cd frontend; npm test -- --run map.test.ts"))),
        encoding="utf-8",
    )

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        if cwd.name == "backend":
            line = "tests/map.py::test_required_map_contract PASSED [100%]"
            return subprocess.CompletedProcess(argv, 0, stdout=f"{line}\n{line}", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")

    summary = verifier.run_gate(
        contract_path,
        gate="map",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    first_event = json.loads((tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert summary["exit_code"] == 4
    assert first_event["error_code"] == "required_test_identity_duplicate"
    assert first_event["duplicate_test_symbols"] == ["test_required_map_contract"]


def test_required_symbol_suffix_impostor_fails_closed(tmp_path: Path) -> None:
    backend = _case("CASE-MAP-BACKEND-SUITE", "cd backend; python -m pytest tests/map -vv")
    backend["required_test_symbols"] = ["test_required_map_contract"]
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(
        json.dumps(_contract(backend, _case("CASE-MAP-FRONTEND-SYNC", "cd frontend; npm test -- --run map.test.ts"))),
        encoding="utf-8",
    )

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        if cwd.name == "backend":
            stdout = "tests/map.py::test_required_map_contract_extra PASSED [100%]"
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")

    summary = verifier.run_gate(
        contract_path,
        gate="map",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    first_event = json.loads((tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert summary["exit_code"] == 3
    assert first_event["missing_test_symbols"] == ["test_required_map_contract"]


def test_distinct_passed_nodes_with_same_required_terminal_identity_fail_closed(tmp_path: Path) -> None:
    backend = _case("CASE-MAP-BACKEND-SUITE", "cd backend; python -m pytest tests/map -vv")
    backend["required_test_symbols"] = ["test_required_map_contract"]
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(
        json.dumps(_contract(backend, _case("CASE-MAP-FRONTEND-SYNC", "cd frontend; npm test -- --run map.test.ts"))),
        encoding="utf-8",
    )

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        if cwd.name == "backend":
            stdout = "\n".join(
                [
                    "tests/a.py::test_required_map_contract PASSED [ 50%]",
                    "tests/b.py::test_required_map_contract PASSED [100%]",
                ]
            )
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")

    summary = verifier.run_gate(
        contract_path,
        gate="map",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    first_event = json.loads((tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert summary["exit_code"] == 4
    assert first_event["duplicate_test_symbols"] == ["test_required_map_contract"]


def test_exact_parameterized_required_identity_passes_once(tmp_path: Path) -> None:
    backend = _case("CASE-CONT-CONTRACT-SUITE", "cd backend; python -m pytest tests/container -vv")
    required = "test_rejects_absolute_and_malformed_candidate_rel[candidates/../foo]"
    backend["required_test_symbols"] = [required]
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(json.dumps(_contract(backend)), encoding="utf-8")

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        stdout = "\n".join(
            [
                "tests/guard.py::test_rejects_absolute_and_malformed_candidate_rel[/absolute] PASSED [ 50%]",
                f"tests/guard.py::{required} PASSED [100%]",
            ]
        )
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    summary = verifier.run_gate(
        contract_path,
        gate="container-contract",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    assert summary["exit_code"] == 0


@pytest.mark.parametrize(
    ("required", "stdout"),
    [
        (
            "test_required_map_contract",
            "tests/map.py::test_required_map_contract PASSED_FAKE [100%]",
        ),
        (
            "required title",
            "✓ fake > required title",
        ),
    ],
)
def test_non_reporter_success_like_stdout_fails_closed(
    tmp_path: Path,
    required: str,
    stdout: str,
) -> None:
    case = _case("CASE-CONT-CONTRACT-SUITE")
    case["required_test_symbols"] = [required]
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(json.dumps(_contract(case)), encoding="utf-8")

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    summary = verifier.run_gate(
        contract_path,
        gate="container-contract",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    event = json.loads((tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8"))
    assert summary["exit_code"] == 3
    assert event["error_code"] == "required_tests_not_observed"
    assert event["missing_test_symbols"] == [required]


def test_anchored_vitest_reporter_line_passes_once(tmp_path: Path) -> None:
    case = _case("CASE-CONT-CONTRACT-SUITE")
    case["required_test_symbols"] = ["required title"]
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(json.dumps(_contract(case)), encoding="utf-8")

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        stdout = "✓ src/example.test.ts > suite > required title 12ms"
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    summary = verifier.run_gate(
        contract_path,
        gate="container-contract",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    assert summary["exit_code"] == 0


def test_ansi_colored_vitest_reporter_line_passes_once(tmp_path: Path) -> None:
    case = _case("CASE-CONT-CONTRACT-SUITE")
    case["required_test_symbols"] = ["required title"]
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(json.dumps(_contract(case)), encoding="utf-8")

    def runner(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        stdout = (
            "\x1b[32m✓\x1b[39m src/example.test.ts"
            "\x1b[2m > \x1b[22msuite"
            "\x1b[2m > \x1b[22mrequired title"
        )
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    summary = verifier.run_gate(
        contract_path,
        gate="container-contract",
        project_root=_project_root(tmp_path),
        output_dir=tmp_path / "run",
        runner=runner,
    )

    assert summary["exit_code"] == 0


@pytest.mark.parametrize(
    ("artifact_name", "case_id", "test_path"),
    [
        (
            "map-observability-red-green.json",
            "CASE-MAP-OBSERVABILITY-RED",
            "frontend/src/hooks/__tests__/mapSyncLogger.test.ts",
        ),
        (
            "container-observability-red-green.json",
            "CASE-CONT-OBSERVABILITY-RED",
            "backend/tests/agent/container/test_docker_gate.py",
        ),
    ],
)
def test_case_specific_red_green_evidence_contract(
    artifact_name: str,
    case_id: str,
    test_path: str,
) -> None:
    project_root = Path.cwd()
    contract = json.loads(
        (project_root / ".ai-dev" / "ci" / "contracts" / "map-container-test-contract.json").read_text(
            encoding="utf-8"
        )
    )
    contract_case = next(case for case in contract["cases"] if case["case_id"] == case_id)
    artifact = json.loads(
        (project_root / ".ai-dev" / "evidence" / "tdd" / artifact_name).read_text(encoding="utf-8")
    )
    test_file_hash = hashlib.sha256((project_root / test_path).read_bytes()).hexdigest()
    identity_hash = hashlib.sha256(artifact["test_identity"].encode("utf-8")).hexdigest()

    assert artifact["case_id"] == case_id
    assert artifact["red"]["command"] == contract_case["command"]
    assert artifact["test_identity"] == f"{contract_case['source_path']}::{contract_case['test_symbol']}"
    assert artifact["red"]["reason"].startswith(contract_case["red_reason"])
    assert artifact["red"]["exit_code"] != 0
    assert artifact["red"]["environment_error"] is False
    assert "missing" in artifact["red"]["reason"].lower()
    assert artifact["green"]["exit_code"] == 0
    assert artifact["red"]["command"] == artifact["green"]["command"]
    assert artifact["red"]["test_identity_sha256"] == identity_hash
    assert artifact["green"]["test_identity_sha256"] == identity_hash
    assert artifact["current_test_file_sha256"] == test_file_hash
    assert artifact["historical_red_file_sha256"] is None
    assert artifact["evidence_limitations"]
    assert artifact["source_evidence"]
    _assert_source_evidence_matches(project_root, artifact, contract_case)


@pytest.mark.parametrize(
    ("source_index", "swapped_reference"),
    [
        (0, ".ai-dev/evidence/tdd/map-container-business-red.json#cases[1]"),
        (1, ".ai-dev/evidence/tdd/map-container-business-green.json#cases[1]"),
    ],
)
def test_map_observability_evidence_rejects_swapped_container_source_record(
    source_index: int,
    swapped_reference: str,
) -> None:
    project_root = Path.cwd()
    contract = json.loads(
        (project_root / ".ai-dev" / "ci" / "contracts" / "map-container-test-contract.json").read_text(
            encoding="utf-8"
        )
    )
    contract_case = next(
        case for case in contract["cases"] if case["case_id"] == "CASE-MAP-OBSERVABILITY-RED"
    )
    artifact = json.loads(
        (project_root / ".ai-dev" / "evidence" / "tdd" / "map-observability-red-green.json").read_text(
            encoding="utf-8"
        )
    )
    artifact["source_evidence"][source_index] = swapped_reference

    with pytest.raises(AssertionError):
        _assert_source_evidence_matches(project_root, artifact, contract_case)


def test_windows_linux_container_contract_requires_cross_platform_evidence_isolation() -> None:
    project_root = Path.cwd()
    contract = json.loads(
        (project_root / ".ai-dev" / "ci" / "contracts" / "map-container-test-contract.json").read_text(
            encoding="utf-8"
        )
    )
    container_case = next(
        case for case in contract["cases"] if case["case_id"] == "CASE-CONT-CONTRACT-SUITE"
    )

    assert container_case["platform"] == "windows-linux"
    assert "test_build_public_env_excludes_evidence_dir" in container_case["required_test_symbols"]
    assert "test_worker_cannot_write_trusted_evidence_directory" not in container_case["required_test_symbols"]
    assert (
        "test_rejects_absolute_and_malformed_candidate_rel[candidates/../foo]"
        in container_case["required_test_symbols"]
    )
    assert "test_rejects_absolute_and_malformed_candidate_rel" not in container_case["required_test_symbols"]
