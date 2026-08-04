"""Deterministic payload minimization before local outbox persistence."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

_MAX_DEPTH = 6
_MAX_ITEMS = 32
_MAX_STRING_LENGTH = 512
_TRUNCATED = "...[truncated]"

_SENSITIVE_KEY_PARTS = (
    "authorization",
    "api_key",
    "apikey",
    "secret",
    "token",
    "cookie",
    "password",
    "credential",
    "private_key",
    "access_key",
)
_RAW_CONTENT_KEYS = frozenset(
    {
        "prompt",
        "prompts",
        "messages",
        "rendered_messages",
        "response",
        "responses",
        "code",
        "source_code",
        "command",
        "command_output",
        "stdout",
        "stderr",
        "environment",
        "env",
        "environment_variables",
    }
)
_SAFE_PROMPT_KEYS = frozenset(
    {"prompt_name", "prompt_version", "rendered_messages_count"}
)
_SAFE_USAGE_KEYS = frozenset(
    {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
    }
)


def _normalized_key(key: object) -> str:
    return str(key).strip().lower().replace("-", "_").replace(" ", "_")


def _drop_key(key: object) -> bool:
    normalized = _normalized_key(key)
    if normalized in _SAFE_PROMPT_KEYS or normalized in _SAFE_USAGE_KEYS:
        return False
    if normalized in _RAW_CONTENT_KEYS or normalized.startswith("raw_"):
        return True
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def _truncate_string(value: str) -> str:
    if len(value) <= _MAX_STRING_LENGTH:
        return value
    return value[:_MAX_STRING_LENGTH] + _TRUNCATED


def sanitize_payload(value: Any, *, _depth: int = 0) -> Any:
    """Return JSON-compatible bounded data without secrets or raw content."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _truncate_string(value)
    if _depth >= _MAX_DEPTH:
        return "[max-depth]"
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        items = sorted(value.items(), key=lambda item: str(item[0]))
        for key, item in items[:_MAX_ITEMS]:
            if _drop_key(key):
                continue
            sanitized[str(key)] = sanitize_payload(item, _depth=_depth + 1)
        if len(items) > _MAX_ITEMS:
            sanitized["_truncated_items"] = len(items) - _MAX_ITEMS
        return sanitized
    if isinstance(value, (set, frozenset)):
        sequence: Sequence[Any] = sorted(value, key=repr)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        sequence = value
    elif isinstance(value, (bytes, bytearray)):
        return f"[binary:{len(value)}]"
    else:
        return _truncate_string(str(value))
    sanitized_items = [
        sanitize_payload(item, _depth=_depth + 1)
        for item in list(sequence)[:_MAX_ITEMS]
    ]
    if len(sequence) > _MAX_ITEMS:
        sanitized_items.append({"_truncated_items": len(sequence) - _MAX_ITEMS})
    return sanitized_items
