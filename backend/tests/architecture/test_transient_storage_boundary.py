from __future__ import annotations

import json
from pathlib import Path

import pytest

import tests._workspace_lifecycle as workspace_lifecycle

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_default_test_workspaces_live_under_ai_dev_runtime() -> None:
    expected = (REPO_ROOT / ".ai-dev-runtime" / "pytest" / "workspaces").resolve()
    configured = getattr(workspace_lifecycle, "DEFAULT_TEST_WORKSPACES_ROOT", None)

    assert configured == expected
    assert configured.drive.casefold() == REPO_ROOT.drive.casefold()


def test_test_workspace_override_cannot_escape_ai_dev_runtime() -> None:
    allowed = REPO_ROOT / ".ai-dev-runtime" / "pytest" / "worker" / "workspaces"

    assert workspace_lifecycle.resolve_test_workspaces_root(str(allowed)) == allowed.resolve()
    with pytest.raises(ValueError, match="test_workspaces_root_outside_ai_dev_runtime"):
        workspace_lifecycle.resolve_test_workspaces_root(str(REPO_ROOT.parent / "escape"))


def test_current_producers_do_not_reference_retired_transient_roots() -> None:
    checked = (
        REPO_ROOT / "backend" / "tests" / "conftest.py",
        REPO_ROOT / "backend" / "tests" / "agent" / "container" / "conftest.py",
        REPO_ROOT / "backend" / "tests" / "_workspace_lifecycle.py",
        REPO_ROOT / "scripts" / "ci" / "candidate_worker.py",
        REPO_ROOT / "scripts" / "verify_module_ci_gates.py",
        REPO_ROOT / ".ai-dev" / "ci" / "tests" / "test_verify_module_ci_gates.py",
        REPO_ROOT / ".github" / "workflows" / "container-contract.yml",
        REPO_ROOT / ".github" / "workflows" / "project-map.yml",
        REPO_ROOT / ".github" / "workflows" / "agent-runtime-authorization.yml",
    )
    combined = "\n".join(path.read_text(encoding="utf-8") for path in checked)

    assert "backend/.test-workspaces" not in combined
    assert ".ai-dev/ci/runs" not in combined
    assert ' / ".ai-dev" / "ci" / ".test-workspaces"' not in combined
    assert ' / ".test-workspaces"' not in combined
    assert "pytest-cache-files" not in combined
    assert ".ai-dev/runtime" not in combined


def test_gitignore_has_only_current_transient_boundary_rules() -> None:
    lines = {
        line.strip()
        for line in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    }

    assert "!/.ai-dev/**" in lines
    assert "/.ai-dev-runtime/" in lines
    assert "!/plan.md" not in lines
    assert ".test-workspaces/" not in lines
    assert "/pytest-cache-files-*/" not in lines
    assert ".test-tmp/" not in lines
    assert ".pytest-tmp/" not in lines
    assert ".pytest-tmp-manual/" not in lines
    assert "/tmp????????/" not in lines
    assert "scripts/.app-logs/" not in lines
    assert ".tmp/" not in lines


def test_retired_transient_directories_are_physically_absent() -> None:
    fixed_paths = (
        REPO_ROOT / ".ai-dev" / "runtime",
        REPO_ROOT / "backend" / ".test-workspaces",
        REPO_ROOT / "backend" / ".ai-dev-runtime",
        REPO_ROOT / ".test-tmp",
        REPO_ROOT / ".pytest-tmp",
        REPO_ROOT / ".pytest-tmp-manual",
        REPO_ROOT / ".tmp",
        REPO_ROOT / "scripts" / ".app-logs",
    )
    present = [path for path in fixed_paths if path.exists()]
    present.extend(REPO_ROOT.glob("tmp????????"))
    present.extend(REPO_ROOT.glob("pytest-cache-files-*"))
    present.extend((REPO_ROOT / "backend").glob("pytest-cache-files-*"))
    relative = sorted(path.relative_to(REPO_ROOT).as_posix() for path in present)

    assert relative == [], (
        f"retired_transient_directories_present count={len(relative)} "
        f"sample={relative[:10]}"
    )


def test_audit_evidence_remains_in_versioned_storage() -> None:
    name = "real-api-readiness-audit-2026-07-20.md"

    assert (REPO_ROOT / ".ai-dev" / "evidence" / name).is_file()
    assert not (REPO_ROOT / ".ai-dev-runtime" / "evidence" / name).exists()


def test_registered_pytest_commands_pin_basetemp_to_ai_dev_runtime() -> None:
    payload = json.loads(
        (REPO_ROOT / "pipeline-commands.json").read_text(encoding="utf-8")
    )
    commands = payload["commands"]
    missing: list[str] = []
    for name, command in commands.items():
        argv = [str(item) for item in command["argv"]]
        if "pytest" not in argv:
            continue
        if not any(
            item.startswith("--basetemp=.ai-dev-runtime/pytest/") for item in argv
        ):
            missing.append(name)

    assert missing == []
