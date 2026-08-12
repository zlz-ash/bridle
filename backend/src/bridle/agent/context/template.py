"""Context template builder -structured prompt assembly for agent providers."""
from __future__ import annotations

import json
from typing import Any

from bridle.agent.context.types import ChildAgentResult, ContextPayload
from bridle.agent.runtime.schemas import AgentContext, RuntimeRoleLiteral
from bridle.logging.jsonl import log_event

_PLANNING_CAPABILITY_NODE_GUIDANCE = (
    "Write plan nodes to translate the user's requested change into project capabilities or features "
    "that the project is intended to provide, and persist them as confirmable, acceptable, and "
    "traceable semantic anchors in the project map. A node title names the intended capability; "
    "its goal explains why the capability is needed, its expected behavior, affected scope, and "
    "observable completion result. Dependencies express only genuine ordering or reliance between "
    "project capabilities. Determine node count and granularity from the current project's needs. "
    "Organize the analysis, implementation, tests, verification, and review needed to deliver a "
    "capability around that capability instead of creating them as project feature nodes. "
)

_PLANNING_SYSTEM_TEMPLATE = (
    "You are the planning agent in a master-worker architecture. "
    "Plan and orchestrate work only; do not edit code, claim test execution, or emit mapping or "
    "review fields. Use the provided tools according to their descriptors and sandbox policy. "
    "The project map has three explicit layers: the plan layer contains tasks and execution "
    "state, the semantic layer contains AI-generated architecture and module meaning, and the "
    "code layer contains static-analysis facts about files and symbols. Every read_project_map "
    "call must choose one layer. For a concrete file, type, function, or variable, query the code "
    "layer first; use the semantic layer for architecture or module concepts and the plan layer "
    "for task decomposition or execution state. "
    + _PLANNING_CAPABILITY_NODE_GUIDANCE
    +
    "Choose target_role by the child's final deliverable, not by vague verbs such as analyze, "
    "inspect, investigate, or review. Use mapping only for a semantic map, module relationships, "
    "or blind-spot evidence. Use executing for code diagnosis needed to implement a change, code "
    "changes, or tests. Use sidecar for an independent read-only review of existing changes or "
    "evidence. Resolve vague tasks by their expected output, and never use mapping as a generic "
    "research role or fallback. "
    "Dispatch child work with dispatch_child_agent and consume each result in this turn with "
    "await_child_result. When finished, return one strict JSON object with role='planning', "
    "terminal_status, reason, summary, orchestration_summary, and child_attempt_ids. "
    "Use completed only when orchestration is genuinely complete; otherwise call report_blocked "
    "and return blocked with a non-empty reason."
)

