"""Contracts for the incremental per-session short-term memory window."""
from __future__ import annotations

import asyncio
import copy

import pytest

from bridle.agent.memory.short_term_memory import _COMPACTED_PREFIX, ShortTermMemory
from tests.helpers.providers import FakeAgentProvider


class TestIncrementalConversationOptimizer:
    @pytest.mark.asyncio
    async def test_memory_optimizer_threshold_fallbacks_and_bounded_summary(self) -> None:
        threshold_calls: list[tuple[str, list[dict]]] = []

        async def threshold_optimizer(summary: str, evicted: list[dict]) -> str:
            threshold_calls.append((summary, evicted))
            return "optimized"

        below = ShortTermMemory(budget=5, recent_window=1, optimizer=threshold_optimizer)
        below_window = await below.append([{"role": "user", "content": "1234"}])
        assert below_window[-1]["content"] == "1234"
        assert threshold_calls == []

        equal = ShortTermMemory(budget=5, recent_window=1, optimizer=threshold_optimizer)
        equal_window = await equal.append(
            [
                {"id": "equal-old", "role": "user", "content": "1234"},
                {"id": "equal-current", "role": "assistant", "content": "5"},
            ]
        )
        assert [item["content"] for item in equal_window] == ["1234", "5"]
        assert threshold_calls == []

        above = ShortTermMemory(budget=5, recent_window=1, optimizer=threshold_optimizer)
        above_window = await above.append(
            [
                {"id": "above-old", "role": "user", "content": "12345"},
                {"id": "above-current", "role": "assistant", "content": "6"},
            ]
        )
        assert threshold_calls == [
            ("", [{"id": "above-old", "role": "user", "content": "12345"}])
        ]
        assert above_window[-1] == {
            "id": "above-current",
            "role": "assistant",
            "content": "6",
        }

        prior_summaries: list[str] = []

        async def growing_optimizer(summary: str, evicted: list[dict]) -> str:
            prior_summaries.append(summary)
            return f"{summary}|optimized|" + "x" * 80

        bounded = ShortTermMemory(
            budget=12,
            recent_window=1,
            optimizer=growing_optimizer,
        )
        last_content = ""
        bounded_window: list[dict] = []
        for index in range(6):
            last_content = f"recent-{index}-" + "r" * 20
            bounded_window = await bounded.append(
                [{"id": f"m-{index}", "role": "user", "content": last_content}]
            )

        async def raises(_: str, __: list[dict]) -> str:
            raise RuntimeError("optimizer unavailable")

        async def returns_empty(_: str, __: list[dict]) -> str:
            return ""

        async def times_out(_: str, __: list[dict]) -> str:
            await asyncio.sleep(0.02)
            return "late"

        fallback_summaries: list[str] = []
        for failed_optimizer, timeout in (
            (raises, 0.05),
            (returns_empty, 0.05),
            (times_out, 0.001),
            (FakeAgentProvider().optimize_memory, 0.05),
        ):
            fallback = ShortTermMemory(
                budget=12,
                recent_window=1,
                optimizer=failed_optimizer,
                optimizer_timeout_seconds=timeout,
            )
            fallback_window = await fallback.append(
                [
                    {"id": "old", "role": "user", "content": "old-" + "z" * 40},
                    {"id": "recent", "role": "assistant", "content": "recent verbatim"},
                ]
            )
            fallback_summaries.append(fallback.summary)
            assert fallback_window[-1]["content"] == "recent verbatim"

        assert prior_summaries
        assert all(len(summary) <= bounded.budget for summary in prior_summaries)
        assert len(bounded.summary) <= bounded.budget
        assert bounded_window[0]["content"] == _COMPACTED_PREFIX + bounded.summary
        assert bounded_window[-1]["content"] == last_content
        assert all(len(summary) <= 12 for summary in fallback_summaries)

    @pytest.mark.asyncio
    async def test_optimizer_runs_incrementally_above_watermark_and_falls_back(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        calls: list[tuple[str, list[dict]]] = []

        async def optimizer(summary: str, evicted: list[dict]) -> str:
            calls.append((summary, evicted))
            return "optimized history"

        memory = ShortTermMemory(
            budget=20,
            recent_window=2,
            optimizer=optimizer,
            optimizer_timeout_seconds=0.05,
        )
        first = await memory.append([{"role": "user", "content": "first"}])
        assert first == [{"role": "user", "content": "first"}]
        assert calls == []

        result = await memory.append(
            [
                {"role": "assistant", "content": "x" * 30},
                {"role": "user", "content": "current"},
            ]
        )
        assert calls == [("", [{"role": "user", "content": "first"}])]
        assert result[0] == {
            "role": "system",
            "content": _COMPACTED_PREFIX + "optimized history",
        }
        assert result[-1] == {"role": "user", "content": "current"}

        calls.clear()
        await memory.append(
            [
                {"role": "assistant", "content": "y" * 30},
                {"role": "user", "content": "next-current"},
            ]
        )
        assert calls == [
            (
                "optimized history",
                [
                    {"role": "assistant", "content": "x" * 30},
                    {"role": "user", "content": "current"},
                ],
            )
        ]

        async def raises(_: str, __: list[dict]) -> str:
            raise RuntimeError("optimizer unavailable")

        async def returns_empty(_: str, __: list[dict]) -> str:
            return ""

        async def times_out(_: str, __: list[dict]) -> str:
            await asyncio.sleep(0.02)
            return "late"

        for failed_optimizer, timeout in (
            (raises, 0.05),
            (returns_empty, 0.05),
            (times_out, 0.001),
        ):
            fallback = ShortTermMemory(
                budget=10,
                recent_window=1,
                optimizer=failed_optimizer,
                optimizer_timeout_seconds=timeout,
            )
            fallback_result = await fallback.append(
                [
                    {"role": "user", "content": "old message"},
                    {"role": "assistant", "content": "recent message"},
                ]
            )
            assert fallback_result[0]["content"].startswith(_COMPACTED_PREFIX)
            bounded_summary = fallback_result[0]["content"][len(_COMPACTED_PREFIX):]
            assert bounded_summary == "ld message"
            assert len(bounded_summary) <= fallback.budget
            assert fallback_result[-1]["content"] == "recent message"

        fallback_events = [
            record
            for record in caplog.records
            if getattr(record, "action", None) == "short_term_memory_optimizer_fallback"
        ]
        assert len(fallback_events) == 3

    @pytest.mark.asyncio
    async def test_under_watermark_does_not_optimize(self) -> None:
        calls = 0

        async def optimizer(_: str, __: list[dict]) -> str:
            nonlocal calls
            calls += 1
            return "unexpected"

        memory = ShortTermMemory(budget=100, recent_window=2, optimizer=optimizer)
        result = await memory.append([{"id": "m1", "role": "user", "content": "hello"}])

        assert result == [{"id": "m1", "role": "user", "content": "hello"}]
        assert calls == 0

    @pytest.mark.asyncio
    async def test_restore_uses_summary_and_only_post_anchor_messages(self) -> None:
        memory = ShortTermMemory(budget=100, recent_window=2)
        memory.restore(
            summary="persisted summary",
            messages=[{"id": "m2", "role": "assistant", "content": "retained"}],
            anchor_message_id="m1",
        )

        result = await memory.append([{"id": "m3", "role": "user", "content": "current"}])

        assert memory.anchor_message_id == "m1"
        assert result == [
            {"role": "system", "content": _COMPACTED_PREFIX + "persisted summary"},
            {"id": "m2", "role": "assistant", "content": "retained"},
            {"id": "m3", "role": "user", "content": "current"},
        ]


@pytest.mark.asyncio
async def test_token_budget_compacts_only_complete_old_turns() -> None:
    optimized: list[list[dict]] = []
    counted: list[list[dict]] = []

    async def optimizer(_: str, evicted: list[dict]) -> str:
        optimized.append(copy.deepcopy(evicted))
        return "old turn summary"

    def token_counter(messages: list[dict]) -> int:
        counted.append(copy.deepcopy(messages))
        return len(messages) * 10

    memory = ShortTermMemory(
        budget=45,
        recent_window=1,
        optimizer=optimizer,
        token_counter=token_counter,
    )
    memory.restore(
        summary="",
        messages=[
            {"id": "old-1-user", "role": "user", "content": "first"},
            {"id": "old-1-assistant", "role": "assistant", "content": "reply"},
            {"id": "old-2-user", "role": "user", "content": "second"},
            {"id": "old-2-assistant", "role": "assistant", "content": "reply"},
        ],
        anchor_message_id=None,
    )
    current = {"id": "current-user", "role": "user", "content": "verbatim current"}

    window = await memory.append([current])

    assert optimized == [[
        {"id": "old-1-user", "role": "user", "content": "first"},
        {"id": "old-1-assistant", "role": "assistant", "content": "reply"},
    ]]
    assert [item.get("id") for item in window if item.get("id")] == [
        "old-2-user", "old-2-assistant", "current-user",
    ]
    assert window[-1] == current
    assert len(counted) >= 2


def test_official_deepseek_tokenizer_counts_chat_template_offline() -> None:
    from bridle.agent.memory.deepseek_tokenizer import (
        TOKENIZER_CONFIG_SHA256,
        TOKENIZER_JSON_SHA256,
        DeepSeekRequestTokenizer,
        DeepSeekTokenizerError,
    )

    assert TOKENIZER_JSON_SHA256 == (
        "ecb6f9fc369894346f0511f4074ca75cee5cd5f3b06d02f1ba35fcd39f8e121d"
    )
    assert TOKENIZER_CONFIG_SHA256 == (
        "144a6d92b6012baeb4f2ac41d48ed3458e758f977a0fb5caf75ff07698fc844c"
    )
    messages = [
        {"role": "system", "content": "You are Bridle."},
        {"role": "user", "content": "Read one file."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call-1",
                "type": "function",
                "function": {"name": "read_file", "arguments": "{\"path\":\"a.py\"}"},
            }],
        },
        {
            "role": "tool",
            "tool_call_id": "call-1",
            "content": "{\"content\":\"x = 1\"}",
        },
    ]
    tools = [{
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    }]
    tokenizer = DeepSeekRequestTokenizer(model="deepseek-chat")

    token_ids = tokenizer.encode_request(messages=messages, tools=tools)
    without_tools = tokenizer.encode_request(messages=messages, tools=[])
    without_tool_result = tokenizer.encode_request(messages=messages[:-1], tools=tools)

    assert (
        len(token_ids),
        len(without_tools),
        len(without_tool_result),
    ) == (93, 44, 82)
    assert token_ids != without_tools
    assert token_ids != without_tool_result
    persisted_messages = [
        {"role": "user", "content": "first request", "tool_calls": None},
        {"role": "assistant", "content": "first reply", "tool_calls": None},
        {"role": "user", "content": "second request", "tool_calls": None},
    ]
    assert tokenizer.count_messages(persisted_messages) > 0
    with pytest.raises(DeepSeekTokenizerError, match="tokenizer_model_unsupported"):
        DeepSeekRequestTokenizer(model="unknown-model")
