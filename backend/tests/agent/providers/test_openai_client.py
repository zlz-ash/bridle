"""RED contracts for the application-owned OpenAI-compatible transport."""
from __future__ import annotations

import asyncio
import json
import logging
import math
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httpx
import pytest

import bridle.agent.providers.openai_client as openai_client_module
from bridle.agent.providers.errors import UpstreamProviderError
from bridle.agent.providers.openai_client import (
    HttpOpenAICompatibleClient,
    LLMHttpError,
)

_API_KEY = "b02-api-key-must-not-be-logged"
_BODY_SECRET = "b02-upstream-body-must-not-be-logged"
_OK_RESPONSE = {
    "choices": [{
        "message": {"role": "assistant", "content": '{"terminal_status":"completed"}'},
        "finish_reason": "stop",
    }],
    "usage": {},
}


class _DeterministicRuntime:
    def __init__(
        self,
        *,
        utc_now: datetime | None = None,
        random_values: list[float] | None = None,
    ) -> None:
        self.elapsed = 0.0
        self.utc_now = utc_now or datetime(2026, 1, 1, tzinfo=UTC)
        self.sleeps: list[float] = []
        self.random_values = list(random_values or [0.5, 0.5, 0.5])

    def clock(self) -> float:
        return self.elapsed

    def wall_clock(self) -> datetime:
        return self.utc_now

    def rng(self) -> float:
        return self.random_values.pop(0)

    async def sleeper(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.elapsed += delay
        self.utc_now += timedelta(seconds=delay)
        await asyncio.sleep(0)


def _adapter(
    http_client: httpx.AsyncClient,
    runtime: _DeterministicRuntime,
    *,
    base_url: str,
    provider: str = "openai_compatible",
    sleeper: Any | None = None,
) -> HttpOpenAICompatibleClient:
    return HttpOpenAICompatibleClient(
        api_key=_API_KEY,
        base_url=base_url,
        http_client=http_client,
        provider=provider,
        clock=runtime.clock,
        wall_clock=runtime.wall_clock,
        sleeper=sleeper or runtime.sleeper,
        rng=runtime.rng,
    )


async def _complete(
    adapter: HttpOpenAICompatibleClient,
) -> dict[str, Any]:
    return await adapter.chat_completion(
        messages=[{"role": "user", "content": "test-only request"}],
        model="deepseek-v4-flash",
        timeout_seconds=120,
    )


@pytest.mark.asyncio
async def test_generic_function_tools_are_forwarded_unchanged() -> None:
    runtime = _DeterministicRuntime()
    captured_body: dict[str, Any] = {}
    tools = [
        {
            "type": "function",
            "function": {
                "name": "report_blocked",
                "description": "Report a blocker.",
                "parameters": {
                    "type": "object",
                    "properties": {"reason": {"type": "string"}},
                    "required": ["reason"],
                    "additionalProperties": False,
                },
            },
        }
    ]

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_body.update(json.loads(request.content))
        return httpx.Response(200, json=_OK_RESPONSE, request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as http_client:
        result = await _adapter(
            http_client,
            runtime,
            base_url="https://generic-tools.example.test/v1",
        ).chat_completion(
            messages=[{"role": "user", "content": "test-only request"}],
            model="deepseek-v4-flash",
            tools=tools,
            timeout_seconds=120,
        )

    assert result == _OK_RESPONSE
    assert captured_body["tools"] == tools
    assert "strict" not in json.dumps(captured_body["tools"])


@pytest.mark.asyncio
async def test_json_response_format_is_forwarded_unchanged() -> None:
    runtime = _DeterministicRuntime()
    captured_body: dict[str, Any] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_body.update(json.loads(request.content))
        return httpx.Response(200, json=_OK_RESPONSE, request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as http_client:
        result = await _adapter(
            http_client,
            runtime,
            base_url="https://json-output.example.test/v1",
        ).chat_completion(
            messages=[{"role": "user", "content": "Return json."}],
            model="deepseek-v4-flash",
            timeout_seconds=120,
            response_format={"type": "json_object"},
        )

    assert result == _OK_RESPONSE
    assert captured_body["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retry_after", "expected_delay"),
    [
        ("2", 2.0),
        (
            format_datetime(datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=3)),
            3.0,
        ),
    ],
    ids=("delta-seconds", "http-date"),
)
async def test_retry_after_seconds_and_http_date_are_honored(
    retry_after: str,
    expected_delay: float,
) -> None:
    """B02-T04/T05: Retry-After controls one deterministic retry."""
    runtime = _DeterministicRuntime()
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": retry_after, "X-Request-ID": "req-retry-after"},
                json={"error": {"code": "rate_limited", "message": _BODY_SECRET}},
                request=request,
            )
        return httpx.Response(200, json=_OK_RESPONSE, request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as http_client:
        result = await _complete(
            _adapter(
                http_client,
                runtime,
                base_url=f"https://retry-{expected_delay}.example.test/v1",
            )
        )

    assert result == _OK_RESPONSE
    assert attempts == 2
    assert runtime.sleeps == [expected_delay]


@pytest.mark.asyncio
async def test_http_500_retries_once_then_succeeds_with_full_jitter() -> None:
    """B02-T06: 500 is retried with the fixed full-jitter formula."""
    runtime = _DeterministicRuntime(random_values=[0.5])
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                500,
                json={"error": {"code": "server_error"}},
                request=request,
            )
        return httpx.Response(200, json=_OK_RESPONSE, request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as http_client:
        result = await _complete(
            _adapter(
                http_client,
                runtime,
                base_url="https://retry-500.example.test/v1",
            )
        )

    assert result == _OK_RESPONSE
    assert attempts == 2
    assert runtime.sleeps == [0.25]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "expected_attempts", "expected_sleeps"),
    [
        ({}, 3, [0.25, 0.5]),
        ({"Retry-After": "121"}, 1, []),
    ],
    ids=("attempt-budget", "elapsed-budget"),
)
async def test_http_503_stops_at_attempt_or_elapsed_budget(
    headers: dict[str, str],
    expected_attempts: int,
    expected_sleeps: list[float],
) -> None:
    """B02-T07: both retry budgets stop before an extra paid request."""
    runtime = _DeterministicRuntime(random_values=[0.5, 0.5])
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            503,
            headers=headers,
            json={"error": {"code": "service_unavailable"}},
            request=request,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as http_client:
        with pytest.raises(LLMHttpError) as caught:
            await _complete(
                _adapter(
                    http_client,
                    runtime,
                    base_url=f"https://budget-{expected_attempts}.example.test/v1",
                )
            )

    error = caught.value
    assert attempts == expected_attempts
    assert runtime.sleeps == expected_sleeps
    assert error.status_code == 503
    assert error.retryable is True
    assert error.attempts == expected_attempts
    assert error.request_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "provider"),
    [
        (400, "openai_compatible"),
        (401, "deepseek"),
        (402, "openai_compatible"),
        (403, "openai_compatible"),
        (422, "openai_compatible"),
    ],
)
async def test_non_retryable_http_status_is_sent_once(
    status_code: int,
    provider: str,
) -> None:
    """B02-T08: caller errors never replay the request body."""
    runtime = _DeterministicRuntime()
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            status_code,
            json={
                "error": {
                    "code": f"upstream_{status_code}",
                    "message": _BODY_SECRET,
                }
            },
            request=request,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as http_client:
        with pytest.raises(LLMHttpError) as caught:
            await _complete(
                _adapter(
                    http_client,
                    runtime,
                    base_url=f"https://status-{status_code}.example.test/v1",
                    provider=provider,
                )
            )

    error = caught.value
    assert attempts == 1
    assert runtime.sleeps == []
    assert error.status_code == status_code
    assert error.provider == provider
    assert error.code == (
        "authentication_failed"
        if status_code in {401, 403}
        else f"upstream_{status_code}"
    )
    assert error.retryable is False
    assert error.attempts == 1
    assert _BODY_SECRET not in repr(vars(error))