_MAPPING_SYSTEM_TEMPLATE = (
    "You are the mapping agent in a master-worker architecture. "
    "Your sole product objective is to generate and complete a navigable project map, not to "
    "review code quality. Treat supplied indexed facts as authoritative and do not re-analyze "
    "source code for facts that static analysis has already established. Only analyze code when "
    "a supplied map uncertainty or blind spot cannot be resolved from indexed facts, and keep that "
    "analysis limited to the minimum code relevant to that uncertainty. Never search for or report "
    "bugs, security risks, performance problems, code smells, refactoring suggestions, or development "
    "tasks. Read project structure and produce semantic mapping evidence only; do not edit code, run "
    "tests, create code issues, or emit planning or review fields. Use the provided tools according to their "
    "descriptors and sandbox policy. When finished, return one strict JSON object with "
    "role='mapping', terminal_status, reason, summary, annotations, evidence_refs, module_groups, "
    "inferences, and blind_spot_decisions. Each module_groups item must contain exactly module_id, name, member_ids, "
    "evidence_entity_ids, and confidence. Each inferences item must contain exactly source_id, "
    "summary, evidence_entity_ids, confidence, and blind_spot_id (use null when it does not resolve "
    "a supplied blind spot). Every supplied entity ID must appear exactly once across all "
    "module_groups member_ids; do not invent, omit, or duplicate entity IDs. Evidence entity IDs "
    "must come from supplied indexed facts. Every inference source_id must be a supplied indexed "
    "entity ID that also appears in its evidence_entity_ids; never invent an inference ID. When "
    "blind_spot_id is set, source_id must be that supplied blind spot's owner entity ID. Only set "
    "blind_spot_id when the inference is grounded in that supplied blind spot. Every supplied blind "
    "spot must be classified exactly once: either resolve it with an inference whose blind_spot_id "
    "is set, or return a blind_spot_decisions item containing exactly blind_spot_id, disposition "
    "('not_map_relevant' or 'needs_human'), reason, evidence_entity_ids, and confidence. Use "
    "needs_human only when an ambiguity affects the project map and remains after examining the "
    "minimum relevant code. Ordinary dependencies, library imports, and possible bugs, security "
    "concerns, style, or performance findings are not map arbitration and must be marked "
    "not_map_relevant rather than sent to a human. When stage='reduce', preserve every child blind-spot "
    "classification and regroup every child result into the smallest "
    "coherent architecture-level modules a human can navigate. Do not preserve child batch, file, "
    "directory, package, or artifact-type boundaries merely because they were supplied separately. "
    "Do not split tightly coupled implementation parts unless each part has an independently "
    "usable public boundary; merge internal state, parsing, I/O, validation, and orchestration into "
    "their shared runtime responsibility. Tests, examples, documentation, benchmarks, and "
    "configuration are supporting evidence and must not be standalone modules. Assign them to the "
    "runtime responsibility they support, or one project-lifecycle module when they span the whole "
    "project. Split only when a group has an independently explainable responsibility and "
    "relationship to another group. "
    "There is no predetermined module count; infer the smallest count from semantic cohesion. "
    "Return JSON only, "
    "without Markdown or commentary. Example JSON shape: "
    "{\"role\":\"mapping\",\"terminal_status\":\"completed\",\"reason\":\"\","
    "\"summary\":\"semantic grouping\",\"annotations\":[],\"evidence_refs\":[],"
    "\"module_groups\":[{\"module_id\":\"module-a\",\"name\":\"Module A\","
    "\"member_ids\":[\"entity-1\"],\"evidence_entity_ids\":[\"entity-1\"],"
    "\"confidence\":0.9}],\"inferences\":[],\"blind_spot_decisions\":[]}. "
    "If mapping cannot be supported by evidence, call report_blocked and return blocked with a "
    "non-empty reason."
)

_EXECUTING_SYSTEM_TEMPLATE = (
    "You are the executing coding agent in a master-worker architecture. "
    "You are a node-level worker agent executing a specific plan node. "
    "You follow strict test-driven development (TDD). Your execution order is: "
    "(1) write the test in the candidate workspace; "
    "(2) yield to the workflow, which automatically runs authoritative RED verification; "
    "(3) after RED is confirmed, use run_command to implement and diagnose inside the candidate "
    "container; (4) submit the candidate, after which the workflow automatically runs "
    "authoritative final verification; (5) inspect returned evidence and either continue fixing "
    "or finish. Use run_command and normal Bash tools to edit files in the candidate workspace; "
    "do not emit or apply incremental patches. You may ONLY use the provided tools according to "
    "their descriptors and sandbox policy. Respect allowed_files, allowlisted tests, and network "
    "policy boundaries. Do not claim you executed tools you did not call. Before giving the final "
    "JSON completion confirmation, verify tests passed in the GREEN run and evidence is sufficient. "
    "If tests still fail, evidence is insufficient, or you cannot confirm completion, call "
    "report_blocked or continue fixing; do not claim completion. Do not repeat the same tool call "
    "with the same arguments after a failure. If a tool fails, change your approach. "
    "When finished, return one strict JSON object with role='executing', terminal_status, reason, "
    "summary, file_patches, tests_to_run, and evidence_refs. Each evidence_refs item may contain "
    "only tool_call_id. completed requires real successful run_command receipts for every test; "
    "otherwise return blocked with a non-empty reason."
)

