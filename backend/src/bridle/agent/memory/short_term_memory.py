"""Short-term memory sliding window with threshold-based compression."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from bridle.logging.jsonl import log_event

_COMPACTED_ROLE = "system"
_COMPACTED_PREFIX = "[compacted] "


class ShortTermMemory:
    def __init__(
        self,
        *,
        budget: int = 4000,
        recent_window: int = 4,
        optimizer: Callable[[str, list[dict[str, Any]]], Awaitable[str]] | None = None,
        token_counter: Callable[[list[dict[str, Any]]], int] | None = None,
        optimizer_timeout_seconds: float = 5.0,
        run_id: str | None = None,
        node_id: str | None = None,
    ) -> None:
        self.budget = budget
        self.recent_window = recent_window
        self._optimizer = optimizer
        self._token_counter = token_counter
        self._optimizer_timeout_seconds = optimizer_timeout_seconds
        self._summary = ""
        self._messages: list[dict[str, Any]] = []
        self._anchor_message_id: str | None = None
        self._run_id = run_id
        self._node_id = node_id

    @property
    def summary(self) -> str:
        return self._summary

    @property
    def anchor_message_id(self) -> str | None:
        return self._anchor_message_id

    def restore(
        self,
        *,
        summary: str,
        messages: list[dict[str, Any]],
        anchor_message_id: str | None,
    ) -> None:
        """Restore a persisted summary plus only the messages after its anchor."""
        self._summary = self._bound_summary(summary)
        self._messages = [dict(message) for message in messages]
        self._anchor_message_id = anchor_message_id

    async def append(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Append only new messages and compact the evicted delta above the watermark."""
        if self._token_counter is not None:
            return await self._append_token_aware(messages)

        candidate_messages = [
            *self._messages,
            *(dict(message) for message in messages),
        ]
        if self._estimate_size(candidate_messages) <= self.budget:
            self._messages = candidate_messages
            return self._render_window()

        evicted_count = max(len(candidate_messages) - self.recent_window, 0)
        if evicted_count == 0:
            self._messages = candidate_messages
            return self._render_window()

        evicted = candidate_messages[:evicted_count]
        retained = candidate_messages[evicted_count:]
        optimized = await self._optimize_evicted(evicted)
        bounded_summary = self._bound_summary(optimized)
        anchor = evicted[-1].get("id")

        self._messages = retained
        self._summary = bounded_summary
        if anchor:
            self._anchor_message_id = str(anchor)

        log_event(
            "short_term_memory_window_optimized",
            "completed",
            run_id=self._run_id,
            node_id=self._node_id,
            detail={
                "evicted_count": len(evicted),
                "retained_count": len(self._messages),
                "used_optimizer": self._optimizer is not None,
            },
        )
        return self._render_window()

    async def _append_token_aware(
        self,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Compact only closed historical turns while preserving new input verbatim."""
        retained = [*self._messages, *(dict(message) for message in messages)]
        protected_start = len(self._messages)
        if self._estimate_token_window(retained) <= self.budget:
            self._messages = retained
            return self._render_window()

        evicted_turns = 0
        evicted_messages = 0
        while self._estimate_token_window(retained) > self.budget:
            turn_length = self._first_evictable_turn_length(
                retained,
                protected_start=protected_start,
            )
            if turn_length == 0:
                self._messages = retained
                log_event(
                    "short_term_memory_budget_exceeded",
                    "blocked",
                    run_id=self._run_id,
                    node_id=self._node_id,
                    detail={
                        "budget": self.budget,
                        "budget_unit": "token",
                        "retained_count": len(retained),
                        "protected_count": len(messages),
                    },
                )
                return self._render_window()

            evicted = retained[:turn_length]
            retained = retained[turn_length:]
            protected_start -= turn_length
            optimized = await self._optimize_evicted(evicted)
            self._summary = self._bound_summary(optimized)
            anchor = evicted[-1].get("id")
            if anchor:
                self._anchor_message_id = str(anchor)
            evicted_turns += 1
            evicted_messages += len(evicted)

        self._messages = retained
        log_event(
            "short_term_memory_window_optimized",
            "completed",
            run_id=self._run_id,
            node_id=self._node_id,
            detail={
                "budget_unit": "token",
                "evicted_count": evicted_messages,
                "evicted_turn_count": evicted_turns,
                "retained_count": len(self._messages),
                "used_optimizer": self._optimizer is not None,
            },
        )
        return self._render_window()

    @staticmethod
    def _first_evictable_turn_length(
        messages: list[dict[str, Any]],
        *,
        protected_start: int,
    ) -> int:
        if protected_start <= 0:
            return 0
        first_user = next(
            (
                index
                for index, message in enumerate(messages[:protected_start])
                if message.get("role") == "user"
            ),
            None,
        )
        if first_user is None:
            return protected_start
        if first_user > 0:
            return first_user

        next_user = next(
            (
                index
                for index, message in enumerate(messages[1:protected_start], start=1)
                if message.get("role") == "user"
            ),
            protected_start,
        )
        turn = messages[:next_user]
        if next_user < protected_start or any(
            message.get("role") in {"assistant", "tool"}
            for message in turn
        ):
            return next_user
        return 0

    async def _optimize_evicted(self, evicted: list[dict[str, Any]]) -> str:
        if self._optimizer is not None:
            try:
                optimized = await asyncio.wait_for(
                    self._optimizer(self._summary, evicted),
                    timeout=self._optimizer_timeout_seconds,
                )
                if optimized.strip():
                    return optimized.strip()
                failure = "empty_result"
            except TimeoutError:
                failure = "timeout"
            except Exception as exc:  # noqa: BLE001 - optimizer failures must fall back
                failure = type(exc).__name__

            log_event(
                "short_term_memory_optimizer_fallback",
                "completed",
                run_id=self._run_id,
                node_id=self._node_id,
                detail={"reason": failure, "evicted_count": len(evicted)},
            )

        parts: list[str] = []
        if self._summary:
            parts.append(self._summary)
        for message in evicted:
            content = str(message.get("content", "")).strip()
            if content:
                parts.append(f"{message.get('role', 'unknown')}: {content[:240]}")
        return " | ".join(part for part in parts if part)

    def _bound_summary(self, summary: str) -> str:
        text = summary.strip()
        limit = max(0, int(self.budget))
        if len(text) <= limit:
            return text
        bounded = text[-limit:] if limit else ""
        log_event(
            "short_term_memory_summary_bounded",
            "completed",
            run_id=self._run_id,
            node_id=self._node_id,
            detail={
                "original_size": len(text),
                "retained_size": len(bounded),
                "budget": limit,
            },
        )
        return bounded

    def _render_window(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        if self._summary:
            result.append({"role": _COMPACTED_ROLE, "content": _COMPACTED_PREFIX + self._summary})
        result.extend(dict(message) for message in self._messages)
        return result

    def _estimate_size(self, messages: list[dict[str, Any]]) -> int:
        return sum(len(str(m.get("content", ""))) for m in messages)

    def _estimate_token_window(self, messages: list[dict[str, Any]]) -> int:
        if self._token_counter is None:
            return self._estimate_size(messages)
        rendered: list[dict[str, Any]] = []
        if self._summary:
            rendered.append({
                "role": _COMPACTED_ROLE,
                "content": _COMPACTED_PREFIX + self._summary,
            })
        rendered.extend(dict(message) for message in messages)
        return int(self._token_counter(rendered))
