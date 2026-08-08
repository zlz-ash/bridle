"""Shared validation for proposal tests_to_run against sandbox allowlist."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from bridle.agent.runtime.schemas import ExecutingProposalSchema
from bridle.agent.tools.test_command_policy import TestCommandPolicy


@dataclass(frozen=True)
class ProviderToolReceipt:
    """Provider-owned fact for one tool execution in one generate invocation."""

    invocation_id: str
    generation: int
    tool_call_id: str
    tool_name: str
    normalized_arguments: dict[str, Any]
    normalized_command: str | None
    result_status: str
    exit_code: int | None


def normalize_tool_command(command: object) -> str:
    """Normalize only boundary whitespace without changing shell semantics."""
    return str(command).strip()


def resolve_allowed_test_commands(
    sandbox_snapshot: dict,
    context_tests: list[str],
) -> frozenset[str]:
    """Resolve allowlisted test commands for the current run.

    If ``allowed_test_commands`` is present in the sandbox snapshot (including
    an explicit empty list), use it only -do not fall back to ``context.tests``.
    """
    if "allowed_test_commands" in sandbox_snapshot:
        raw = sandbox_snapshot["allowed_test_commands"]
        if not isinstance(raw, list):
            return frozenset()
        return frozenset(str(c).strip() for c in raw if str(c).strip())
    return frozenset(str(c).strip() for c in context_tests if str(c).strip())


def validate_proposal_tests_to_run(
    proposal: ExecutingProposalSchema,
    sandbox_snapshot: dict,
    context_tests: list[str],
) -> list[str]:
    """Return errors when tests_to_run violates allowlist or command policy."""
    allowed = resolve_allowed_test_commands(sandbox_snapshot, context_tests)
    errors: list[str] = []
    for cmd in proposal.tests_to_run:
        text = str(cmd).strip()
        if not text:
            continue
        if text not in allowed:
            errors.append(f"Command not in sandbox allowlist: {text}")
            continue
        errors.extend(TestCommandPolicy.validate(text))
    return errors


def validate_execution_evidence(
    proposal: ExecutingProposalSchema,
    receipts: list[ProviderToolReceipt],
    *,
    invocation_id: str,
    generation: int,
) -> list[str]:
    """Bind every completed test claim to one current successful command receipt."""
    if proposal.terminal_status != "completed":
        return []

    errors: list[str] = []
    normalized_tests = [normalize_tool_command(command) for command in proposal.tests_to_run]
    if not normalized_tests:
        return ["Completed executing proposals require at least one test command"]
    if len(proposal.evidence_refs) != len(normalized_tests):
        errors.append("Each test command requires exactly one execution evidence reference")

    receipts_by_id: dict[str, ProviderToolReceipt] = {}
    duplicate_receipt_ids: set[str] = set()
    for receipt in receipts:
        if receipt.tool_call_id in receipts_by_id:
            duplicate_receipt_ids.add(receipt.tool_call_id)
        else:
            receipts_by_id[receipt.tool_call_id] = receipt

    used_ids: set[str] = set()
    referenced_commands: list[str] = []
    for evidence_ref in proposal.evidence_refs:
        tool_call_id = evidence_ref.tool_call_id.strip()
        if tool_call_id in used_ids:
            errors.append(f"Execution evidence reused tool_call_id: {tool_call_id}")
            continue
        used_ids.add(tool_call_id)
        if tool_call_id in duplicate_receipt_ids:
            errors.append(f"Execution evidence has ambiguous tool_call_id: {tool_call_id}")
            continue
        receipt = receipts_by_id.get(tool_call_id)
        if receipt is None:
            errors.append(f"Unknown execution evidence tool_call_id: {tool_call_id}")
            continue
        if receipt.invocation_id != invocation_id or receipt.generation != generation:
            errors.append(f"Execution evidence is from an old provider generation: {tool_call_id}")
            continue
        if receipt.tool_name != "run_command":
            errors.append(f"Execution evidence is not a run_command receipt: {tool_call_id}")
            continue
        if receipt.result_status != "completed" or receipt.exit_code != 0:
            errors.append(f"Execution evidence command did not succeed: {tool_call_id}")
            continue
        if receipt.normalized_command is None:
            errors.append(f"Execution evidence command is missing: {tool_call_id}")
            continue
        referenced_commands.append(receipt.normalized_command)

    if Counter(referenced_commands) != Counter(normalized_tests):
        errors.append("Execution evidence commands do not match tests_to_run one-to-one")
    return errors

