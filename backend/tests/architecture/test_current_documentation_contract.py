from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CURRENT_DOCS = (
    REPO_ROOT / "README.md",
    *sorted((REPO_ROOT / "docs" / "project").glob("*.md")),
    REPO_ROOT / "docs" / "architecture" / "patterns_catalog.md",
    *sorted((REPO_ROOT / "docs" / "reference" / "adrs").glob("*.md")),
    *sorted((REPO_ROOT / "docs" / "reference" / "guides").glob("*.md")),
)


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_current_docs_remove_retired_runtime_and_interface_designs() -> None:
    combined = "\n".join(_text(path) for path in CURRENT_DOCS).casefold()

    forbidden = (
        "/converse",
        "/interface-mocks",
        "interface_mock",
        "interface mocks",
        "semantic-map/mocks",
        "bridle_container_dry_run",
        "cloud.langfuse.com",
    )
    assert [item for item in forbidden if item in combined] == []


def test_api_and_requirements_describe_durable_async_turns_and_contracts() -> None:
    api = _text(REPO_ROOT / "docs" / "project" / "api_spec.md")
    requirements = _text(REPO_ROOT / "docs" / "project" / "requirements.md")

    assert "/api/v1/sessions/{session_id}/turns" in api
    assert "`202`" in api
    assert "/api/v1/turns/{turn_id}" in api
    assert "/interface-contracts" in api
    assert "interface contract" in (api + requirements).casefold()


def test_current_docs_require_an_explicit_real_provider_and_fail_closed() -> None:
    requirements = _text(REPO_ROOT / "docs" / "project" / "requirements.md")
    runbook = _text(REPO_ROOT / "docs" / "project" / "runbook.md")
    tech_stack = _text(REPO_ROOT / "docs" / "project" / "tech_stack.md")
    combined = (requirements + runbook + tech_stack).casefold()

    assert "默认 `fake`" not in combined
    assert "本地默认路径可使用 fake" not in combined
    assert "agent provider 是 `fake`" not in combined
    assert "只接受显式 `deepseek` 或 `openai_compatible`" in requirements
    assert "启动失败关闭" in runbook
    assert "启动失败关闭" in tech_stack


def test_implementation_status_uses_only_three_evidence_levels() -> None:
    status = _text(REPO_ROOT / "docs" / "project" / "implementation_status.md")

    assert "Contract Verified" in status
    assert "Live Verified" in status
    assert "Unverified" in status
    assert "| Implemented |" not in status
    assert "| Verified |" not in status
    assert "| Planned |" not in status
    for line in status.splitlines():
        if "DeepSeek" in line or "Linux/Docker" in line or "GitHub" in line:
            assert "Live Verified" not in line
