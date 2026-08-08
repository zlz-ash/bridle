from __future__ import annotations

import asyncio

import pytest

from bridle.observability.context import (
    bind_log_context,
    cleared_log_context_scope,
    current_log_context,
    log_context_scope,
    reset_log_context,
)


def test_log_context_scope_restores_nested_context() -> None:
    bind_log_context(session_id="outer-session")
    try:
        with log_context_scope(app_instance_id="app-outer", trace_id="trace-outer"):
            assert current_log_context() == {
                "app_instance_id": "app-outer",
                "trace_id": "trace-outer",
                "session_id": "outer-session",
            }

            with log_context_scope(app_instance_id="app-inner", trace_id="trace-inner"):
                assert current_log_context() == {
                    "app_instance_id": "app-inner",
                    "trace_id": "trace-inner",
                    "session_id": "outer-session",
                }

            assert current_log_context() == {
                "app_instance_id": "app-outer",
                "trace_id": "trace-outer",
                "session_id": "outer-session",
            }

        assert current_log_context() == {"session_id": "outer-session"}
    finally:
        reset_log_context()


def test_log_context_scope_restores_context_after_exception() -> None:
    bind_log_context(session_id="outer-session")
    try:
        with pytest.raises(RuntimeError, match="scope failed"), log_context_scope(
            app_instance_id="app-failing",
        ):
            raise RuntimeError("scope failed")

        assert current_log_context() == {"session_id": "outer-session"}
    finally:
        reset_log_context()


def test_cleared_log_context_scope_restores_context_after_exit() -> None:
    bind_log_context(app_instance_id="app-owner", session_id="session-owner")
    try:
        with cleared_log_context_scope():
            assert current_log_context() == {}

        assert current_log_context() == {
            "app_instance_id": "app-owner",
            "session_id": "session-owner",
        }
    finally:
        reset_log_context()


@pytest.mark.asyncio
async def test_log_context_scope_isolates_concurrent_tasks() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    seen: dict[str, dict[str, object]] = {}

    async def _worker(app_instance_id: str) -> None:
        with log_context_scope(
            app_instance_id=app_instance_id,
            trace_id=f"trace-{app_instance_id}",
        ):
            if app_instance_id == "app-a":
                entered.set()
                await release.wait()
            else:
                await entered.wait()
                seen[app_instance_id] = current_log_context()
                release.set()
            seen[app_instance_id] = current_log_context()

    await asyncio.gather(_worker("app-a"), _worker("app-b"))

    assert seen == {
        "app-a": {
            "app_instance_id": "app-a",
            "trace_id": "trace-app-a",
        },
        "app-b": {
            "app_instance_id": "app-b",
            "trace_id": "trace-app-b",
        },
    }
    assert current_log_context() == {}
