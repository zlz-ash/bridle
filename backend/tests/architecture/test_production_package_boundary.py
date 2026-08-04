from __future__ import annotations

import ast
import os
import shutil
import zipfile
from collections.abc import Iterable
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from setuptools import build_meta

PROJECT_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = PROJECT_ROOT / "backend"
SOURCE_ROOT = BACKEND_ROOT / "src"

FORBIDDEN_SOURCE_TOKENS = (
    "FakeAgentProvider",
    "ConfiguredStubProvider",
    "FakeContainerRunner",
    "BRIDLE_CONTAINER_DRY_RUN",
    "BRIDLE_FAKE_CONTAINER_RUNNER",
    "ModuleContainerTestBackend",
    "configured_stub",
    "use_docker",
    "set_test_db",
    "clear_test_db",
    "is_test_mode",
    "_test_db",
    "_global_config",
    "set_workspace",
    "get_project_runtime_registry",
    "configure_project_runtime_registry",
    "reset_project_runtime_registry_for_tests",
    "get_shared_container_backend",
)

FORBIDDEN_WHEEL_MEMBER_PARTS = (
    "/tests/",
    "/helpers/",
    "fake_agent_provider.py",
)

LEGACY_DEEPSEEK_MODELS = tuple(
    f"deepseek-{suffix}" for suffix in ("chat", "reasoner")
)

FORBIDDEN_WHEEL_SOURCE_TOKENS = (
    *FORBIDDEN_SOURCE_TOKENS,
    *LEGACY_DEEPSEEK_MODELS,
)


def _source_violations(
    source_root: Path,
    *,
    forbidden_tokens: Iterable[str] = FORBIDDEN_SOURCE_TOKENS,
) -> list[str]:
    violations: list[str] = []
    selected = tuple(forbidden_tokens)
    for path in sorted(source_root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(source_root).as_posix()
        for token in selected:
            if token in text:
                violations.append(f"{relative}: forbidden token {token!r}")
    return violations


def _legacy_model_occurrences(
    source_root: Path,
    *,
    legacy_models: set[str],
) -> list[tuple[str, str | None, str]]:
    occurrences: list[tuple[str, str | None, str]] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self, relative_path: str) -> None:
            self.relative_path = relative_path
            self.functions: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.functions.append(node.name)
            self.generic_visit(node)
            self.functions.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.functions.append(node.name)
            self.generic_visit(node)
            self.functions.pop()

        def visit_Constant(self, node: ast.Constant) -> None:
            if isinstance(node.value, str):
                for model in legacy_models:
                    if model in node.value:
                        function_name = self.functions[-1] if self.functions else None
                        occurrences.append(
                            (self.relative_path, function_name, model)
                        )

    for path in sorted(source_root.rglob("*.py")):
        relative = path.relative_to(source_root).as_posix()
        Visitor(relative).visit(ast.parse(path.read_text(encoding="utf-8")))
    return occurrences


def _wheel_violations(wheel_path: Path) -> list[str]:
    violations: list[str] = []
    with zipfile.ZipFile(wheel_path) as archive:
        for member in sorted(archive.namelist()):
            normalized = f"/{member.replace(chr(92), '/')}"
            for part in FORBIDDEN_WHEEL_MEMBER_PARTS:
                if part in normalized:
                    violations.append(f"{member}: forbidden wheel member {part!r}")
            if not member.endswith(".py"):
                continue
            text = archive.read(member).decode("utf-8")
            for token in FORBIDDEN_WHEEL_SOURCE_TOKENS:
                if token in text:
                    violations.append(f"{member}: forbidden token {token!r}")
    return violations


def test_production_source_excludes_b01_legacy_symbols_and_modules(
    tmp_path: Path,
) -> None:
    violations = _source_violations(SOURCE_ROOT)
    assert violations == []

    illegal_source = tmp_path / "bridle" / "bad.py"
    illegal_source.parent.mkdir(parents=True)
    illegal_source.write_text("class FakeContainerRunner: pass\n", encoding="utf-8")
    assert _source_violations(tmp_path) == [
        "bridle/bad.py: forbidden token 'FakeContainerRunner'"
    ]


