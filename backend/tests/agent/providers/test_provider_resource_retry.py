"""RED provider contract for insufficient_system_resource responses."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest

import bridle.agent.providers.deepseek_agent_provider as deepseek_module
from bridle.agent.providers.deepseek_agent_provider import DeepSeekAgentProvider
from tests.agent.providers.test_deepseek_agent_provider import _ctx, _registry


@pytest.mark.asyncio
async def test_resource_exhaustion_never_appends_schema_repair(
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B02-T13 provider half: retries preserve messages and emit no repair event."""
    captured_messages: list[list[dict]] = []
    events: list[tuple[str, str, dict]] = []

    class Client:
        async def chat_completion(self, **kwargs):
            captured_messages.append(copy.deepcopy(kwargs["messages"]))
            if len(captured_messages) > 3:
                raise AssertionError("resource retry exceeded the three-attempt budget")
            return {
                "choices": [{
                    "message": {"role": "assistant", "content": None},
                    "finish_reason": "insufficient_system_resource",
                }],
                "usage": {},
            }

    monkeypatch.setattr(
        deepseek_module,
        "log_event",
        lambda action, status, **kwargs: events.append((action, status, kwargs)),
    )
    provider = DeepSeekAgentProvider(
        client=Client(),
        model="deepseek-v4-flash",
        registry=_registry(test_workspace),
    )

    with pytest.raises(Exception) as caught:
        await provider.generate(_ctx(test_workspace))

    error = caught.value
    assert type(error).__name__ == "UpstreamProviderError"
    assert len(captured_messages) == 3
    assert captured_messages[1:] == [captured_messages[0], captured_messages[0]]
    assert error.code == "insufficient_system_resource"
    assert error.upstream_status == 200
    assert error.retryable is True
    assert error.attempts == 3
    assert error.request_id
    assert not any(
        action == "deepseek_terminal_repair_requested"
        for action, _status, _kwargs in events
    )
