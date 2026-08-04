"""Contracts for explicit, local-only observability configuration."""
from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from bridle.observability.config import ObservabilityConfig

_OBS_ENV_KEYS = (
    "BRIDLE_OBSERVABILITY_MODE",
    "BRIDLE_OBSERVABILITY_ENABLED",
    "BRIDLE_OBSERVABILITY_OUTBOX_PATH",
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_HOST",
)


def _clear_observability_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _OBS_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _local_config(**overrides: object) -> ObservabilityConfig:
    values: dict[str, object] = {
        "mode": "local_langfuse",
        "langfuse_public_key": "pk-local",
        "langfuse_secret_key": "sk-local",
        "langfuse_host": "http://127.0.0.1:3000",
        "outbox_path": Path(".ai-dev-runtime/observability/trace-outbox.sqlite3"),
    }
    values.update(overrides)
    return ObservabilityConfig(**values)  # type: ignore[arg-type]


def test_default_mode_is_off_even_when_credentials_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_observability_env(monkeypatch)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-present")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-present")
    monkeypatch.setenv("LANGFUSE_HOST", "http://127.0.0.1:3000")

    config = ObservabilityConfig.from_env()

    assert config.mode == "off"
    assert config.enabled is False
    assert config.provider == "noop"
    assert config.outbox_path == Path(
        ".ai-dev-runtime/observability/trace-outbox.sqlite3"
    )


def test_legacy_enabled_environment_variable_no_longer_enables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_observability_env(monkeypatch)
    monkeypatch.setenv("BRIDLE_OBSERVABILITY_ENABLED", "1")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-present")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-present")
    monkeypatch.setenv("LANGFUSE_HOST", "http://127.0.0.1:3000")

    config = ObservabilityConfig.from_env()

    assert config.mode == "off"
    assert config.enabled is False


def test_explicit_local_mode_reads_local_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_observability_env(monkeypatch)
    monkeypatch.setenv("BRIDLE_OBSERVABILITY_MODE", "local_langfuse")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-local")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-local")
    monkeypatch.setenv("LANGFUSE_HOST", "http://localhost:3000/")
    monkeypatch.setenv(
        "BRIDLE_OBSERVABILITY_OUTBOX_PATH",
        ".ai-dev-runtime/observability/custom.sqlite3",
    )

    config = ObservabilityConfig.from_env()

    assert config.mode == "local_langfuse"
    assert config.enabled is True
    assert config.provider == "langfuse"
    assert config.langfuse_host == "http://localhost:3000"
    assert config.outbox_path == Path(
        ".ai-dev-runtime/observability/custom.sqlite3"
    )


@pytest.mark.parametrize("mode", ["enabled", "langfuse", "cloud", "true"])
def test_unknown_mode_is_rejected_with_stable_code(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    _clear_observability_env(monkeypatch)
    monkeypatch.setenv("BRIDLE_OBSERVABILITY_MODE", mode)

    with pytest.raises(ValueError) as caught:
        ObservabilityConfig.from_env()

    assert getattr(caught.value, "code", None) == "observability_invalid_mode"


@pytest.mark.parametrize(
    ("public_key", "secret_key", "host", "error_code"),
    [
        ("", "sk-local", "http://127.0.0.1:3000", "observability_credentials_missing"),
        ("pk-local", "", "http://127.0.0.1:3000", "observability_credentials_missing"),
        ("pk-local", "sk-local", "", "observability_host_missing"),
    ],
)
def test_local_mode_requires_complete_configuration(
    public_key: str,
    secret_key: str,
    host: str,
    error_code: str,
) -> None:
    with pytest.raises(ValueError) as caught:
        _local_config(
            langfuse_public_key=public_key,
            langfuse_secret_key=secret_key,
            langfuse_host=host,
        )

    assert getattr(caught.value, "code", None) == error_code


@pytest.mark.parametrize(
    "host",
    [
        "http://localhost:3000",
        "https://localhost:3443/",
        "http://127.0.0.1:3000",
        "http://[::1]:3000",
    ],
)
def test_local_mode_accepts_only_loopback_hosts(host: str) -> None:
    config = _local_config(langfuse_host=host)

    assert config.langfuse_host == host.rstrip("/")


@pytest.mark.parametrize(
    "host",
    [
        "https://cloud.langfuse.com",
        "https://managed.example.test",
        "http://192.168.1.10:3000",
        "http://10.0.0.7:3000",
        "http://8.8.8.8:3000",
        "ftp://127.0.0.1:3000",
        "http://user:password@127.0.0.1:3000",
    ],
)
def test_local_mode_rejects_non_loopback_or_unsafe_hosts(host: str) -> None:
    with pytest.raises(ValueError) as caught:
        _local_config(langfuse_host=host)

    assert getattr(caught.value, "code", None) == "observability_host_not_local"


def test_rejected_host_never_reaches_langfuse_client_construction() -> None:
    with patch("bridle.observability.langfuse_adapter.Langfuse") as client, pytest.raises(ValueError):
        _local_config(langfuse_host="https://cloud.langfuse.com")

    client.assert_not_called()


def test_absolute_outbox_in_another_same_drive_workspace_is_allowed(
    tmp_path: Path,
) -> None:
    outbox_path = (
        tmp_path
        / "separate-workspace"
        / ".ai-dev-runtime"
        / "observability"
        / "trace-outbox.sqlite3"
    ).resolve()

    config = _local_config(outbox_path=outbox_path)

    assert config.outbox_path == outbox_path


@pytest.mark.parametrize(
    "outbox_path",
    [
        Path("C:/Bridle/.ai-dev-runtime/observability/trace-outbox.sqlite3"),
        Path(".ai-dev/observability/trace-outbox.sqlite3"),
        Path("runtime/trace-outbox.sqlite3"),
        Path(".ai-dev-runtime/observability/../../trace-outbox.sqlite3"),
    ],
)
def test_local_mode_rejects_outbox_outside_runtime_root(
    outbox_path: Path,
) -> None:
    with pytest.raises(ValueError) as caught:
        _local_config(outbox_path=outbox_path)

    assert getattr(caught.value, "code", None) == "observability_outbox_path_invalid"


def test_config_rejection_uses_standard_logger_without_logging_facade(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(
        logging.WARNING,
        logger="bridle.observability",
    ), pytest.raises(ValueError):
        _local_config(langfuse_host="http://192.168.1.8:3000")

    record = next(
        item
        for item in caplog.records
        if item.message == "observability.config_rejected"
    )
    assert record.detail == {
        "mode": "local_langfuse",
        "error_code": "observability_host_not_local",
    }


def test_config_rejection_does_not_resolve_logging_facade() -> None:
    with patch(
        "bridle.logging.facade.get_logging_facade",
        side_effect=AssertionError("must not resolve LoggingFacade"),
    ), pytest.raises(ValueError):
        _local_config(langfuse_host="http://192.168.1.8:3000")


def test_disabled_factory_uses_explicit_off_mode() -> None:
    config = ObservabilityConfig.disabled()

    assert config.mode == "off"
    assert config.enabled is False
    assert config.provider == "noop"
