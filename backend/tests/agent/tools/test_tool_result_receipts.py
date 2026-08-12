"""Regression contract: active tool results must not use receipts."""
from __future__ import annotations

from bridle.agent.memory import short_term_memory as memory_module


def test_immediate_tool_result_receipt_builder_is_removed() -> None:
    assert not hasattr(memory_module, "ToolResultReceiptBuilder")
