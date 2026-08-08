"""Offline contracts for the B08 process-wide live API token budget."""
from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tests.live import test_controlled_real_api_chain as live


class _MemoryHttpClient:
    def __init__(self, payloads: list[Any]) -> None:
        self._payloads = list(payloads)
        self.sent_bodies: list[dict[str, Any]] = []

    async def post(
        self,
        url: str,
        *,
        content: bytes,
        headers: dict[str, str],
        timeout: httpx.Timeout,
    ) -> httpx.Response:
        del url, headers, timeout
        self.sent_bodies.append(json.loads(content.decode("utf-8")))
        if not self._payloads:
            raise AssertionError("unexpected in-memory network call")
        return httpx.Response(
            200,
            json=self._payloads.pop(0),
            headers={"x-request-id": f"req-{len(self.sent_bodies)}"},
        )


def _ledger(*, output: int = 10, total: int = 20) -> live._LiveRunLedger:
    return live._LiveRunLedger(
        max_provider_calls=5,
        max_output_tokens=output,
        max_total_tokens=total,
    )


async def _post(client: live._BudgetedHttpClient) -> httpx.Response:
    return await client.post(
        "https://api.deepseek.com/v1/chat/completions",
        content=json.dumps({"model": "deepseek-v4-flash", "max_tokens": 999}).encode(),
        headers={"authorization": "redacted"},
        timeout=httpx.Timeout(1.0),
    )


@pytest.mark.asyncio
async def test_two_clients_share_budget_and_reduce_second_max_tokens() -> None:
    ledger = _ledger(output=10, total=12)
    first_transport = _MemoryHttpClient(
        [{"usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}}]
    )
    second_transport = _MemoryHttpClient(
        [{"usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}}]
    )

    await _post(live._BudgetedHttpClient(first_transport, ledger=ledger))
    await _post(live._BudgetedHttpClient(second_transport, ledger=ledger))

    assert first_transport.sent_bodies[0]["max_tokens"] == 10
    assert second_transport.sent_bodies[0]["max_tokens"] == 5
    assert ledger.provider_calls == 2
    assert ledger.prompt_tokens == 4
    assert ledger.completion_tokens == 6
    assert ledger.total_tokens == 10


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"usage": None},
        {"usage": []},
        {"usage": {"completion_tokens": 1, "total_tokens": 1}},
        {"usage": {"prompt_tokens": 1, "total_tokens": 1}},
        {"usage": {"prompt_tokens": 1, "completion_tokens": 1}},
        {"usage": {"prompt_tokens": True, "completion_tokens": 1, "total_tokens": 2}},
        {"usage": {"prompt_tokens": 1.0, "completion_tokens": 1, "total_tokens": 2}},
        {"usage": {"prompt_tokens": -1, "completion_tokens": 1, "total_tokens": 0}},
        {"usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 3}},
    ],
)
@pytest.mark.asyncio
async def test_success_response_requires_complete_exact_usage(payload: Any) -> None:
    transport = _MemoryHttpClient([payload])

    with pytest.raises(RuntimeError, match="^b08_live_provider_usage_invalid$"):
        await _post(live._BudgetedHttpClient(transport, ledger=_ledger()))

    assert len(transport.sent_bodies) == 1


@pytest.mark.parametrize(
    ("ledger", "usage", "error_code"),
    [
        (
            _ledger(output=3, total=20),
            {"prompt_tokens": 1, "completion_tokens": 3, "total_tokens": 4},
            "b08_live_output_token_budget_exhausted",
        ),
        (
            _ledger(output=20, total=4),
            {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
            "b08_live_total_token_budget_exhausted",
        ),
    ],
)
@pytest.mark.asyncio
async def test_exhausted_budget_rejects_next_call_before_transport(
    ledger: live._LiveRunLedger,
    usage: dict[str, int],
    error_code: str,
) -> None:
    transport = _MemoryHttpClient([{"usage": usage}])
    client = live._BudgetedHttpClient(transport, ledger=ledger)
    await _post(client)

    with pytest.raises(RuntimeError, match=f"^{error_code}$"):
        await _post(client)

    assert len(transport.sent_bodies) == 1


@pytest.mark.parametrize(
    ("ledger", "usage", "error_code"),
    [
        (
            _ledger(output=5, total=50),
            {"prompt_tokens": 1, "completion_tokens": 6, "total_tokens": 7},
            "b08_live_output_token_budget_exhausted",
        ),
        (
            _ledger(output=50, total=5),
            {"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6},
            "b08_live_total_token_budget_exhausted",
        ),
    ],
)
@pytest.mark.asyncio
async def test_provider_budget_violation_is_counted_and_blocks_retry(
    ledger: live._LiveRunLedger,
    usage: dict[str, int],
    error_code: str,
) -> None:
    transport = _MemoryHttpClient([{"usage": usage}])
    client = live._BudgetedHttpClient(transport, ledger=ledger)

    with pytest.raises(RuntimeError, match=f"^{error_code}$"):
        await _post(client)
    assert ledger.prompt_tokens == usage["prompt_tokens"]
    assert ledger.completion_tokens == usage["completion_tokens"]

    with pytest.raises(RuntimeError, match=f"^{error_code}$"):
        await _post(client)
    assert len(transport.sent_bodies) == 1
