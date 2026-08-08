#!/usr/bin/env python3
"""Fail-closed gate for the opt-in B08 paid live API suite."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

try:
    from bridle.logging.facade import LoggingFacade, get_logging_facade
except ModuleNotFoundError:  # pragma: no cover - direct script execution fallback
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend" / "src"))
    from bridle.logging.facade import LoggingFacade, get_logging_facade

_EXPECTED_PROXY = "http://127.0.0.1:7890"
_EXPECTED_PROVIDER = "deepseek"
_EXPECTED_MODEL = "deepseek-v4-flash"
_EXPECTED_DEEPSEEK_HOST = "api.deepseek.com"
_LIVE_TESTS = (
    "backend/tests/live/test_controlled_real_api_chain.py::"
    "test_controlled_real_deepseek_ordinary_reply",
    "backend/tests/live/test_controlled_real_api_chain.py::test_controlled_real_deepseek_parent_child_chain",
)
_EXPECTED_JUNIT_TESTCASES = frozenset(
    {
        (
            "tests.live.test_controlled_real_api_chain",
            "test_controlled_real_deepseek_ordinary_reply",
        ),
        (
            "tests.live.test_controlled_real_api_chain",
            "test_controlled_real_deepseek_parent_child_chain",
        ),
    }
)
_EVIDENCE_SCHEMA = "bridle.live_api_evidence/v1"
_SUMMARY_SCHEMA = "bridle.live_api_summary/v1"
_COST_CEILING_USD_PER_MILLION_TOKENS = Decimal("4")
_REQUIRED_CATEGORIES = (
    "transport",
    "provider",
    "tool",
    "runtime",
    "observability",
    "container",
)
_SESSION_ID = re.compile(r"^[A-Za-z0-9._-]+$")
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_GITHUB_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_SAFE_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")
_PLACEHOLDER_SECRET = re.compile(
    r"(?i)(?:test|fake|dummy|example|change[-_]?me|placeholder)"
)
_AUTH_VALUE = re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "authorization",
        "auth",
        "key",
        "secret",
        "password",
        "conversation",
        "messages",
        "prompt",
        "response",
        "content",
        "body",
        "environment",
        "env",
        "env_snapshot",
    }
)


class B08LiveGateError(RuntimeError):
    """Stable, value-redacted gate failure."""

    def __init__(self, error_code: str, *, detail: str = "") -> None:
        self.error_code = error_code
        self.detail = detail
        super().__init__(f"{error_code}: {detail}" if detail else error_code)


@dataclass(frozen=True, slots=True)
class LiveBudget:
    max_provider_calls: int
    max_output_tokens: int
    max_total_tokens: int
    max_cost_usd: Decimal
    max_wall_seconds: int


@dataclass(frozen=True, slots=True)
class GateConfig:
    provider: str
    model: str
    base_url: str
    proxy: str
    langfuse_host: str
    budget: LiveBudget
    docker_evidence_dir: Path
    source_digest: str
    image_digest: str
    github_sha: str


@dataclass(frozen=True, slots=True)
class GateResult:
    evidence_dir: Path
    summary_path: Path


def _required(environ: Mapping[str, str], name: str, error_code: str) -> str:
    value = str(environ.get(name, "")).strip()
    if not value:
        raise B08LiveGateError(error_code, detail=name)
    return value


def _bounded_int(
    environ: Mapping[str, str],
    name: str,
    *,
    minimum: int,
    maximum: int,
) -> int:
    raw = _required(environ, name, "b08_budget_invalid")
    try:
        value = int(raw)
    except ValueError as exc:
        raise B08LiveGateError("b08_budget_invalid", detail=name) from exc
    if not minimum <= value <= maximum:
        raise B08LiveGateError("b08_budget_invalid", detail=name)
    return value


def _bounded_decimal(
    environ: Mapping[str, str],
    name: str,
    *,
    maximum: Decimal,
) -> Decimal:
    raw = _required(environ, name, "b08_budget_invalid")
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise B08LiveGateError("b08_budget_invalid", detail=name) from exc
    if not value.is_finite() or value <= 0 or value > maximum:
        raise B08LiveGateError("b08_budget_invalid", detail=name)
    return value


def _validate_remote_base_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").rstrip(".").casefold()
        port = parsed.port
    except ValueError as exc:
        raise B08LiveGateError("b08_remote_base_url_required") from exc
    reserved_suffixes = (".localhost", ".test", ".invalid", ".example")
    if (
        parsed.scheme != "https"
        or not hostname
        or hostname != _EXPECTED_DEEPSEEK_HOST
        or hostname in {"localhost", "127.0.0.1", "::1"}
        or hostname.endswith(reserved_suffixes)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or port not in {None, 443}
    ):
        raise B08LiveGateError("b08_remote_base_url_required")
    return value.rstrip("/")


def _validate_langfuse(environ: Mapping[str, str]) -> str:
    mode = _required(
        environ,
        "BRIDLE_OBSERVABILITY_MODE",
        "b08_local_langfuse_required",
    )
    public_key = _required(
        environ,
        "LANGFUSE_PUBLIC_KEY",
        "b08_local_langfuse_required",
    )
    secret_key = _required(
        environ,
        "LANGFUSE_SECRET_KEY",
        "b08_local_langfuse_required",
    )
    host = _required(environ, "LANGFUSE_HOST", "b08_local_langfuse_required")
    if mode != "local_langfuse" or not public_key or not secret_key:
        raise B08LiveGateError("b08_local_langfuse_required")
    try:
        parsed = urlsplit(host)
        hostname = (parsed.hostname or "").casefold()
        port = parsed.port
    except ValueError as exc:
        raise B08LiveGateError("b08_local_langfuse_required") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or hostname not in {"localhost", "127.0.0.1", "::1"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise B08LiveGateError("b08_local_langfuse_required")
    return host.rstrip("/")


def _validate_budget(environ: Mapping[str, str]) -> LiveBudget:
    budget = LiveBudget(
        max_provider_calls=_bounded_int(
            environ,
            "BRIDLE_LIVE_API_MAX_PROVIDER_CALLS",
            minimum=1,
            maximum=6,
        ),
        max_output_tokens=_bounded_int(
            environ,
            "BRIDLE_LIVE_API_MAX_OUTPUT_TOKENS",
            minimum=32,
            maximum=256,
        ),
        max_total_tokens=_bounded_int(
            environ,
            "BRIDLE_LIVE_API_MAX_TOTAL_TOKENS",
            minimum=128,
            maximum=4096,
        ),
        max_cost_usd=_bounded_decimal(
            environ,
            "BRIDLE_LIVE_API_MAX_COST_USD",
            maximum=Decimal("0.02"),
        ),
        max_wall_seconds=_bounded_int(
            environ,
            "BRIDLE_LIVE_API_MAX_WALL_SECONDS",
            minimum=10,
            maximum=180,
        ),
    )
    if budget.max_total_tokens < budget.max_output_tokens:
        raise B08LiveGateError(
            "b08_budget_invalid",
            detail="BRIDLE_LIVE_API_MAX_TOTAL_TOKENS",
        )
    estimated_cost_ceiling = (
        Decimal(budget.max_total_tokens)
        * _COST_CEILING_USD_PER_MILLION_TOKENS
        / Decimal(1_000_000)
    )
    if estimated_cost_ceiling > budget.max_cost_usd:
        raise B08LiveGateError(
            "b08_budget_invalid",
            detail="BRIDLE_LIVE_API_MAX_COST_USD",
        )
    return budget


def _validate_configuration(
    repo_root: Path,
    environ: Mapping[str, str],
) -> GateConfig:
    if environ.get("BRIDLE_RUN_LIVE_API_TESTS") != "1":
        raise B08LiveGateError("b08_live_opt_in_required")

    provider = _required(environ, "BRIDLE_AGENT_PROVIDER", "b08_real_provider_required")
    if provider != _EXPECTED_PROVIDER:
        raise B08LiveGateError("b08_real_provider_required")
    model = _required(environ, "BRIDLE_AGENT_MODEL", "b08_real_model_required")
    if model != _EXPECTED_MODEL:
        raise B08LiveGateError("b08_real_model_required")
    api_key = _required(environ, "BRIDLE_AGENT_API_KEY", "b08_real_api_key_required")
    if len(api_key) < 16 or _PLACEHOLDER_SECRET.search(api_key):
        raise B08LiveGateError("b08_real_api_key_required")
    base_url = _validate_remote_base_url(
        _required(environ, "BRIDLE_AGENT_BASE_URL", "b08_remote_base_url_required")
    )

    proxy = _required(environ, "BRIDLE_AGENT_PROXY", "b08_proxy_required")
    if proxy != _EXPECTED_PROXY:
        raise B08LiveGateError("b08_proxy_required")
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        configured = str(environ.get(name, "")).strip()
        if configured and configured != _EXPECTED_PROXY:
            raise B08LiveGateError("b08_proxy_required", detail=name)

    langfuse_host = _validate_langfuse(environ)
    budget = _validate_budget(environ)
    docker_evidence_dir = Path(
        _required(
            environ,
            "BRIDLE_B07_DOCKER_EVIDENCE_DIR",
            "b08_container_receipt_required",
        )
    ).resolve(strict=False)
    runtime_root = (repo_root / ".ai-dev-runtime").resolve(strict=False)
    try:
        docker_evidence_dir.relative_to(runtime_root)
    except ValueError as exc:
        raise B08LiveGateError("b08_container_receipt_required") from exc
    if not (docker_evidence_dir / "session-summary.json").is_file():
        raise B08LiveGateError("b08_container_receipt_required")

    source_digest = _required(
        environ,
        "BRIDLE_REVIEW_SOURCE_DIGEST",
        "b08_container_identity_required",
    )
    image_digest = _required(
        environ,
        "BRIDLE_REVIEW_IMAGE_DIGEST",
        "b08_container_identity_required",
    )
    github_sha = _required(environ, "GITHUB_SHA", "b08_container_identity_required")
    if not _SHA256.fullmatch(source_digest) or not _SHA256.fullmatch(image_digest):
        raise B08LiveGateError("b08_container_identity_required")
    if not _GITHUB_SHA.fullmatch(github_sha):
        raise B08LiveGateError("b08_container_identity_required")

    return GateConfig(
        provider=provider,
        model=model,
        base_url=base_url,
        proxy=proxy,
        langfuse_host=langfuse_host,
        budget=budget,
        docker_evidence_dir=docker_evidence_dir,
        source_digest=source_digest,
        image_digest=image_digest,
        github_sha=github_sha,
    )


def _create_evidence_dir(
    repo_root: Path,
    evidence_root: Path,
    session_id: str,
) -> Path:
    resolved_repo = repo_root.resolve(strict=False)
    if resolved_repo.drive and resolved_repo.drive.casefold() != "d:":
        raise B08LiveGateError("b08_workspace_drive_required")
    runtime_root = (resolved_repo / ".ai-dev-runtime").resolve(strict=False)
    resolved_root = evidence_root.resolve(strict=False)
    try:
        resolved_root.relative_to(runtime_root)
    except ValueError as exc:
        raise B08LiveGateError(
            "b08_evidence_path_outside_runtime",
            detail=str(resolved_root),
        ) from exc
    if not _SESSION_ID.fullmatch(session_id):
        raise B08LiveGateError("b08_evidence_session_id_invalid")
    session_dir = resolved_root / session_id
    try:
        session_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise B08LiveGateError("b08_evidence_session_exists") from exc
    return session_dir


def _invoke(
    run: Callable[..., subprocess.CompletedProcess[str]],
    argv: list[str],
    *,
    timeout: int,
    error_code: str,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    try:
        return run(argv, timeout=timeout, check=False, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise B08LiveGateError(error_code, detail=type(exc).__name__) from exc


def _load_json(path: Path, *, missing_code: str, invalid_code: str) -> dict[str, Any]:
    if not path.is_file():
        raise B08LiveGateError(missing_code)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise B08LiveGateError(invalid_code) from exc
    if not isinstance(payload, dict):
        raise B08LiveGateError(invalid_code)
    return payload


def _container_session_id(config: GateConfig) -> str:
    summary = _load_json(
        config.docker_evidence_dir / "session-summary.json",
        missing_code="b08_container_receipt_required",
        invalid_code="b08_container_receipt_invalid",
    )
    if (
        summary.get("complete") is not True
        or summary.get("status") != "passed"
        or summary.get("pytest_exitstatus") != 0
        or summary.get("platform") != "linux"
        or summary.get("source_digest") != config.source_digest
        or summary.get("github_sha") != config.github_sha
        or not isinstance(summary.get("session_id"), str)
        or not summary["session_id"]
    ):
        raise B08LiveGateError("b08_container_receipt_invalid")
    return str(summary["session_id"])


def _validate_junit(path: Path) -> None:
    if not path.is_file():
        raise B08LiveGateError("b08_live_junit_missing")
    try:
        root = ET.parse(path).getroot()
        suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
        tests = sum(int(suite.attrib.get("tests", "0")) for suite in suites)
        failures = sum(int(suite.attrib.get("failures", "0")) for suite in suites)
        errors = sum(int(suite.attrib.get("errors", "0")) for suite in suites)
        skipped = sum(int(suite.attrib.get("skipped", "0")) for suite in suites)
        testcases = list(root.iter("testcase"))
        testcase_ids = {
            (str(case.attrib.get("classname", "")), str(case.attrib.get("name", "")))
            for case in testcases
        }
    except (ET.ParseError, OSError, ValueError) as exc:
        raise B08LiveGateError("b08_live_junit_invalid") from exc
    if tests != len(_LIVE_TESTS):
        raise B08LiveGateError("b08_live_tests_missing")
    if failures or errors:
        raise B08LiveGateError("b08_live_tests_failed")
    if skipped:
        raise B08LiveGateError("b08_live_tests_all_skipped")
    if (
        len(testcases) != len(_EXPECTED_JUNIT_TESTCASES)
        or testcase_ids != _EXPECTED_JUNIT_TESTCASES
    ):
        raise B08LiveGateError("b08_live_tests_missing")


def _number(value: object, *, code: str) -> Decimal:
    if isinstance(value, bool):
        raise B08LiveGateError(code)
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise B08LiveGateError(code) from exc
    if not result.is_finite():
        raise B08LiveGateError(code)
    return result


def _assert_no_sensitive_payload(
    value: object,
    *,
    configured_secrets: tuple[str, ...],
) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            normalized = re.sub(r"[^a-z0-9]+", "_", str(key).casefold()).strip("_")
            if (
                normalized in _SENSITIVE_KEYS
                or "api_key" in normalized
                or "authorization" in normalized
                or "env_snapshot" in normalized
                or normalized.endswith("_secret")
            ):
                raise B08LiveGateError(
                    "b08_live_evidence_sensitive",
                    detail="forbidden_field",
                )
            _assert_no_sensitive_payload(nested, configured_secrets=configured_secrets)
        return
    if isinstance(value, list):
        for nested in value:
            _assert_no_sensitive_payload(nested, configured_secrets=configured_secrets)
        return
    if isinstance(value, str):
        if _AUTH_VALUE.search(value):
            raise B08LiveGateError("b08_live_evidence_sensitive", detail="authorization")
        for secret in configured_secrets:
            if secret and secret in value:
                raise B08LiveGateError("b08_live_evidence_sensitive", detail="secret")


def _require_passed_category(
    categories: dict[str, Any],
    name: str,
) -> dict[str, Any]:
    category = categories.get(name)
    if not isinstance(category, dict) or category.get("status") != "passed":
        raise B08LiveGateError("b08_live_evidence_invalid", detail=name)
    return category


def _validate_live_evidence(
    payload: dict[str, Any],
    *,
    config: GateConfig,
    container_session_id: str,
    environ: Mapping[str, str],
) -> dict[str, Any]:
    configured_secrets = (
        str(environ.get("BRIDLE_AGENT_API_KEY", "")),
        str(environ.get("LANGFUSE_PUBLIC_KEY", "")),
        str(environ.get("LANGFUSE_SECRET_KEY", "")),
    )
    _assert_no_sensitive_payload(payload, configured_secrets=configured_secrets)
    if (
        payload.get("schema") != _EVIDENCE_SCHEMA
        or payload.get("complete") is not True
        or payload.get("status") != "passed"
        or payload.get("provider") != config.provider
        or payload.get("model") != config.model
    ):
        raise B08LiveGateError("b08_live_evidence_invalid")
    categories = payload.get("categories")
    if not isinstance(categories, dict) or set(categories) != set(_REQUIRED_CATEGORIES):
        raise B08LiveGateError("b08_live_evidence_invalid", detail="categories")
    checked = {
        name: _require_passed_category(categories, name)
        for name in _REQUIRED_CATEGORIES
    }

    transport = checked["transport"]
    usage = transport.get("usage")
    if not isinstance(transport.get("request_id"), str) or not transport["request_id"]:
        raise B08LiveGateError("b08_live_evidence_invalid", detail="request_id")
    if not isinstance(usage, dict):
        raise B08LiveGateError("b08_live_evidence_invalid", detail="usage")
    prompt_tokens = _number(
        usage.get("prompt_tokens"),
        code="b08_live_evidence_invalid",
    )
    completion_tokens = _number(
        usage.get("completion_tokens"),
        code="b08_live_evidence_invalid",
    )
    usage_total = _number(usage.get("total_tokens"), code="b08_live_evidence_invalid")
    usage_values = (prompt_tokens, completion_tokens, usage_total)
    if (
        prompt_tokens < 0
        or completion_tokens < 0
        or usage_total <= 0
        or any(value != value.to_integral_value() for value in usage_values)
        or prompt_tokens + completion_tokens != usage_total
    ):
        raise B08LiveGateError("b08_live_evidence_invalid", detail="usage")

    provider = checked["provider"]
    if (
        provider.get("provider") != config.provider
        or provider.get("model") != config.model
        or provider.get("ordinary_reply_verified") is not True
    ):
        raise B08LiveGateError("b08_live_evidence_invalid", detail="provider")
    if (
        not isinstance(checked["tool"].get("tool_name"), str)
        or not checked["tool"]["tool_name"]
        or checked["tool"].get("call_count") != 1
    ):
        raise B08LiveGateError("b08_live_evidence_invalid", detail="tool")
    runtime = checked["runtime"]
    child_attempt_id = runtime.get("child_attempt_id")
    if (
        not isinstance(runtime.get("parent_turn_id"), str)
        or not runtime["parent_turn_id"]
        or not isinstance(child_attempt_id, str)
        or not child_attempt_id
        or runtime.get("result_message_id") != f"child-result-{child_attempt_id}"
        or runtime.get("mail_status") != "delivered"
        or runtime.get("provider_request_state") != "finished"
        or runtime.get("node_resolution") != "applied"
        or runtime.get("child_provider") != config.provider
        or not isinstance(runtime.get("trace_id"), str)
        or not runtime["trace_id"]
        or runtime.get("terminal_status") != "completed"
        or runtime.get("duplicate_result_blocked") is not True
        or runtime.get("duplicate_error_code")
        != "runtime_child_attempt_receipt_conflict"
    ):
        raise B08LiveGateError("b08_live_evidence_invalid", detail="runtime")
    observability = checked["observability"]
    if (
        not isinstance(observability.get("trace_id"), str)
        or observability["trace_id"] != runtime["trace_id"]
        or not isinstance(observability.get("observation_count"), int)
        or isinstance(observability.get("observation_count"), bool)
        or observability["observation_count"] <= 0
    ):
        raise B08LiveGateError("b08_live_evidence_invalid", detail="observability")
    container = checked["container"]
    if (
        container.get("docker_session_id") != container_session_id
        or container.get("platform") != "linux"
        or container.get("source_digest") != config.source_digest
        or container.get("image_digest") != config.image_digest
        or container.get("github_sha") != config.github_sha
    ):
        raise B08LiveGateError("b08_live_evidence_invalid", detail="container")

    budget = payload.get("budget")
    if not isinstance(budget, dict):
        raise B08LiveGateError("b08_live_evidence_invalid", detail="budget")
    expected = {
        "max_provider_calls": Decimal(config.budget.max_provider_calls),
        "max_output_tokens": Decimal(config.budget.max_output_tokens),
        "max_total_tokens": Decimal(config.budget.max_total_tokens),
        "max_cost_usd": config.budget.max_cost_usd,
        "max_wall_seconds": Decimal(config.budget.max_wall_seconds),
    }
    for name, expected_value in expected.items():
        if _number(budget.get(name), code="b08_live_evidence_invalid") != expected_value:
            raise B08LiveGateError("b08_live_evidence_invalid", detail=name)
    actual_calls = _number(
        budget.get("actual_provider_calls"),
        code="b08_live_evidence_invalid",
    )
    actual_tokens = _number(
        budget.get("actual_total_tokens"),
        code="b08_live_evidence_invalid",
    )
    estimated_cost = _number(
        budget.get("estimated_cost_usd"),
        code="b08_live_evidence_invalid",
    )
    actual_wall_seconds = _number(
        budget.get("actual_wall_seconds"),
        code="b08_live_evidence_invalid",
    )
    if (
        actual_calls != actual_calls.to_integral_value()
        or actual_tokens != actual_tokens.to_integral_value()
    ):
        raise B08LiveGateError("b08_live_evidence_invalid", detail="budget")
    if (
        actual_calls < 1
        or actual_tokens < 1
        or estimated_cost < 0
        or actual_wall_seconds < 0
        or actual_calls > expected["max_provider_calls"]
        or completion_tokens > expected["max_output_tokens"]
        or actual_tokens > expected["max_total_tokens"]
        or estimated_cost > expected["max_cost_usd"]
        or actual_wall_seconds > expected["max_wall_seconds"]
        or usage_total != actual_tokens
    ):
        raise B08LiveGateError("b08_live_budget_exceeded")

    return {
        "schema": _SUMMARY_SCHEMA,
        "status": "passed",
        "provider": config.provider,
        "model": config.model,
        "budget": {
            "max_provider_calls": config.budget.max_provider_calls,
            "max_output_tokens": config.budget.max_output_tokens,
            "max_total_tokens": config.budget.max_total_tokens,
            "max_cost_usd": float(config.budget.max_cost_usd),
            "max_wall_seconds": config.budget.max_wall_seconds,
            "actual_provider_calls": int(actual_calls),
            "actual_total_tokens": int(actual_tokens),
            "estimated_cost_usd": float(estimated_cost),
            "actual_wall_seconds": float(actual_wall_seconds),
        },
        "categories": {
            "transport": {
                "status": "passed",
                "request_id": transport["request_id"],
                "usage": {
                    "prompt_tokens": int(
                        prompt_tokens
                    ),
                    "completion_tokens": int(
                        completion_tokens
                    ),
                    "total_tokens": int(usage_total),
                },
            },
            "provider": {
                "status": "passed",
                "provider": config.provider,
                "model": config.model,
                "ordinary_reply_verified": True,
            },
            "tool": {
                "status": "passed",
                "tool_name": checked["tool"]["tool_name"],
                "call_count": 1,
            },
            "runtime": {
                "status": "passed",
                "parent_turn_id": runtime["parent_turn_id"],
                "child_attempt_id": child_attempt_id,
                "result_message_id": runtime["result_message_id"],
                "mail_status": "delivered",
                "provider_request_state": "finished",
                "node_resolution": "applied",
                "child_provider": config.provider,
                "trace_id": runtime["trace_id"],
                "terminal_status": "completed",
                "duplicate_result_blocked": True,
                "duplicate_error_code": runtime["duplicate_error_code"],
            },
            "observability": {
                "status": "passed",
                "trace_id": observability["trace_id"],
                "observation_count": observability["observation_count"],
            },
            "container": {
                "status": "passed",
                "docker_session_id": container_session_id,
                "platform": "linux",
                "source_digest": config.source_digest,
                "image_digest": config.image_digest,
                "github_sha": config.github_sha,
            },
        },
    }


def _validate_failure_evidence(
    payload: dict[str, Any],
    *,
    config: GateConfig,
    environ: Mapping[str, str],
) -> dict[str, Any]:
    configured_secrets = (
        str(environ.get("BRIDLE_AGENT_API_KEY", "")),
        str(environ.get("LANGFUSE_PUBLIC_KEY", "")),
        str(environ.get("LANGFUSE_SECRET_KEY", "")),
    )
    _assert_no_sensitive_payload(payload, configured_secrets=configured_secrets)
    failure = payload.get("failure")
    if (
        payload.get("schema") != _EVIDENCE_SCHEMA
        or payload.get("complete") is not False
        or payload.get("status") != "failed"
        or payload.get("provider") != config.provider
        or payload.get("model") != config.model
        or not isinstance(failure, dict)
    ):
        raise B08LiveGateError("b08_live_failure_evidence_invalid")
    layer = failure.get("layer")
    error_code = failure.get("error_code")
    if (
        layer not in _REQUIRED_CATEGORIES
        or not isinstance(error_code, str)
        or not _SAFE_ERROR_CODE.fullmatch(error_code)
    ):
        raise B08LiveGateError("b08_live_failure_evidence_invalid")
    return {
        "schema": _SUMMARY_SCHEMA,
        "status": "failed",
        "provider": config.provider,
        "model": config.model,
        "failure": {"layer": layer, "error_code": error_code},
    }


def _runtime_failure_summary(config: GateConfig, *, error_code: str) -> dict[str, Any]:
    return {
        "schema": _SUMMARY_SCHEMA,
        "status": "failed",
        "provider": config.provider,
        "model": config.model,
        "failure": {"layer": "runtime", "error_code": error_code},
    }


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _log_stage(
    facade: LoggingFacade,
    action: str,
    status: str,
    *,
    run_id: str,
    phase: str,
    detail: dict[str, Any] | None = None,
) -> None:
    method = facade.error_event if status == "failed" else facade.info_event
    method(action, status, run_id=run_id, phase=phase, detail=detail or {})


def execute_gate(
    repo_root: Path,
    evidence_root: Path,
    *,
    environ: Mapping[str, str] | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    python_executable: str | None = None,
    session_id: str | None = None,
    facade: LoggingFacade | None = None,
) -> GateResult:
    """Run the opt-in paid suite only after every local precondition is proven."""
    resolved_repo = repo_root.resolve(strict=False)
    source_env = dict(os.environ if environ is None else environ)
    run_process = subprocess.run if run is None else run
    python = sys.executable if python_executable is None else python_executable
    current_session = session_id or f"b08-{uuid.uuid4().hex}"
    logger = facade or get_logging_facade()
    started = time.monotonic()
    _log_stage(
        logger,
        "b08_live_api_gate",
        "started",
        run_id=current_session,
        phase="preflight",
    )
    try:
        config = _validate_configuration(resolved_repo, source_env)
        evidence_dir = _create_evidence_dir(
            resolved_repo,
            evidence_root,
            current_session,
        )
        _log_stage(
            logger,
            "b08_live_api_preflight",
            "completed",
            run_id=current_session,
            phase="preflight",
            detail={
                "provider": config.provider,
                "model": config.model,
                "proxy": _EXPECTED_PROXY,
                "observability": "local_langfuse",
            },
        )

        _log_stage(
            logger,
            "b08_live_api_container_receipt",
            "started",
            run_id=current_session,
            phase="container",
        )
        container_session_id = _container_session_id(config)
        docker_result = _invoke(
            run_process,
            [
                python,
                str(resolved_repo / "scripts" / "ci" / "run_docker_gate.py"),
                str(resolved_repo),
                str(config.docker_evidence_dir),
                "--source-digest",
                config.source_digest,
                "--image-digest",
                config.image_digest,
                "--github-sha",
                config.github_sha,
            ],
            timeout=120,
            error_code="b08_container_receipt_invalid",
            cwd=str(resolved_repo),
            capture_output=True,
            text=True,
        )
        if docker_result.returncode != 0:
            raise B08LiveGateError("b08_container_receipt_invalid")
        _log_stage(
            logger,
            "b08_live_api_container_receipt",
            "completed",
            run_id=current_session,
            phase="container",
            detail={"docker_session_id": container_session_id},
        )

        live_evidence_path = evidence_dir / "live-evidence.json"
        junit_path = evidence_dir / "pytest.xml"
        summary_path = evidence_dir / "summary.json"

        def persist_failure_summary(summary: dict[str, Any]) -> None:
            summary.update(
                {
                    "run_id": current_session,
                    "recorded_at": datetime.now(tz=UTC).isoformat(),
                }
            )
            _write_json(summary_path, summary)
            failure = summary["failure"]
            _log_stage(
                logger,
                "b08_live_api_evidence",
                "failed",
                run_id=current_session,
                phase=str(failure["layer"]),
                detail={
                    "error_code": str(failure["error_code"]),
                    "summary_path": str(summary_path),
                },
            )

        gate_env = dict(source_env)
        gate_env.update(
            {
                "BRIDLE_LIVE_API_RUN_ID": current_session,
                "BRIDLE_LIVE_API_EVIDENCE_FILE": str(live_evidence_path),
                "BRIDLE_OBSERVABILITY_OUTBOX_PATH": str(
                    evidence_dir / "trace-outbox.sqlite3"
                ),
                "BRIDLE_AGENT_PROXY": _EXPECTED_PROXY,
                "HTTPS_PROXY": _EXPECTED_PROXY,
                "HTTP_PROXY": _EXPECTED_PROXY,
            }
        )
        _log_stage(
            logger,
            "b08_live_api_tests",
            "started",
            run_id=current_session,
            phase="live_tests",
            detail={"targets": list(_LIVE_TESTS)},
        )
        try:
            test_result = _invoke(
                run_process,
                [
                    python,
                    "-m",
                    "pytest",
                    "-q",
                    f"--junitxml={junit_path}",
                    *_LIVE_TESTS,
                ],
                timeout=config.budget.max_wall_seconds,
                error_code="b08_live_tests_failed",
                cwd=str(resolved_repo),
                env=gate_env,
                capture_output=True,
                text=True,
            )
        except B08LiveGateError as exc:
            launch_error = (
                "live_test_timeout"
                if exc.detail == "TimeoutExpired"
                else "live_test_launch_failed"
            )
            failure_summary = _runtime_failure_summary(
                config,
                error_code=launch_error,
            )
            persist_failure_summary(failure_summary)
            raise B08LiveGateError(
                "b08_live_tests_failed",
                detail=f"layer=runtime;error_code={launch_error}",
            ) from exc
        if test_result.returncode != 0:
            try:
                failure_payload = _load_json(
                    live_evidence_path,
                    missing_code="b08_live_failure_evidence_missing",
                    invalid_code="b08_live_failure_evidence_invalid",
                )
                failure_summary = _validate_failure_evidence(
                    failure_payload,
                    config=config,
                    environ=source_env,
                )
            except B08LiveGateError as evidence_error:
                fallback_code = (
                    "live_failure_evidence_missing"
                    if evidence_error.error_code == "b08_live_failure_evidence_missing"
                    else "live_failure_evidence_invalid"
                )
                failure_summary = _runtime_failure_summary(
                    config,
                    error_code=fallback_code,
                )
            persist_failure_summary(failure_summary)
            failure = failure_summary["failure"]
            raise B08LiveGateError(
                "b08_live_tests_failed",
                detail=(
                    f"layer={failure['layer']};error_code={failure['error_code']};"
                    f"exit_code={test_result.returncode}"
                ),
            )
        _validate_junit(junit_path)
        _log_stage(
            logger,
            "b08_live_api_tests",
            "completed",
            run_id=current_session,
            phase="live_tests",
            detail={"exit_code": 0},
        )

        _log_stage(
            logger,
            "b08_live_api_evidence",
            "started",
            run_id=current_session,
            phase="evidence",
        )
        live_payload = _load_json(
            live_evidence_path,
            missing_code="b08_live_evidence_missing",
            invalid_code="b08_live_evidence_invalid",
        )
        summary = _validate_live_evidence(
            live_payload,
            config=config,
            container_session_id=container_session_id,
            environ=source_env,
        )
        summary.update(
            {
                "run_id": current_session,
                "recorded_at": datetime.now(tz=UTC).isoformat(),
            }
        )
        _write_json(summary_path, summary)
        _log_stage(
            logger,
            "b08_live_api_evidence",
            "completed",
            run_id=current_session,
            phase="evidence",
            detail={"summary_path": str(summary_path)},
        )
        _log_stage(
            logger,
            "b08_live_api_gate",
            "completed",
            run_id=current_session,
            phase="complete",
            detail={"duration_ms": int((time.monotonic() - started) * 1000)},
        )
        return GateResult(evidence_dir=evidence_dir, summary_path=summary_path)
    except B08LiveGateError as exc:
        _log_stage(
            logger,
            "b08_live_api_gate",
            "failed",
            run_id=current_session,
            phase="failed",
            detail={"error_code": exc.error_code},
        )
        raise
    except Exception as exc:
        _log_stage(
            logger,
            "b08_live_api_gate",
            "failed",
            run_id=current_session,
            phase="failed",
            detail={"error_code": type(exc).__name__},
        )
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo_root", type=Path)
    parser.add_argument("evidence_root", type=Path)
    args = parser.parse_args(argv)
    try:
        result = execute_gate(args.repo_root, args.evidence_root)
    except B08LiveGateError as exc:
        print(f"b08_live_api_gate_failed: {exc.error_code}", file=sys.stderr)
        return 1
    except Exception:
        print("b08_live_api_gate_failed: b08_live_gate_unexpected", file=sys.stderr)
        return 1
    print(f"b08_live_api_gate_passed summary={result.summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
