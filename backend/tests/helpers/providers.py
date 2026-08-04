"""Test-only agent provider helpers."""
from __future__ import annotations

import hashlib
import logging
from typing import Any

from bridle.agent.runtime.schemas import (
    AgentContext,
    AgentProposalSchema,
    ExecutingProposalSchema,
    FilePatchSchema,
    MappingProposalSchema,
    PlanningProposalSchema,
    SidecarProposalSchema,
)

logger = logging.getLogger("bridle")


class TestAgentProviderFactory:
    __test__ = False

    """Application-local provider factory for tests."""

    def __init__(self, provider: FakeAgentProvider | None = None) -> None:
        self._provider = provider or FakeAgentProvider()

    def create(
        self,
        context: AgentContext | None = None,
        **_kwargs: Any,
    ) -> FakeAgentProvider:
        return self._provider

    def create_memory_optimizer(self):
        return self._provider.optimize_memory


class FakeAgentProvider:
    """Deterministic provider for tests; performs no file or network I/O."""

    name = "fake"

    async def generate(self, context: AgentContext) -> AgentProposalSchema:
        instruction = context.instruction
        allowed_files = context.allowed_files
        accessible = context.accessible_context

        summary = self._build_summary(instruction, allowed_files, accessible)
        if context.role == "planning":
            return PlanningProposalSchema(
                role="planning",
                terminal_status="completed",
                reason="",
                summary=summary,
                orchestration_summary=summary,
            )
        if context.role == "mapping":
            return MappingProposalSchema(
                role="mapping",
                terminal_status="completed",
                reason="",
                summary=summary,
            )
        if context.role == "executing":
            return ExecutingProposalSchema(
                role="executing",
                terminal_status="blocked",
                reason="Test fixture provider has no run_command receipt.",
                summary=summary,
                file_patches=self._build_file_patches(allowed_files, instruction),
                tests_to_run=self._build_tests(context.tests),
            )
        return SidecarProposalSchema(
            role="sidecar",
            terminal_status="completed",
            reason="",
            summary=summary,
        )

    async def optimize_memory(
        self,
        summary: str,
        evicted: list[dict[str, Any]],
    ) -> str:
        """Produce a deterministic local summary without tools or network I/O."""
        parts = [summary.strip()] if summary.strip() else []
        parts.extend(
            f"{item.get('role', 'unknown')}: {str(item.get('content', '')).strip()}"
            for item in evicted
            if str(item.get("content", "")).strip()
        )
        result = " | ".join(parts) or "No prior conversation retained"
        logger.info(
            "agent_memory_optimizer_completed",
            extra={
                "action": "agent_memory_optimizer_completed",
                "status": "completed",
                "detail": {
                    "provider": self.name,
                    "evicted_count": len(evicted),
                },
            },
        )
        return result

    @staticmethod
    def _build_summary(
        instruction: str,
        allowed_files: list[str],
        accessible: dict,
    ) -> str:
        file_list = ", ".join(allowed_files) if allowed_files else "no files"
        interface_nodes = [
            item.get("node_id", "")
            for item in accessible.get("accessible", [])
            if "error" not in item
        ]
        interface_info = (
            f" with interfaces from {', '.join(interface_nodes)}"
            if interface_nodes
            else ""
        )
        return (
            f"[TEST FIXTURE] Proposal for: {instruction}. "
            f"Allowed files: [{file_list}]{interface_info}."
        )

    @staticmethod
    def _build_file_patches(
        allowed_files: list[str],
        instruction: str,
    ) -> list[FilePatchSchema]:
        patches: list[FilePatchSchema] = []
        for path in allowed_files:
            digest = hashlib.sha256(
                f"{instruction}:{path}".encode()
            ).hexdigest()[:16]
            diff = (
                "--- /dev/null\n"
                f"+++ b/{path}\n"
                "@@ -0,0 +1,1 @@\n"
                f"+# test fixture diff {digest}\n"
            )
            patches.append(
                FilePatchSchema(path=path, change_type="add", diff=diff)
            )
        return patches

    @staticmethod
    def _build_tests(node_tests: list[str]) -> list[str]:
        return [str(test) for test in node_tests if str(test).strip()]
