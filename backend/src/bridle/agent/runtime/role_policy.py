"""Role authorization for the shared project agent tool set."""
from __future__ import annotations

from typing import Literal

from bridle.agent.tools.catalog import TOOL_DEFINITIONS
from bridle.api.errors import ForbiddenError

RuntimeRole = Literal["planning", "executing", "mapping", "sidecar"]

_SHARED_TOOL_RULES: dict[str, frozenset[RuntimeRole]] = {
    "read_project_map": frozenset({"planning", "executing", "mapping", "sidecar"}),
    "patch_plan_nodes": frozenset({"planning"}),
    "propose_semantic_annotation": frozenset({"mapping"}),
    "dispatch_child_agent": frozenset({"planning"}),
    "await_child_result": frozenset({"planning"}),
    "run_command": frozenset({"executing"}),
    "execute_plan_node": frozenset({"executing"}),
    "report_blocked": frozenset({"planning", "executing", "mapping", "sidecar"}),
}

_TURN_TOOL_ORDER = (
    "read_project_map",
    "patch_plan_nodes",
    "dispatch_child_agent",
    "await_child_result",
    "run_command",
    "execute_plan_node",
    "propose_semantic_annotation",
    "report_blocked",
)


class RuntimeRolePolicy:
    """Authorize the common registry by role; role/tool input exits allowed or structured denied."""

    @staticmethod
    def allowed_tool_names(role: RuntimeRole) -> tuple[str, ...]:
        """Return role-visible tools in deterministic turn-grant order."""
        return tuple(
            tool_name
            for tool_name in _TURN_TOOL_ORDER
            if role in _SHARED_TOOL_RULES.get(tool_name, frozenset())
        )

    @staticmethod
    def session_tool_names() -> tuple[str, ...]:
        """Return the complete parent-session ceiling in provider catalog order."""
        return tuple(
            definition.descriptor.name
            for definition in TOOL_DEFINITIONS
            if definition.descriptor.name in _SHARED_TOOL_RULES
        )

    @staticmethod
    def manifest(role: RuntimeRole) -> dict[str, dict[str, bool]]:
        """Build frontend/model permissions; role input returns every shared tool and allowed flag."""
        return {
            tool_name: {"allowed": role in allowed_roles}
            for tool_name, allowed_roles in _SHARED_TOOL_RULES.items()
        }

    @staticmethod
    def require(role: RuntimeRole, tool_name: str) -> None:
        """Enforce one tool call; role/name input exits silently or raises fail-closed denial."""
        allowed_roles = _SHARED_TOOL_RULES.get(tool_name, frozenset())
        if role not in allowed_roles:
            raise ForbiddenError(
                resource="runtime_tool",
                message="Tool is not allowed for the current role",
                details={"role": role, "tool_name": tool_name},
                error_code="role_capability_denied",
            )