def test_legacy_deepseek_models_exist_only_in_rejection_allowlist(
    tmp_path: Path,
) -> None:
    legacy_models = set(LEGACY_DEEPSEEK_MODELS)
    allowed_functions = {
        "test_gate_rejects_unsafe_or_unbounded_configuration",
        "test_legacy_deepseek_models_exist_only_in_rejection_allowlist",
        "test_provider_configuration_matrix_is_explicit_and_fail_closed",
    }
    occurrences = _legacy_model_occurrences(
        PROJECT_ROOT / "backend" / "src",
        legacy_models=legacy_models,
    )
    occurrences.extend(
        _legacy_model_occurrences(
            PROJECT_ROOT / "backend" / "tests",
            legacy_models=legacy_models,
        )
    )
    illegal = [
        f"{path}:{function_name or '<module>'}:{model}"
        for path, function_name, model in occurrences
        if function_name not in allowed_functions
    ]
    assert illegal == []

    illegal_fixture = tmp_path / "bad_model.py"
    illegal_fixture.write_text(
        f"def ordinary_fixture():\n    return {LEGACY_DEEPSEEK_MODELS[0]!r}\n",
        encoding="utf-8",
    )
    fixture_occurrences = _legacy_model_occurrences(
        tmp_path,
        legacy_models=legacy_models,
    )
    assert fixture_occurrences == [
        ("bad_model.py", "ordinary_fixture", LEGACY_DEEPSEEK_MODELS[0])
    ]


def test_built_wheel_excludes_test_fakes_and_legacy_modules() -> None:
    runtime_root = PROJECT_ROOT / ".ai-dev-runtime" / "wheel-tests"
    runtime_root.mkdir(parents=True, exist_ok=True)
    tmp_path = runtime_root / uuid4().hex
    tmp_path.mkdir()
    source_copy = tmp_path / "backend-source"
    wheel_dir = tmp_path / "wheel"
    shutil.copytree(
        BACKEND_ROOT,
        source_copy,
        ignore=shutil.ignore_patterns(
            ".git",
            ".mypy_cache",
            ".pytest_cache",
            ".ruff_cache",
            ".test-workspaces",
            ".venv",
            "__pycache__",
            "*.egg-info",
            "build",
            "dist",
            "pytest-cache-files-*",
        ),
    )
    wheel_dir.mkdir()
    native_mkdir = os.mkdir

    def build_mkdir(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> None:
        build_mode = 0o777 if os.name == "nt" and mode == 0o700 else mode
        if dir_fd is None:
            native_mkdir(path, build_mode)
        else:
            native_mkdir(path, build_mode, dir_fd=dir_fd)

    with patch.object(os, "mkdir", new=build_mkdir), chdir(source_copy):
        wheel_name = build_meta.build_wheel(str(wheel_dir))
    wheel_path = wheel_dir / wheel_name
    assert wheel_path.is_file()
    assert _wheel_violations(wheel_path) == []
    with zipfile.ZipFile(wheel_path) as archive:
        members = set(archive.namelist())
    assert "bridle/agent/providers/agent_provider.py" in members
    assert "bridle/agent/container/runner.py" in members

    illegal_wheel = tmp_path / "illegal.whl"
    with zipfile.ZipFile(illegal_wheel, "w") as archive:
        archive.writestr(
            "bridle/agent/providers/fake_agent_provider.py",
            "class FakeAgentProvider: pass\n",
        )
    illegal = _wheel_violations(illegal_wheel)
    assert (
        "bridle/agent/providers/fake_agent_provider.py: "
        "forbidden wheel member 'fake_agent_provider.py'"
    ) in illegal
    assert (
        "bridle/agent/providers/fake_agent_provider.py: "
        "forbidden token 'FakeAgentProvider'"
    ) in illegal
    shutil.rmtree(tmp_path)