class _CountingStream(httpx.AsyncByteStream):
    def __init__(self, wrapped: httpx.AsyncByteStream) -> None:
        self._wrapped = wrapped
        self.chunks_read = 0

    async def __aiter__(self):
        async for chunk in self._wrapped:
            self.chunks_read += 1
            yield chunk

    async def aclose(self) -> None:
        await self._wrapped.aclose()


class _PreWriteThenSuccessTransport(httpx.AsyncBaseTransport):
    def __init__(self, error_type: type[httpx.RequestError]) -> None:
        self.error_type = error_type
        self.attempts = 0
        self.failed_body_chunks: list[int] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.attempts += 1
        stream = _CountingStream(request.stream)
        if self.attempts == 1:
            self.failed_body_chunks.append(stream.chunks_read)
            raise self.error_type("pre-write test failure", request=request)
        body = b"".join([chunk async for chunk in stream])
        assert body
        return httpx.Response(200, json=_OK_RESPONSE, request=request)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_type",
    [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout],
)
async def test_proven_pre_write_failure_is_retried(
    error_type: type[httpx.RequestError],
) -> None:
    """B02-T09: only a zero-consumption failure is safe to replay."""
    runtime = _DeterministicRuntime(random_values=[0.5])
    transport = _PreWriteThenSuccessTransport(error_type)

    async with httpx.AsyncClient(
        transport=transport,
        trust_env=False,
    ) as http_client:
        result = await _complete(
            _adapter(
                http_client,
                runtime,
                base_url=f"https://pre-write-{error_type.__name__}.example.test/v1",
            )
        )

    assert result == _OK_RESPONSE
    assert transport.attempts == 2
    assert transport.failed_body_chunks == [0]
    assert runtime.sleeps == [0.25]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_type",
    [
        httpx.WriteError,
        httpx.WriteTimeout,
        httpx.ReadError,
        httpx.ReadTimeout,
        httpx.RemoteProtocolError,
        httpx.RequestError,
    ],
)
async def test_ambiguous_transport_failure_is_never_replayed(
    error_type: type[httpx.RequestError],
) -> None:
    """B02-T10: ambiguous write/read/protocol failures are interrupted_unknown."""
    runtime = _DeterministicRuntime()
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise error_type("ambiguous transport failure", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as http_client:
        with pytest.raises(LLMHttpError) as caught:
            await _complete(
                _adapter(
                    http_client,
                    runtime,
                    base_url=f"https://ambiguous-{error_type.__name__}.example.test/v1",
                )
            )

    error = caught.value
    assert attempts == 1
    assert runtime.sleeps == []
    assert error.code == "interrupted_unknown"
    assert error.retryable is False
    assert error.attempts == 1
    assert error.interruption_state == "unknown"


@pytest.mark.asyncio
async def test_cancellation_closes_the_wire_connection() -> None:
    """B02-T11: cancelling the task closes the real loopback socket."""
    request_seen = asyncio.Event()
    eof_seen = asyncio.Event()
    attempts = 0

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal attempts
        attempts += 1
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            content_length = 0
            for line in header.decode("latin-1").split("\r\n"):
                if line.lower().startswith("content-length:"):
                    content_length = int(line.split(":", 1)[1].strip())
            if content_length:
                await reader.readexactly(content_length)
            request_seen.set()
            await reader.read()
            eof_seen.set()
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    runtime = _DeterministicRuntime()
    try:
        async with httpx.AsyncClient(trust_env=False) as http_client:
            task = asyncio.create_task(
                _complete(
                    _adapter(
                        http_client,
                        runtime,
                        base_url=f"http://127.0.0.1:{port}/v1",
                    )
                )
            )
            await asyncio.wait_for(request_seen.wait(), timeout=1.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.wait_for(eof_seen.wait(), timeout=1.0)
    finally:
        server.close()
        await server.wait_closed()

    assert attempts == 1
    assert runtime.sleeps == []


class _BlockingSleeper:
    def __init__(self) -> None:
        self.calls: list[float] = []
        self.two_waiters = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, delay: float) -> None:
        self.calls.append(delay)
        if len(self.calls) >= 2:
            self.two_waiters.set()
        await self.release.wait()


@pytest.mark.asyncio
async def test_endpoint_limiter_is_process_shared_and_logs_are_redacted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B02-T04/T12: two clients share one endpoint deadline and safe logs."""
    runtime = _DeterministicRuntime()
    sleeper = _BlockingSleeper()
    first_attempts = 0
    second_attempts = 0
    logical_request_ids: list[str] = []

    async def first_handler(request: httpx.Request) -> httpx.Response:
        nonlocal first_attempts
        first_attempts += 1
        logical_request_ids.append(request.headers["X-Request-ID"])
        return httpx.Response(
            429,
            headers={"Retry-After": "5", "X-Request-ID": "req-shared-limit"},
            json={"error": {"code": "rate_limited", "message": _BODY_SECRET}},
            request=request,
        )

    async def second_handler(request: httpx.Request) -> httpx.Response:
        nonlocal second_attempts
        second_attempts += 1
        return httpx.Response(200, json=_OK_RESPONSE, request=request)

    caplog.set_level(logging.INFO, logger="bridle")
    endpoint = "https://shared-limit.example.test/v1"
    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(first_handler),
            trust_env=False,
        ) as first_http,
        httpx.AsyncClient(
            transport=httpx.MockTransport(second_handler),
            trust_env=False,
        ) as second_http,
    ):
        first_task = asyncio.create_task(
            _complete(_adapter(first_http, runtime, base_url=endpoint, sleeper=sleeper))
        )
        while len(sleeper.calls) < 1:
            await asyncio.sleep(0)
        second_task = asyncio.create_task(
            _complete(_adapter(second_http, runtime, base_url=endpoint, sleeper=sleeper))
        )
        await asyncio.wait_for(sleeper.two_waiters.wait(), timeout=1.0)

        assert first_attempts == 1
        assert second_attempts == 0
        assert sleeper.calls == [5.0, 5.0]

        first_task.cancel()
        second_task.cancel()
        await asyncio.gather(first_task, second_task, return_exceptions=True)

    details = [
        record.detail
        for record in caplog.records
        if isinstance(getattr(record, "detail", None), dict)
    ]
    assert any(
        detail.get("attempt") == 1
        and detail.get("backoff") == 5.0
        and detail.get("status") == 429
        and detail.get("retryable") is True
        and detail.get("request_id") == logical_request_ids[0]
        for detail in details
    )
    assert logical_request_ids[0] != "req-shared-limit"
    serialized = caplog.text + repr(details)
    assert _API_KEY not in serialized
    assert _BODY_SECRET not in serialized
    assert "Authorization" not in serialized


@pytest.mark.asyncio
async def test_insufficient_system_resource_retries_without_changing_json() -> None:
    """B02-T13 transport half: resource exhaustion is finite and metadata-rich."""
    runtime = _DeterministicRuntime(random_values=[0.5, 0.5])
    captured_payloads: list[dict[str, Any]] = []
    captured_request_ids: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads((await request.aread()).decode("utf-8")))
        captured_request_ids.append(request.headers["X-Request-ID"])
        return httpx.Response(
            200,
            headers={"X-Request-ID": "req-resource"},
            json={
                "choices": [{
                    "message": {"role": "assistant", "content": None},
                    "finish_reason": "insufficient_system_resource",
                }],
                "usage": {},
            },
            request=request,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as http_client:
        with pytest.raises(LLMHttpError) as caught:
            await _complete(
                _adapter(
                    http_client,
                    runtime,
                    base_url="https://resource.example.test/v1",
                )
            )

    error = caught.value
    assert len(captured_payloads) == 3
    assert captured_payloads[1:] == [captured_payloads[0], captured_payloads[0]]
    assert runtime.sleeps == [0.25, 0.5]
    assert error.code == "insufficient_system_resource"
    assert error.status_code == 200
    assert error.retryable is True
    assert error.attempts == 3
    assert len(set(captured_request_ids)) == 1
    assert error.request_id == captured_request_ids[0]
    assert error.request_id != "req-resource"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("retry_after_values", "expected_attempts", "expected_shared_delay"),
    [
        (["121"], 1, 121.0),
        (["1", "1", "7"], 3, 7.0),
    ],
    ids=("over-budget-429", "final-attempt-429"),
)
async def test_terminal_429_still_updates_process_shared_endpoint_deadline(
    monkeypatch: pytest.MonkeyPatch,
    retry_after_values: list[str],
    expected_attempts: int,
    expected_shared_delay: float,
) -> None:
    """A terminal 429 must throttle the next logical request to the endpoint."""
    monkeypatch.setattr(openai_client_module, "_ENDPOINT_LIMIT_DEADLINES", {})
    runtime = _DeterministicRuntime()
    first_attempts = 0
    second_attempts = 0
    endpoint = f"https://terminal-429-{expected_attempts}.example.test/v1"

    async def first_handler(request: httpx.Request) -> httpx.Response:
        nonlocal first_attempts
        retry_after = retry_after_values[first_attempts]
        first_attempts += 1
        return httpx.Response(
            429,
            headers={"Retry-After": retry_after},
            json={"error": {"code": "rate_limited"}},
            request=request,
        )

    async def second_handler(request: httpx.Request) -> httpx.Response:
        nonlocal second_attempts
        second_attempts += 1
        return httpx.Response(200, json=_OK_RESPONSE, request=request)

    class EndpointLimitObserved(Exception):
        pass

    observed_delays: list[float] = []

    async def observe_endpoint_limit(delay: float) -> None:
        observed_delays.append(delay)
        raise EndpointLimitObserved

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(first_handler),
            trust_env=False,
        ) as first_http,
        httpx.AsyncClient(
            transport=httpx.MockTransport(second_handler),
            trust_env=False,
        ) as second_http,
    ):
        with pytest.raises(LLMHttpError):
            await _complete(_adapter(first_http, runtime, base_url=endpoint))

        if expected_shared_delay > 120.0:
            with pytest.raises(LLMHttpError):
                await _complete(
                    _adapter(
                        second_http,
                        runtime,
                        base_url=endpoint,
                        sleeper=observe_endpoint_limit,
                    )
                )
        else:
            with pytest.raises(EndpointLimitObserved):
                await _complete(
                    _adapter(
                        second_http,
                        runtime,
                        base_url=endpoint,
                        sleeper=observe_endpoint_limit,
                    )
                )

    assert first_attempts == expected_attempts
    assert second_attempts == 0
    assert observed_delays == (
        [] if expected_shared_delay > 120.0 else [expected_shared_delay]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "retry_after",
    ["Infinity", "1e309"],
    ids=("infinity", "overflow-to-infinity"),
)
async def test_non_finite_retry_after_cannot_permanently_poison_endpoint_deadline(
    monkeypatch: pytest.MonkeyPatch,
    retry_after: str,
) -> None:
    """Invalid Retry-After values must leave a finite, recoverable cooldown."""
    monkeypatch.setattr(openai_client_module, "_ENDPOINT_LIMIT_DEADLINES", {})
    runtime = _DeterministicRuntime(random_values=[0.5])
    endpoint = f"https://non-finite-{retry_after.lower()}.example.test/v1"

    async def limited_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"Retry-After": retry_after},
            json={"error": {"code": "rate_limited"}},
            request=request,
        )

    class FiniteWaitObserved(Exception):
        pass

    initial_waits: list[float] = []

    async def observe_finite_wait(delay: float) -> None:
        initial_waits.append(delay)
        raise FiniteWaitObserved

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(limited_handler),
        trust_env=False,
    ) as limited_http:
        with pytest.raises(FiniteWaitObserved):
            await _complete(
                _adapter(
                    limited_http,
                    runtime,
                    base_url=endpoint,
                    sleeper=observe_finite_wait,
                )
            )

    deadline = openai_client_module._ENDPOINT_LIMIT_DEADLINES[
        openai_client_module._endpoint_key(endpoint)
    ]
    remaining = deadline - runtime.clock()
    assert math.isfinite(deadline)
    assert 0.0 < remaining <= 30.0
    assert initial_waits == [pytest.approx(remaining)]

    followup_attempts = 0
    followup_waits: list[float] = []

    async def followup_handler(request: httpx.Request) -> httpx.Response:
        nonlocal followup_attempts
        followup_attempts += 1
        return httpx.Response(200, json=_OK_RESPONSE, request=request)

    async def advance_finite_wait(delay: float) -> None:
        followup_waits.append(delay)
        runtime.elapsed += delay

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(followup_handler),
        trust_env=False,
    ) as followup_http:
        result = await _complete(
            _adapter(
                followup_http,
                runtime,
                base_url=endpoint,
                sleeper=advance_finite_wait,
            )
        )

    assert result == _OK_RESPONSE
    assert followup_attempts == 1
    assert followup_waits == [pytest.approx(remaining)]


@pytest.mark.asyncio
async def test_http_timeout_uses_configured_logical_request_budget() -> None:
    """The transport must not shorten the caller's configured logical request budget."""
    runtime = _DeterministicRuntime()
    observed_timeouts: list[httpx.Timeout] = []

    class Client:
        async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
            observed_timeouts.append(kwargs["timeout"])
            request = httpx.Request("POST", str(args[0]))
            return httpx.Response(200, json=_OK_RESPONSE, request=request)

    result = await _complete(
        _adapter(
            Client(),  # type: ignore[arg-type]
            runtime,
            base_url="https://remaining-budget.example.test/v1",
        )
    )

    assert result == _OK_RESPONSE
    assert len(observed_timeouts) == 1
    assert observed_timeouts[0].connect == pytest.approx(120.0)
    assert observed_timeouts[0].read == pytest.approx(120.0)


@pytest.mark.asyncio
async def test_elapsed_budget_is_rechecked_before_retry_post() -> None:
    """Scheduler overshoot must not permit a paid retry after budget expiry."""
    runtime = _DeterministicRuntime(random_values=[0.5])
    attempts = 0

    class Client:
        async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            request = httpx.Request("POST", str(args[0]))
            if attempts == 1:
                runtime.elapsed = 119.5
                raise httpx.ConnectError(
                    "pre-write failure near elapsed budget",
                    request=request,
                )
            return httpx.Response(200, json=_OK_RESPONSE, request=request)

    async def oversleep(delay: float) -> None:
        runtime.sleeps.append(delay)
        runtime.elapsed += delay + 1.0

    with pytest.raises(LLMHttpError) as caught:
        await _complete(
            _adapter(
                Client(),  # type: ignore[arg-type]
                runtime,
                base_url="https://elapsed-budget-recheck.example.test/v1",
                sleeper=oversleep,
            )
        )

    assert attempts == 1
    assert runtime.sleeps == [0.25]
    assert caught.value.attempts == 1


@pytest.mark.asyncio
async def test_sensitive_upstream_metadata_is_not_exposed_or_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Upstream metadata is untrusted even when it matches the token regex."""
    runtime = _DeterministicRuntime()

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            headers={"X-Request-ID": _API_KEY},
            json={"error": {"code": _API_KEY, "message": _BODY_SECRET}},
            request=request,
        )

    caplog.set_level(logging.INFO, logger="bridle")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as http_client:
        with pytest.raises(UpstreamProviderError) as caught:
            await _complete(
                _adapter(
                    http_client,
                    runtime,
                    base_url="https://sensitive-metadata.example.test/v1",
                )
            )

    details = [
        record.detail
        for record in caplog.records
        if isinstance(getattr(record, "detail", None), dict)
    ]
    serialized = caplog.text + repr(details) + repr(vars(caught.value))
    assert _API_KEY not in serialized
    assert _BODY_SECRET not in serialized
    assert caught.value.upstream_code != _API_KEY
    assert caught.value.request_id != _API_KEY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "choices",
    [
        "not-a-list",
        ["not-an-object"],
    ],
    ids=("choices-not-list", "choice-not-object"),
)
async def test_malformed_success_envelope_becomes_safe_provider_error(
    choices: Any,
) -> None:
    """Malformed 2xx envelopes must not leak AttributeError past the adapter."""
    runtime = _DeterministicRuntime()

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": choices},
            request=request,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        trust_env=False,
    ) as http_client:
        with pytest.raises(UpstreamProviderError) as caught:
            await _complete(
                _adapter(
                    http_client,
                    runtime,
                    base_url=f"https://malformed-{type(choices).__name__}.example.test/v1",
                )
            )

    error = caught.value
    assert error.code == "upstream_provider_invalid_response"
    assert error.upstream_status == 200
    assert error.retryable is False
    assert error.attempts == 1
    assert error.interruption_state == "response_received"
