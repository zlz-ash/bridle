"""Explicit, local-only observability configuration."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

ObservabilityMode = Literal["off", "local_langfuse"]

_ALLOWED_MODES = frozenset({"off", "local_langfuse"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_DEFAULT_OUTBOX_PATH = Path(
    ".ai-dev-runtime/observability/trace-outbox.sqlite3"
)


class ObservabilityConfigError(ValueError):
    """Stable configuration failure raised before any client is constructed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _reject(code: str, message: str, *, mode: str) -> None:
    logging.getLogger("bridle.observability").warning(
        "observability.config_rejected",
        extra={"detail": {"mode": mode, "error_code": code}},
    )
    raise ObservabilityConfigError(code, message)


def _validate_local_host(host: str, *, mode: str) -> str:
    normalized = host.strip().rstrip("/")
    if not normalized:
        _reject(
            "observability_host_missing",
            "local_langfuse requires LANGFUSE_HOST",
            mode=mode,
        )

    try:
        parsed = urlsplit(normalized)
        hostname = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        _reject(
            "observability_host_not_local",
            "LANGFUSE_HOST must be a valid loopback HTTP(S) URL",
            mode=mode,
        )

    if (
        parsed.scheme not in {"http", "https"}
        or hostname not in _LOOPBACK_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or (port is not None and not 1 <= port <= 65535)
    ):
        _reject(
            "observability_host_not_local",
            "LANGFUSE_HOST must be a loopback HTTP(S) URL",
            mode=mode,
        )

    return normalized


def _validate_outbox_path(value: Path | str, *, mode: str) -> Path:
    path = Path(value)
    parts = tuple(part.casefold() for part in path.parts)
    runtime_pair = (".ai-dev-runtime", "observability")

    if path.suffix.casefold() != ".sqlite3":
        _reject(
            "observability_outbox_path_invalid",
            "observability outbox must be a SQLite file",
            mode=mode,
        )

    if not path.is_absolute() and parts[:2] != runtime_pair:
        _reject(
            "observability_outbox_path_invalid",
            "relative observability outbox must stay under .ai-dev-runtime/observability",
            mode=mode,
        )

    resolved = path.resolve(strict=False)
    resolved_parts = tuple(part.casefold() for part in resolved.parts)
    has_runtime_root = any(
        resolved_parts[index : index + 2] == runtime_pair
        for index in range(len(resolved_parts) - 1)
    )
    current_drive = Path.cwd().resolve(strict=False).drive.casefold()
    same_drive = not current_drive or resolved.drive.casefold() == current_drive
    if not has_runtime_root or not same_drive:
        _reject(
            "observability_outbox_path_invalid",
            "observability outbox must stay under the workspace runtime",
            mode=mode,
        )

    return path


@dataclass(frozen=True, slots=True)
class ObservabilityConfig:
    mode: ObservabilityMode = "off"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = ""
    outbox_path: Path = field(default_factory=lambda: _DEFAULT_OUTBOX_PATH)

    def __post_init__(self) -> None:
        mode = str(self.mode).strip().lower()
        if mode not in _ALLOWED_MODES:
            _reject(
                "observability_invalid_mode",
                "BRIDLE_OBSERVABILITY_MODE must be off or local_langfuse",
                mode=mode,
            )

        public_key = self.langfuse_public_key.strip()
        secret_key = self.langfuse_secret_key.strip()
        host = self.langfuse_host.strip()
        outbox_path = Path(self.outbox_path)

        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "langfuse_public_key", public_key)
        object.__setattr__(self, "langfuse_secret_key", secret_key)

        if mode == "local_langfuse":
            if not public_key or not secret_key:
                _reject(
                    "observability_credentials_missing",
                    "local_langfuse requires both Langfuse keys",
                    mode=mode,
                )
            host = _validate_local_host(host, mode=mode)
            outbox_path = _validate_outbox_path(outbox_path, mode=mode)

        object.__setattr__(self, "langfuse_host", host.rstrip("/"))
        object.__setattr__(self, "outbox_path", outbox_path)

    @property
    def enabled(self) -> bool:
        return self.mode == "local_langfuse"

    @property
    def provider(self) -> str:
        return "langfuse" if self.enabled else "noop"

    @classmethod
    def from_env(cls) -> ObservabilityConfig:
        mode = os.getenv("BRIDLE_OBSERVABILITY_MODE", "off")
        outbox_path = os.getenv(
            "BRIDLE_OBSERVABILITY_OUTBOX_PATH",
            str(_DEFAULT_OUTBOX_PATH),
        )
        return cls(
            mode=mode,  # type: ignore[arg-type]
            langfuse_public_key=os.getenv("LANGFUSE_PUBLIC_KEY", ""),
            langfuse_secret_key=os.getenv("LANGFUSE_SECRET_KEY", ""),
            langfuse_host=os.getenv("LANGFUSE_HOST", ""),
            outbox_path=Path(outbox_path),
        )

    @classmethod
    def disabled(cls) -> ObservabilityConfig:
        return cls()
