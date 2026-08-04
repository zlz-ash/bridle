"""Container-bound model tools for one agent run."""
from __future__ import annotations

import time
from typing import Any

from bridle.agent.safety.sandbox_policy import SandboxPolicy
from bridle.logging.jsonl import log_event
from bridle.observability import get_observability


class SandboxedToolExecutor:
    """Execute the minimal model tool set with structured audit logging."""

    def __init__(self, policy: SandboxPolicy, *, test_backend: Any | None = None) -> None:
        self.policy = policy
        self._test_backend = test_backend

    def authorization_boundary(self) -> dict[str, Any] | None:
        boundary_factory = getattr(self._test_backend, "authorization_boundary", None)
        if not callable(boundary_factory):
            return None
        return boundary_factory()

    async def run_command(
        self,
        command: str,
        *,
        authority: str | None = None,
        command_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._tool_call(
            "run_command",
            {"command_length": len(command)},
            self._run_command_impl(
                command,
                authority=authority,
                command_id=command_id,
            ),
        )

    async def report_blocked(
        self,
        reason: str,
        evidence: dict | None = None,
    ) -> dict[str, Any]:
        return await self._tool_call(
            "report_blocked",
            {"reason": reason},
            self._report_blocked_impl(reason, evidence),
        )

    async def _report_blocked_impl(
        self,
        reason: str,
        evidence: dict | None,
    ) -> dict[str, Any]:
        return _completed({"reason": reason, "evidence": evidence or {}})

    async def _tool_call(
        self,
        tool_name: str,
        input_summary: dict,
        coro,
    ) -> dict[str, Any]:
        started = time.monotonic()
        log_event(
            "sandbox_tool_started",
            "started",
            run_id=self.policy.run_id,
            node_id=self.policy.node_id,
            detail={"tool_name": tool_name, "input_summary": input_summary},
        )
        try:
            result = await coro
            duration_ms = int((time.monotonic() - started) * 1000)
            status = result.get("status", "completed")
            log_event(
                "sandbox_tool_completed",
                status,
                run_id=self.policy.run_id,
                node_id=self.policy.node_id,
                duration_ms=duration_ms,
                detail={
                    "tool_name": tool_name,
                    "error_code": result.get("error_code"),
                    "exit_code": result.get("exit_code"),
                },
            )
            get_observability().record_tool_call(
                tool_name=tool_name,
                input_summary=dict(input_summary),
                output_summary=dict(result),
                duration_ms=duration_ms,
                status=status,
                error_code=(
                    str(result.get("error_code")) if result.get("error_code") else None
                ),
                metadata={"run_id": self.policy.run_id, "node_id": self.policy.node_id},
            )
            result["duration_ms"] = duration_ms
            result["tool_name"] = tool_name
            return result
        except Exception as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            log_event(
                "sandbox_tool_failed",
                "failed",
                run_id=self.policy.run_id,
                node_id=self.policy.node_id,
                duration_ms=duration_ms,
                detail={"tool_name": tool_name, "error_code": type(exc).__name__},
            )
            get_observability().record_tool_call(
                tool_name=tool_name,
                input_summary=dict(input_summary),
                output_summary={"error": type(exc).__name__, "message": str(exc)},
                duration_ms=duration_ms,
                status="failed",
                error_code=type(exc).__name__,
                metadata={"run_id": self.policy.run_id, "node_id": self.policy.node_id},
            )
            return {
                "status": "failed",
                "tool_name": tool_name,
                "error_code": type(exc).__name__,
                "message": str(exc),
                "duration_ms": duration_ms,
            }

    async def _run_command_impl(
        self,
        command: str,
        *,
        authority: str | None,
        command_id: str | None,
    ) -> dict[str, Any]:
        if authority is not None or command_id is not None:
            return {
                "status": "failed",
                "authority": "exploratory",
                "error_code": "exploratory_authority_fixed",
            }
        if not command.strip():
            return {
                "status": "failed",
                "authority": "exploratory",
                "error_code": "command_required",
            }
        if self._test_backend is None:
            return {
                "status": "failed",
                "authority": "exploratory",
                "error_code": "container_backend_required",
            }
        raw = await self._test_backend.run_command(command, policy=self.policy)
        return {**raw, "authority": "exploratory"}


def _completed(payload: dict) -> dict[str, Any]:
    return {"status": "completed", **payload}
