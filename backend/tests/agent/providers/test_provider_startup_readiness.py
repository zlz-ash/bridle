"""Application startup must reject unusable provider configuration offline."""

from __future__ import annotations

import json
import logging
from importlib import import_module
from pathlib import Path

import pytest
from typer.testing import CliRunner

_PROVIDER_ENVIRONMENT_VARIABLES = (
    "BRIDLE_AGENT_PROVIDER",
    "BRIDLE_AGENT_MODEL",
    "BRIDLE_AGENT_API_KEY",
    "BRIDLE_AGENT_BASE_URL",
    "BRIDLE_AGENT_PROXY",
    "BRIDLE_AGENT_TIMEOUT_SECONDS",
    "BRIDLE_DEEPSEEK_STRICT_TOOLS",
    "BRIDLE_DEEPSEEK_MAX_WALL_SECONDS",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
)


@pytest.mark.parametrize(
    ("provider_environment", "expected_invalid_fields"),
    [
        ({}, ("provider",)),
        (
            {
                "BRIDLE_AGENT_PROVIDER": "deepseek",
                "BRIDLE_AGENT_MODEL": "gpt-5-mini",
                "BRIDLE_AGENT_API_KEY": "startup-test-key",
                "BRIDLE_AGENT_BASE_URL": "https://models.example.test/v1",
            },
            ("model",),
        ),
    ],
    ids=("missing-provider", "unsupported-model"),
)
def test_create_app_fails_closed_before_provider_client_assembly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    provider_environment: dict[str, str],
    expected_invalid_fields: tuple[str, ...],
) -> None:
    from bridle.agent.providers import openai_client as client_module
    from bridle.agent.providers.agent_provider import ProviderConfigurationError
    from bridle.app import create_app

    for variable in _PROVIDER_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    workspace = tmp_path / "startup-workspace"
    workspace.mkdir()
    monkeypatch.setenv("BRIDLE_WORKSPACE", str(workspace))
    for variable, value in provider_environment.items():
        monkeypatch.setenv(variable, value)

    client_constructions: list[dict[str, object]] = []

    class ForbiddenProviderClient:
        def __init__(self, **kwargs: object) -> None:
            client_constructions.append(kwargs)
            raise AssertionError("provider client must not be assembled")

    monkeypatch.setattr(
        client_module,
        "HttpOpenAICompatibleClient",
        ForbiddenProviderClient,
    )

    with pytest.raises(ProviderConfigurationError) as error:
        create_app()

    assert error.value.code == "provider_configuration_invalid"
    assert error.value.invalid_fields == expected_invalid_fields
    assert client_constructions == []


def test_cli_serve_real_composition_fails_closed_without_secret_leakage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from bridle.agent.providers import openai_client as client_module
    from bridle.agent.providers.agent_provider import ProviderConfigurationError
    from bridle.cli import app as cli_app

    for variable in _PROVIDER_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    workspace = tmp_path / "cli-startup-workspace"
    workspace.mkdir()
    sentinels = (
        "cli-api-key-sentinel",
        "base-user-sentinel",
        "base-password-sentinel",
        "base-query-sentinel",
        "proxy-user-sentinel",
        "proxy-password-sentinel",
    )
    monkeypatch.setenv("BRIDLE_AGENT_PROVIDER", "deepseek")
    monkeypatch.setenv("BRIDLE_AGENT_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("BRIDLE_AGENT_API_KEY", sentinels[0])
    monkeypatch.setenv(
        "BRIDLE_AGENT_BASE_URL",
        (f"https://{sentinels[1]}:{sentinels[2]}@models.example.test/v1?token={sentinels[3]}"),
    )
    monkeypatch.setenv(
        "BRIDLE_AGENT_PROXY",
        f"http://{sentinels[4]}:{sentinels[5]}@proxy.example.test:7890",
    )
    monkeypatch.setenv("BRIDLE_DEEPSEEK_STRICT_TOOLS", "true")

    client_constructions: list[dict[str, object]] = []

    class ForbiddenProviderClient:
        def __init__(self, **kwargs: object) -> None:
            client_constructions.append(kwargs)
            raise AssertionError("provider client must not be assembled")

    monkeypatch.setattr(
        client_module,
        "HttpOpenAICompatibleClient",
        ForbiddenProviderClient,
    )
    monkeypatch.setattr("bridle.cli._load_env_files", lambda _workspace: [])

    async def ensure_database_tables(_workspace_config: object) -> None:
        return None

    monkeypatch.setattr(
        "bridle.cli._ensure_database_tables",
        ensure_database_tables,
    )
    composed_factories: list[str] = []

    def compose_without_serving(application: str, **_kwargs: object) -> None:
        composed_factories.append(application)
        module_name, factory_name = application.split(":", maxsplit=1)
        getattr(import_module(module_name), factory_name)()

    monkeypatch.setattr("uvicorn.run", compose_without_serving)
    caplog.set_level(logging.INFO, logger="bridle")

    result = CliRunner().invoke(
        cli_app,
        [
            "serve",
            "--workspace",
            str(workspace),
            "--no-auto-git-init",
        ],
    )

    records = [
        record
        for record in caplog.records
        if str(getattr(record, "action", "")).startswith("agent_provider_configuration_")
    ]
    serialized_logs = json.dumps(
        [
            {
                "action": record.action,
                "status": record.status,
                "message": record.getMessage(),
                "detail": record.detail,
            }
            for record in records
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    assert composed_factories == ["bridle.app:create_app"]
    assert client_constructions == []
    assert all(sentinel not in serialized_logs for sentinel in sentinels)
    assert isinstance(result.exception, ProviderConfigurationError)
    assert result.exception.code == "provider_configuration_invalid"
    assert result.exception.invalid_fields == ("deepseek_strict_tools",)
    assert [record.status for record in records] == ["started", "failed"]