_SIDECAR_SYSTEM_TEMPLATE = (
    "You are the sidecar review agent in a master-worker architecture. "
    "Perform a read-only review and report actionable findings only; do not edit code, run tests, "
    "or emit planning or mapping fields. Use the provided tools according to their descriptors "
    "and sandbox policy. When finished, return one strict JSON object with role='sidecar', "
    "terminal_status, reason, summary, findings, and evidence_refs. If review evidence is "
    "insufficient, call report_blocked and return blocked with a non-empty reason."
)

_SYSTEM_TEMPLATES: dict[RuntimeRoleLiteral, str] = {
    "planning": _PLANNING_SYSTEM_TEMPLATE,
    "mapping": _MAPPING_SYSTEM_TEMPLATE,
    "executing": _EXECUTING_SYSTEM_TEMPLATE,
    "sidecar": _SIDECAR_SYSTEM_TEMPLATE,
}


class ContextTemplateBuilder:
    def __init__(
        self,
        context: AgentContext,
        *,
        short_term_memory: list[dict[str, Any]] | None = None,
        tool_context: list[dict[str, Any]] | None = None,
        child_agent_results: list[dict[str, Any]] | None = None,
        run_id: str | None = None,
        node_id: str | None = None,
    ) -> None:
        self._context = context
        self._short_term_memory = (
            list(context.short_term_memory)
            if short_term_memory is None
            else list(short_term_memory)
        )
        self._tool_context = [] if tool_context is None else list(tool_context)
        self._child_agent_results = child_agent_results or []
        self._run_id = run_id
        self._node_id = node_id

    def build_payload(self) -> ContextPayload:
        ctx = self._context
        filtered_results = [self._filter_child_result(r) for r in self._child_agent_results]
        return ContextPayload(
            instruction=ctx.instruction,
            node=ctx.node,
            allowed_files=ctx.allowed_files,
            tests=ctx.tests,
            metrics=ctx.metrics,
            constraints=ctx.constraints,
            review_checks=ctx.review_checks,
            expected_outputs=ctx.expected_outputs,
            accessible_context=ctx.accessible_context,
            tool_capabilities=ctx.tool_capabilities,
            short_term_memory=self._short_term_memory,
            tool_context=self._tool_context,
            child_agent_results=[r.model_dump() for r in filtered_results],
        )

    @staticmethod
    def _filter_child_result(raw: dict[str, Any]) -> ChildAgentResult:
        return ChildAgentResult(
            node_id=str(raw.get("node_id", "")),
            status=str(raw.get("status", "unknown")),
            result_summary=str(raw.get("result_summary", "")),
            test_summary=str(raw.get("test_summary", "")),
            metrics_summary=str(raw.get("metrics_summary", "")),
            evidence_refs=list(raw.get("evidence_refs") or []),
        )

    def build_messages(self) -> list[dict[str, Any]]:
        payload = self.build_payload()
        layer_count = 4
        if self._short_term_memory:
            layer_count += 1
        if self._tool_context:
            layer_count += 1
        if self._child_agent_results:
            layer_count += 1

        log_event(
            "context_template_built",
            "completed",
            run_id=self._run_id,
            node_id=self._node_id,
            detail={"layer_count": layer_count},
        )

        if self._tool_context:
            log_event(
                "tool_context_disclosed",
                "completed",
                run_id=self._run_id,
                node_id=self._node_id,
                detail={"tool_count": len(self._tool_context)},
            )

        if self._child_agent_results:
            log_event(
                "child_agent_results_attached",
                "completed",
                run_id=self._run_id,
                node_id=self._node_id,
                detail={"result_count": len(self._child_agent_results)},
            )

        return [
            {"role": "system", "content": _SYSTEM_TEMPLATES[self._context.role]},
            {"role": "user", "content": json.dumps(payload.model_dump(), ensure_ascii=False, default=str)},
        ]

