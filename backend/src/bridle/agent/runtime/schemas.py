"""Proposal schemas for agent dry-run proposals."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bridle.agent.tools.proposal_path_validator import ProposalPathValidator

ChangeTypeLiteral = Literal["modify", "add", "remove"]
RuntimeRoleLiteral = Literal["planning", "mapping", "executing", "sidecar"]

_POSIX_RELATIVE_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_./-]*$")


def _is_posix_relative(path: str) -> bool:
    """Check that path is workspace-relative POSIX with no traversal or absolute bits."""
    if not path or not isinstance(path, str):
        return False
    trimmed = path.strip()
    if not trimmed:
        return False
    if trimmed.startswith("/"):
        return False
    if len(trimmed) >= 3 and trimmed[1] == ":" and trimmed[2] in ("\\", "/"):
        return False
    if "\\" in trimmed:
        return False
    if ".." in trimmed.split("/"):
        return False
    if trimmed.startswith(".") and not trimmed.startswith("./"):
        return False
    canon = ProposalPathValidator.normalize_workspace_relative(trimmed)
    if not canon:
        return False
    return bool(_POSIX_RELATIVE_RE.match(canon))


class FilePatchSchema(BaseModel):
    """A single file patch with strict path validation."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=1000)
    change_type: ChangeTypeLiteral
    diff: str = ""

    @model_validator(mode="after")
    def _validate_path(self) -> FilePatchSchema:
        if not _is_posix_relative(self.path):
            raise ValueError(
                f"Path '{self.path}' must be a workspace-relative POSIX path "
                f"(no absolute, no backslash, no parent traversal)"
            )
        self.path = ProposalPathValidator.normalize_workspace_relative(self.path.strip())
        return self


class AgentProposalBase(BaseModel):
    """Fields shared by every role-specific terminal proposal."""

    model_config = ConfigDict(extra="forbid")

    role: RuntimeRoleLiteral
    terminal_status: Literal["completed", "blocked"]
    reason: str
    summary: str = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_terminal_reason(self) -> AgentProposalBase:
        if self.terminal_status == "blocked" and not self.reason.strip():
            raise ValueError("Blocked terminal proposals require a reason")
        return self


class MappingEvidence(BaseModel):
    """One mapping tool receipt referenced by a mapping proposal."""

    model_config = ConfigDict(extra="forbid")

    tool_call_id: str = Field(min_length=1)


class MappingAnnotation(BaseModel):
    """A strict semantic annotation proposed by the mapping role."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    file_hash: str = Field(min_length=1)
    risk: Literal["low", "medium", "high"] = "low"
    seed_id: str = Field(min_length=1)


class ExecutionEvidenceRef(BaseModel):
    """Model-writable reference to provider-owned execution evidence."""

    model_config = ConfigDict(extra="forbid")

    tool_call_id: str = Field(min_length=1)


class ReviewEvidence(BaseModel):
    """One read-only tool receipt referenced by a review proposal."""

    model_config = ConfigDict(extra="forbid")

    tool_call_id: str = Field(min_length=1)


class ReviewFinding(BaseModel):
    """A strict sidecar review finding."""

    model_config = ConfigDict(extra="forbid")

    severity: Literal["P0", "P1", "P2"]
    summary: str = Field(min_length=1)
    file: str | None = None
    line: int | None = Field(default=None, ge=1)


class PlanningProposalSchema(AgentProposalBase):
    """Planning output contains orchestration facts and child attempt identities only."""

    role: Literal["planning"]
    orchestration_summary: str
    child_attempt_ids: list[str] = Field(default_factory=list)


class MappingModuleGroup(BaseModel):
    """One AI merge over immutable indexed entity facts."""

    model_config = ConfigDict(extra="forbid")

    module_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    member_ids: list[str] = Field(min_length=1)
    evidence_entity_ids: list[str] = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)


class MappingInference(BaseModel):
    """One AI-only inference grounded in indexed evidence."""

    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    evidence_entity_ids: list[str] = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)
    blind_spot_id: str | None = None


class MappingBlindSpotDecision(BaseModel):
    """One explicit map-relevance decision for an unresolved blind spot."""

    model_config = ConfigDict(extra="forbid")

    blind_spot_id: str = Field(min_length=1)
    disposition: Literal["not_map_relevant", "needs_human"]
    reason: str = Field(min_length=1)
    evidence_entity_ids: list[str] = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)


class MappingProposalSchema(AgentProposalBase):
    """Mapping output merges indexed facts and may add evidence-grounded inferences."""

    role: Literal["mapping"]
    annotations: list[MappingAnnotation] = Field(default_factory=list)
    evidence_refs: list[MappingEvidence] = Field(default_factory=list)
    module_groups: list[MappingModuleGroup] = Field(default_factory=list)
    inferences: list[MappingInference] = Field(default_factory=list)
    blind_spot_decisions: list[MappingBlindSpotDecision] = Field(default_factory=list)


class ExecutingProposalSchema(AgentProposalBase):
    """Executing output contains candidate changes and provider-backed test evidence."""

    role: Literal["executing"]
    file_patches: list[FilePatchSchema] = Field(default_factory=list)
    tests_to_run: list[str] = Field(default_factory=list)
    evidence_refs: list[ExecutionEvidenceRef] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_completed_test_claim(self) -> ExecutingProposalSchema:
        if self.terminal_status == "completed" and not self.tests_to_run:
            raise ValueError("Completed executing proposals require tests_to_run")
        return self


class SidecarProposalSchema(AgentProposalBase):
    """Sidecar output contains read-only review findings and evidence only."""

    role: Literal["sidecar"]
    findings: list[ReviewFinding] = Field(default_factory=list)
    evidence_refs: list[ReviewEvidence] = Field(default_factory=list)


type AgentProposalSchema = Annotated[
    PlanningProposalSchema
    | MappingProposalSchema
    | ExecutingProposalSchema
    | SidecarProposalSchema,
    Field(discriminator="role"),
]


class AgentContext(BaseModel):
    """Fixed input context passed to any AgentProvider."""

    model_config = ConfigDict(extra="forbid")

    role: RuntimeRoleLiteral
    instruction: str = Field(min_length=1)
    node: dict
    allowed_files: list[str] = Field(default_factory=list)
    tests: list[str] = Field(default_factory=list)
    metrics: dict = Field(default_factory=dict)
    constraints: dict = Field(default_factory=dict)
    review_checks: list[str] = Field(default_factory=list)
    expected_outputs: dict = Field(default_factory=dict)
    short_term_memory: list[dict] = Field(default_factory=list)
    accessible_context: dict = Field(default_factory=dict)
    tool_capabilities: dict = Field(default_factory=dict)


class ProposalCreateSchema(BaseModel):
    """Request body for creating an agent proposal."""

    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(min_length=1)


class ProposalReadSchema(BaseModel):
    """Response shape for an agent proposal."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    node_id: str
    plan_node_id: str
    status: str
    instruction: str
    allowed_files: list
    accessible_context: dict
    proposal: dict
    source: str
    created_at: datetime
    updated_at: datetime

