"""Application-owned OpenAI-compatible asynchronous HTTP adapter."""
from __future__ import annotations

import asyncio
import json
import math
import random
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from bridle.agent.providers.errors import UpstreamProviderError
from bridle.logging.jsonl import log_event

_MAX_ATTEMPTS = 3
_BACKOFF_BASE_SECONDS = 0.5
_BACKOFF_CAP_SECONDS = 8.0
_RETRY_AFTER_MAX_SECONDS = 300.0
_ENDPOINT_LIMIT_DEADLINES: dict[str, float] = {}


class OpenAICompatibleClient(Protocol):
    async def chat_completion(
        self,
        *,
        messages: list[dict],
        model: str,
        tools: list[dict] | None = None,
        timeout_seconds: float,
        response_format: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        ...


class LLMHttpError(UpstreamProviderError):
    """Backward-compatible name for a safe upstream provider failure."""


class HttpOpenAICompatibleClient:
    """Borrow an application-owned ``httpx.AsyncClient`` for model requests."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        http_client: httpx.AsyncClient,
        provider: str = "openai_compatible",
        clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], datetime] | None = None,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
        rng: Callable[[], float] | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client
        self._provider = provider
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock or (lambda: datetime.now(UTC))
        self._sleeper = sleeper or asyncio.sleep
        self._rng = rng or random.random
        self._endpoint_key = _endpoint_key(self._base_url)

    async def chat_completion(
        self,
        *,
        messages: list[dict],
        model: str,
        tools: list[dict] | None = None,
        timeout_seconds: float,
        response_format: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"model": model, "messages": messages}
        if tools:
            body["tools"] = tools
        if response_format is not None:
            body["response_format"] = dict(response_format)
        payload = json.dumps(body).encode("utf-8")
        url = f"{self._base_url}/chat/completions"
        logical_request_id = uuid4().hex
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
            "X-Request-ID": logical_request_id,
        }
        started = self._clock()
        elapsed_budget_seconds = max(1.0, float(timeout_seconds))

        for attempt in range(1, _MAX_ATTEMPTS + 1):
            await self._wait_for_endpoint_limit(
                started=started,
                attempt=attempt,
                request_id=logical_request_id,
                elapsed_budget_seconds=elapsed_budget_seconds,
            )
            remaining = elapsed_budget_seconds - (self._clock() - started)
            if remaining <= 0:
                _log_attempt(
                    attempt=attempt,
                    backoff=0.0,
                    status=None,
                    request_id=logical_request_id,
                    retryable=True,
                    error_code="provider_timeout",
                )
                raise self._error(
                    code="provider_timeout",
                    upstream_status=None,
                    retryable=True,
                    attempts=attempt - 1,
                    request_id=logical_request_id,
                    interruption_state="not_written",
                )
            try:
                response = await self._http_client.post(
                    url,
                    content=payload,
                    headers=headers,
                    timeout=httpx.Timeout(remaining),
                )
            except asyncio.CancelledError:
                _log_attempt(
                    attempt=attempt,
                    backoff=0.0,
                    status=None,
                    request_id=logical_request_id,
                    retryable=False,
                    error_code="cancelled",
                )
                raise
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                delay = self._jitter(attempt) if attempt < _MAX_ATTEMPTS else 0.0
                _log_attempt(
                    attempt=attempt,
                    backoff=delay,
                    status=None,
                    request_id=logical_request_id,
                    retryable=True,
                    error_code=type(exc).__name__,
                )
                if not self._can_retry(
                    started,
                    attempt,
                    delay,
                    elapsed_budget_seconds,
                ):
                    raise self._error(
                        code="provider_connection_error",
                        upstream_status=None,
                        retryable=True,
                        attempts=attempt,
                        request_id=logical_request_id,
                        interruption_state="not_written",
                    ) from None
                await self._sleeper(delay)
                continue
            except httpx.RequestError:
                _log_attempt(
                    attempt=attempt,
                    backoff=0.0,
                    status=None,
                    request_id=logical_request_id,
                    retryable=False,
                    error_code="interrupted_unknown",
                )
                raise self._error(
                    code="interrupted_unknown",
                    upstream_status=None,
                    retryable=False,
                    attempts=attempt,
                    request_id=logical_request_id,
                    interruption_state="unknown",
                ) from None

            request_id = logical_request_id
            data = _safe_json(response)
            resource_exhausted = _finish_reason(data) == "insufficient_system_resource"
            if response.is_success and not resource_exhausted:
                if not _valid_completion_envelope(data):
                    _log_attempt(
                        attempt=attempt,
                        backoff=0.0,
                        status=response.status_code,
                        request_id=request_id,
                        retryable=False,
                        error_code="upstream_provider_invalid_response",
                    )
                    raise self._error(
                        code="upstream_provider_invalid_response",
                        upstream_status=response.status_code,
                        retryable=False,
                        attempts=attempt,
                        request_id=request_id,
                        interruption_state="response_received",
                    )
                _log_attempt(
                    attempt=attempt,
                    backoff=0.0,
                    status=response.status_code,
                    request_id=request_id,
                    retryable=False,
                    error_code="",
                )
                return data

            code = (
                "insufficient_system_resource"
                if resource_exhausted
                else _upstream_code(data, response.status_code)
            )
            retryable = resource_exhausted or response.status_code in {429, 500, 503}
            if response.status_code == 429:
                delay = self._retry_delay(response, attempt)
                current = _ENDPOINT_LIMIT_DEADLINES.get(self._endpoint_key, 0.0)
                _ENDPOINT_LIMIT_DEADLINES[self._endpoint_key] = max(
                    current,
                    self._clock() + delay,
                )
            elif retryable and attempt < _MAX_ATTEMPTS:
                delay = self._retry_delay(response, attempt)
            else:
                delay = 0.0
            _log_attempt(
                attempt=attempt,
                backoff=delay,
                status=response.status_code,
                request_id=request_id,
                retryable=retryable,
                error_code=code,
            )
            if not retryable or not self._can_retry(
                started,
                attempt,
                delay,
                elapsed_budget_seconds,
            ):
                raise self._error(
                    code=code,
                    upstream_status=response.status_code,
                    retryable=retryable,
                    attempts=attempt,
                    request_id=request_id,
                    interruption_state="response_received",
                )
            if response.status_code != 429:
                await self._sleeper(delay)

        raise AssertionError("unreachable retry loop")

    def _can_retry(
        self,
        started: float,
        attempt: int,
        delay: float,
        elapsed_budget_seconds: float,
    ) -> bool:
        if attempt >= _MAX_ATTEMPTS:
            return False
        return self._clock() - started + delay <= elapsed_budget_seconds

    def _jitter(self, attempt: int) -> float:
        ceiling = min(
            _BACKOFF_CAP_SECONDS,
            _BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)),
        )
        return max(0.0, float(self._rng())) * ceiling

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        raw = response.headers.get("retry-after", "").strip()
        if raw:
            try:
                seconds = float(raw)
                if math.isfinite(seconds) and 0 < seconds <= _RETRY_AFTER_MAX_SECONDS:
                    return seconds
            except ValueError:
                try:
                    target = parsedate_to_datetime(raw)
                    if target.tzinfo is None:
                        target = target.replace(tzinfo=UTC)
                    seconds = (target.astimezone(UTC) - self._wall_clock()).total_seconds()
                    if (
                        math.isfinite(seconds)
                        and 0 < seconds <= _RETRY_AFTER_MAX_SECONDS
                    ):
                        return seconds
                except (TypeError, ValueError, OverflowError):
                    pass
        return self._jitter(attempt)

    async def _wait_for_endpoint_limit(
        self,
        *,
        started: float,
        attempt: int,
        request_id: str,
        elapsed_budget_seconds: float,
    ) -> None:
        while True:
            delay = _ENDPOINT_LIMIT_DEADLINES.get(self._endpoint_key, 0.0) - self._clock()
            if delay <= 0:
                return
            if self._clock() - started + delay > elapsed_budget_seconds:
                _log_attempt(
                    attempt=attempt,
                    backoff=delay,
                    status=429,
                    request_id=request_id,
                    retryable=True,
                    error_code="rate_limited",
                )
                raise self._error(
                    code="rate_limited",
                    upstream_status=429,
                    retryable=True,
                    attempts=max(0, attempt - 1),
                    request_id=request_id,
                    interruption_state="not_written",
                )
            await self._sleeper(delay)

    def _error(
        self,
        *,
        code: str,
        upstream_status: int | None,
        retryable: bool,
        attempts: int,
        request_id: str,
        interruption_state: str,
    ) -> LLMHttpError:
        return LLMHttpError(
            provider=self._provider,
            code=code,
            upstream_status=upstream_status,
            upstream_code=code,
            retryable=retryable,
            attempts=attempts,
            request_id=request_id,
            interruption_state=interruption_state,
        )


def _endpoint_key(base_url: str) -> str:
    parsed = urlsplit(base_url)
    host = (parsed.hostname or "").lower()
    port = f":{parsed.port}" if parsed.port is not None else ""
    return f"{parsed.scheme.lower()}://{host}{port}{parsed.path.rstrip('/')}"


def _safe_json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _finish_reason(response: dict[str, Any]) -> str:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    choice = choices[0]
    if not isinstance(choice, dict):
        return ""
    return str(choice.get("finish_reason") or "")


def _valid_completion_envelope(response: dict[str, Any]) -> bool:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        return False
    choice = choices[0]
    return isinstance(choice, dict) and isinstance(choice.get("message"), dict)


def _upstream_code(response: dict[str, Any], status_code: int) -> str:
    del response
    return {
        401: "authentication_failed",
        403: "authentication_failed",
        408: "timeout",
        429: "rate_limited",
        500: "server_error",
        503: "server_error",
        504: "timeout",
    }.get(status_code, f"upstream_{status_code}")


def _log_attempt(
    *,
    attempt: int,
    backoff: float,
    status: int | None,
    request_id: str,
    retryable: bool,
    error_code: str,
) -> None:
    log_event(
        "provider_http_attempt",
        "failed" if error_code else "completed",
        detail={
            "attempt": attempt,
            "backoff": backoff,
            "status": status,
            "request_id": request_id,
            "retryable": retryable,
            "error_code": error_code,
        },
    )
