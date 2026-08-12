"""Provider-neutral agent tool definitions and argument schemas."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    field_validator,
    model_validator,
)

from bridle.agent.context.types import ToolDescriptor
from bridle.features.project_map.patch_schemas import PlanPatchSchema


class _ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunCommandArguments(_ToolArguments):
    command: StrictStr

    @field_validator("command")
    @classmethod
    def _require_non_empty_command(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("command must be a non-empty string")
        return value


class ReportBlockedArguments(_ToolArguments):
    reason: StrictStr
    evidence: dict[str, Any] | None = None

    @field_validator("reason")
    @classmethod
    def _normalize_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("reason is required")
        return normalized


class ReadProjectMapArguments(_ToolArguments):
    layer: Literal["plan", "semantic", "code"]
    mode: Literal[
        "overview",
        "node",
        "children",
        "subgraph",
        "search",
        "execution",
    ] = "overview"
    node_id: StrictStr | None = None
    wait_id: StrictStr | None = None
    parent_id: StrictStr | None = None
    query: StrictStr | None = None
    cursor: StrictStr | None = None
    limit: int = 50
    depth: int = 1

    @field_validator("limit")
    @classmethod
    def _bound_limit(cls, value: int) -> int:
        return max(1, min(value, 200))

    @field_validator("depth")
    @classmethod
    def _bound_depth(cls, value: int) -> int:
        return max(0, min(value, 5))

    @model_validator(mode="after")
    def _require_mode_arguments(self) -> ReadProjectMapArguments:
        if self.layer != "plan" and self.mode in {"children", "subgraph", "execution"}:
            raise ValueError(
                "children, subgraph, and execution modes require the plan layer"
            )
        if self.mode in {"node", "subgraph"}:
            node_id = (self.node_id or "").strip()
            if not node_id:
                raise ValueError(f"node_id is required for {self.mode} mode")
            self.node_id = node_id
        if self.mode == "search":
            query = (self.query or "").strip()
            if not query:
                raise ValueError("query is required for search mode")
            self.query = query
        if self.mode == "execution":
            wait_id = (self.wait_id or "").strip()
            if not wait_id:
                raise ValueError("wait_id is required for execution mode")
            self.wait_id = wait_id
        return self


class ExecutePlanNodeArguments(_ToolArguments):
    node_id: StrictStr

    @field_validator("node_id")
    @classmethod
    def _normalize_node_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("node_id is required")
        return normalized


class ProposeSemanticAnnotationArguments(_ToolArguments):
    source_id: StrictStr = Field(min_length=1)
    summary: StrictStr = Field(min_length=1)
    evidence: dict[str, Any] = Field(default_factory=dict)
    model: StrictStr = Field(default="agent", min_length=1)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    file_hash: StrictStr = Field(min_length=1)
    risk: Literal["low", "medium", "high"] = "low"
    seed_id: StrictStr = Field(min_length=1)


class DispatchChildAgentArguments(_ToolArguments):
    node_id: StrictStr
    target_role: Literal["mapping", "executing", "sidecar"]

    @field_validator("node_id")
    @classmethod
    def _normalize_node_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("node_id is required")
        return normalized


class AwaitChildResultArguments(_ToolArguments):
    attempt_id: StrictStr

    @field_validator("attempt_id")
    @classmethod
    def _normalize_attempt_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("attempt_id is required")
        return normalized


@dataclass(frozen=True)
class ToolDefinition:
    descriptor: ToolDescriptor
    arguments_model: type[BaseModel]
    runtime: bool

    @property
    def name(self) -> str:
        return self.descriptor.name


TOOL_DEFINITIONS: tuple[ToolDefinition, ...] = (
    ToolDefinition(
        descriptor=ToolDescriptor(
            name="run_command",
            purpose=(
                "Run an arbitrary exploratory Bash command inside the isolated "
                "candidate container."
            ),
            when_to_use=(
                "When you need to inspect, edit, build, or diagnose the candidate "
                "workspace. Authoritative red and final tests are started by the "
                "workflow, not by this tool."
            ),
            input_summary="command: string - Bash command executed from /workspace/project.",
            output_summary=(
                "Exit code, bounded stdout/stderr previews, timeout, and container "
                "boundary metadata."
            ),
            constraints=(
                "Always exploratory; callers cannot provide authoritative identity "
                "or command IDs. Requires the candidate container and never falls "
                "back to a host executor."
            ),
        ),
        arguments_model=RunCommandArguments,
        runtime=False,
    ),
    ToolDefinition(
        descriptor=ToolDescriptor(
            name="report_blocked",
            purpose="Report a blocking issue without changing node status.",
            when_to_use=(
                "When you cannot proceed due to missing dependencies, ambiguous "
                "requirements, or access denial."
            ),
            input_summary=(
                "reason: string - why you are blocked. evidence: object - supporting "
                "evidence (optional)."
            ),
            output_summary="Confirmation that the blocked status was recorded.",
            constraints=(
                "Does not modify any files. Use only when genuinely unable to proceed."
            ),
        ),
        arguments_model=ReportBlockedArguments,
        runtime=False,
    ),
    ToolDefinition(
        descriptor=ToolDescriptor(
            name="read_project_map",
            purpose=(
                "Read one bounded plan, semantic, or code map layer from local SQLite."
            ),
            when_to_use=(
                "Choose layer explicitly: concrete files or symbols use code, architecture "
                "or module concepts use semantic, and tasks or execution state use plan. "
                "Use overview first, then read only the needed area."
            ),
            input_summary=(
                "Required layer (plan, semantic, or code), mode, bounded cursor/limit/depth, "
                "and mode-specific IDs, query, or wait_id."
            ),
            output_summary="Structured bounded map data with cursor or change metadata.",
            constraints=(
                "Never returns the entire map by default; limits and depth are server "
                "bounded."
            ),
        ),
        arguments_model=ReadProjectMapArguments,
        runtime=True,
    ),
    ToolDefinition(
        descriptor=ToolDescriptor(
            name="patch_plan_nodes",
            purpose="Apply the existing local PlanPatchSchema to pending project nodes.",
            when_to_use=(
                "Use only after deciding a local add/update/remove/dependency change."
            ),
            input_summary=(
                "PlanPatchSchema add_nodes/update_nodes/remove_node_ids/"
                "replace_dependencies."
            ),
            output_summary="Changed node IDs and change_seq, or a structured state rejection.",
            constraints=(
                "Delegates PlanService.patch_current; running nodes and affected edges "
                "are immutable."
            ),
        ),
        arguments_model=PlanPatchSchema,
        runtime=True,
    ),
    ToolDefinition(
        descriptor=ToolDescriptor(
            name="execute_plan_node",
            purpose="Create or reuse a durable background workflow and return its wait signal.",
            when_to_use="Use after the user has confirmed executing the fixed plan node.",
            input_summary="node_id: stable project plan node ID.",
            output_summary=(
                "wait_id, execution_id, node_id, waiting state, phase, and revision."
            ),
            constraints=(
                "Executing role only; duplicate active calls reuse the same durable "
                "execution."
            ),
        ),
        arguments_model=ExecutePlanNodeArguments,
        runtime=True,
    ),
    ToolDefinition(
        descriptor=ToolDescriptor(
            name="propose_semantic_annotation",
            purpose="Propose one semantic annotation with confidence for approval.",
            when_to_use=(
                "In mapping role after reading blind spots to suggest semantic facts."
            ),
            input_summary=(
                "source_id, summary, evidence, model, confidence, file_hash, risk, "
                "and the active seed_id."
            ),
            output_summary="Annotation record with auto_adopt or objection routing.",
            constraints="Mapping role only; never mutates code_relations.",
        ),
        arguments_model=ProposeSemanticAnnotationArguments,
        runtime=True,
    ),
    ToolDefinition(
        descriptor=ToolDescriptor(
            name="dispatch_child_agent",
            purpose="Dispatch a child agent and return its durable attempt identity.",
            when_to_use=(
                "When a plan node needs role-matched work: mapping for semantic maps, module "
                "relationships, or blind spots; executing for implementation-oriented code "
                "diagnosis, changes, or tests; sidecar for independent read-only review."
            ),
            input_summary="node_id and required target_role (mapping|executing|sidecar).",
            output_summary="attempt_id for same-turn result consumption.",
            constraints=(
                "Planning role only; choose by final deliverable, not vague task verbs; mapping "
                "is not a generic research role or fallback."
            ),
        ),
        arguments_model=DispatchChildAgentArguments,
        runtime=True,
    ),
    ToolDefinition(
        descriptor=ToolDescriptor(
            name="await_child_result",
            purpose="Await one previously dispatched child attempt in the current parent turn.",
            when_to_use="Immediately after dispatch_child_agent returns an attempt_id.",
            input_summary="attempt_id: durable child attempt identity.",
            output_summary="Structured terminal child result for the requested attempt.",
            constraints=(
                "Planning role only; the attempt must belong to the active parent turn."
            ),
        ),
        arguments_model=AwaitChildResultArguments,
        runtime=True,
    ),
)

TOOL_DEFINITIONS_BY_NAME: Mapping[str, ToolDefinition] = MappingProxyType(
    {definition.name: definition for definition in TOOL_DEFINITIONS}
)
BASE_TOOL_NAMES: tuple[str, ...] = tuple(
    definition.name for definition in TOOL_DEFINITIONS if not definition.runtime
)


def build_openai_function_tools(
    definitions: tuple[ToolDefinition, ...] | list[ToolDefinition],
) -> list[dict[str, Any]]:
    """Build ordinary OpenAI-compatible function tools from one definition snapshot."""
    tools: list[dict[str, Any]] = []
    for definition in definitions:
        parameters = definition.arguments_model.model_json_schema()
        parameters.pop("title", None)
        tools.append(
            {
                "type": "function",
                "function": {
                    "name": definition.name,
                    "description": definition.descriptor.purpose,
                    "parameters": parameters,
                },
            }
        )
    return tools
