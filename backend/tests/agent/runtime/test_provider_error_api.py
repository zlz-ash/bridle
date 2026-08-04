"""Contracts for safe provider-domain errors in durable Turn state."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bridle.features.project_map.store import ProjectPlanStore
from tests.helpers.gateway import gateway_for_client, submit_turn_and_wait


async def _open_ready_session(client: Any, root: Path) -> dict[str, Any]:
    root.mkdir(parents=True)
    opened = await client.post("/api/v1/projects/open", json={"path": str(root)})
    assert opened.status_code == 200, opened.text
    project = opened.json()
    store = ProjectPlanStore(root, project_id=project["id"])
    store.rescan()
    store.run_semantic_scan()
    assert store.readiness()["scan_status"] == "ready"
    created = await client.post(
        "/api/v1/sessions",
        json={"project_id": project["id"], "title": "Provider error contract"},
    )
    assert created.status_code == 201, created.text
    return created.json()


_ERROR_CASES = [
    pytest.param(
        {
            "code": "upstream_provider_authentication_failed",
            "message": "Agent provider authentication failed",
            "http_status": 502,
            "upstream_status": 401,
            "upstream_code": "authentication_failed",
            "retryable": False,
            "attempts": 1,
            "interruption_state": "not_interrupted",
        },
        id="authentication-502",
    ),
    pytest.param(
        {
            "code": "upstream_provider_unavailable",
            "message": "Agent provider is temporarily unavailable",
            "http_status": 503,
            "upstream_status": 503,
            "upstream_code": "server_error",
            "retryable": True,
            "attempts": 3,
            "interruption_state": "not_interrupted",
        },
        id="server-exhausted-503",
    ),
    pytest.param(
        {
            "code": "upstream_provider_resource_exhausted",
            "message": "Agent provider resources are temporarily unavailable",
            "http_status": 503,
            "upstream_status": 200,
            "upstream_code": "insufficient_system_resource",
            "retryable": True,
            "attempts": 3,
            "interruption_state": "not_interrupted",
        },
        id="resource-exhausted-503",
    ),
    pytest.param(
        {
            "code": "upstream_provider_timeout",
            "message": "Agent provider request timed out",
            "http_status": 504,
            "upstream_status": 408,
            "upstream_code": "timeout",
            "retryable": True,
            "attempts": 3,
            "interruption_state": "not_interrupted",
        },
        id="timeout-504",
    ),
    pytest.param(
        {
            "code": "upstream_provider_invalid_response",
            "message": "Agent provider returned an invalid response",
            "http_status": 502,
            "upstream_status": 200,
            "upstream_code": "invalid_agent_proposal",
            "retryable": False,
            "attempts": 1,
            "interruption_state": "not_interrupted",
        },
        id="invalid-schema-502",
    ),
    pytest.param(
        {
            "code": "interrupted_unknown",
            "message": "Agent provider request result is unknown",
            "http_status": 502,
            "upstream_status": None,
            "upstream_code": "interrupted_unknown",
            "retryable": False,
            "attempts": 1,
            "interruption_state": "unknown",
        },
        id="interrupted-unknown-502",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _ERROR_CASES)
async def test_turn_persists_provider_error_as_safe_terminal_contract(
    client: Any,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: dict[str, Any],
) -> None:
    from bridle.agent.providers.errors import UpstreamProviderError

    session = await _open_ready_session(
        client,
        test_workspace / f"provider-error-{case['code']}",
    )
    request_id = f"request-{case['code']}"
    sensitive_body = "upstream-body sk-live-secret Authorization: Bearer private"
    upstream_error = UpstreamProviderError(
        code=case["code"],
        provider="deepseek",
        upstream_status=case["upstream_status"],
        upstream_code=case["upstream_code"],
        retryable=case["retryable"],
        attempts=case["attempts"],
        request_id=request_id,
        interruption_state=case["interruption_state"],
    )
    upstream_error.args = (sensitive_body,)

    class _FailingProvider:
        name = "deepseek"

        async def generate(self, _context: Any) -> None:
            raise upstream_error

    monkeypatch.setattr(
        gateway_for_client(client)._provider_factory,
        "create",
        lambda *_args, **_kwargs: _FailingProvider(),
    )

    response = await submit_turn_and_wait(
        client,
        session["id"],
        json={"content": "exercise provider error translation"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["provider_request_state"] == "finished"
    assert body["error_code"] == case["code"]
    assert body["error_summary"] == "Turn execution failed"
    assert body["retryable"] is case["retryable"]
    assert body["result_message_id"] is None
    assert sensitive_body not in response.text
    assert "sk-live-secret" not in response.text
    assert "Authorization" not in response.text
