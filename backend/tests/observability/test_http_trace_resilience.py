from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from bridle.observability.context import (
    active_observability_facade_scope,
    obs_context_scope,
)
from tests.helpers.app_factory import create_test_app


class _TraceSpy:
    def __init__(self, *, fail_end: bool = False) -> None:
        self.fail_end = fail_end
        self.ends: list[dict[str, object]] = []

    def end(self, **metadata: object) -> None:
        self.ends.append(metadata)
        if self.fail_end:
            raise RuntimeError("http_trace_end_failure_sentinel")


class _HttpObservabilitySpy:
    def __init__(
        self,
        *,
        fail_start: bool = False,
        fail_end: bool = False,
    ) -> None:
        self.fail_start = fail_start
        self.trace = _TraceSpy(fail_end=fail_end)
        self.starts = 0

    @contextmanager
    def bind_context(self, context):
        with obs_context_scope(context), active_observability_facade_scope(self):
            yield

    def start_trace(self, _name: str, **_metadata: object) -> _TraceSpy:
        self.starts += 1
        if self.fail_start:
            raise RuntimeError("http_trace_start_failure_sentinel")
        return self.trace


class _BusinessFailure(RuntimeError):
    pass


async def _app_with_spy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    spy: _HttpObservabilitySpy,
):
    app = await create_test_app(
        monkeypatch,
        tmp_path,
        initialize_database=True,
    )
    app.state.observability = spy
    return app


@pytest.mark.asyncio
async def test_http_trace_start_failure_does_not_block_response(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    spy = _HttpObservabilitySpy(fail_start=True)
    app = await _app_with_spy(monkeypatch, tmp_path / "trace-start", spy)

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/test-only/missing")

    assert response.status_code == 404
    assert spy.starts == 1
    assert spy.trace.ends == []


@pytest.mark.asyncio
async def test_http_trace_end_failure_does_not_discard_response(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    spy = _HttpObservabilitySpy(fail_end=True)
    app = await _app_with_spy(monkeypatch, tmp_path / "trace-end-response", spy)

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/test-only/missing")

    assert response.status_code == 404
    assert spy.trace.ends == [{"status": "completed"}]


@pytest.mark.asyncio
async def test_http_trace_end_failure_does_not_replace_business_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    spy = _HttpObservabilitySpy(fail_end=True)
    app = await _app_with_spy(monkeypatch, tmp_path / "trace-end-error", spy)

    @app.post("/test-only/business-error")
    async def business_error() -> None:
        raise _BusinessFailure("http_business_failure_sentinel")

    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            with pytest.raises(_BusinessFailure, match="http_business_failure_sentinel"):
                await client.post("/test-only/business-error")

    assert spy.trace.ends == [
        {"status": "failed", "error_code": "_BusinessFailure"},
    ]
