"""Tests for context template builder."""
from __future__ import annotations

import json
import re

import pytest

from bridle.agent.context import template as context_template
from bridle.agent.context.template import ContextTemplateBuilder
from bridle.agent.context.types import ContextPayload
from bridle.agent.runtime.schemas import AgentContext
from bridle.agent.tools.catalog import BASE_TOOL_NAMES, TOOL_DEFINITIONS


def _minimal_ctx(**overrides) -> AgentContext:
    base = {
        "role": "executing",
        "instruction": "Implement feature X",
        "node": {"id": "n1", "title": "Node 1", "goal": "Do X"},
        "allowed_files": ["src/a.py"],
        "tests": ["pytest"],
        "metrics": {},
        "constraints": {},
        "review_checks": [],
        "expected_outputs": {},
        "accessible_context": {},
        "tool_capabilities": {},
    }
    base.update(overrides)
    return AgentContext(**base)


class TestContextTemplateBuilder:
    def test_system_message_contains_architecture(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        messages = builder.build_messages()
        system = messages[0]
        assert system["role"] == "system"
        content = system["content"]
        assert "agent" in content.lower()
        assert "implement" in content.lower() or "execute" in content.lower()
        assert "test" in content.lower()

    def test_system_message_describes_execution_order(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        messages = builder.build_messages()
        lowered = messages[0]["content"].lower()
        assert "write the test" in lowered
        assert "authoritative red verification" in lowered
        assert "implement" in lowered
        assert "authoritative final verification" in lowered
        assert "inspect returned evidence" in lowered
        assert "completion confirmation" in lowered
        assert "report_blocked" in lowered

    def test_planning_system_message_describes_three_project_map_layers(self) -> None:
        ctx = _minimal_ctx(role="planning")
        system = ContextTemplateBuilder(ctx).build_messages()[0]["content"].lower()

        assert "plan layer" in system
        assert "semantic layer" in system
        assert "code layer" in system
        assert "concrete file, type, function, or variable" in system
        assert "read_project_map" in system

    def test_planning_system_message_defines_project_capability_nodes(self) -> None:
        ctx = _minimal_ctx(role="planning")
        system = ContextTemplateBuilder(ctx).build_messages()[0]["content"]
        guidance = getattr(context_template, "_PLANNING_CAPABILITY_NODE_GUIDANCE", None)
        expected = (
            "Write plan nodes to translate the user's requested change into project capabilities "
            "or features that the project is intended to provide, and persist them as confirmable, "
            "acceptable, and traceable semantic anchors in the project map. A node title names the "
            "intended capability; its goal explains why the capability is needed, its expected "
            "behavior, affected scope, and observable completion result. Dependencies express only "
            "genuine ordering or reliance between project capabilities. Determine node count and "
            "granularity from the current project's needs. Organize the analysis, implementation, "
            "tests, verification, and review needed to deliver a capability around that capability "
            "instead of creating them as project feature nodes. "
        )

        assert guidance == expected
        assert system.count(expected) == 1
        assert "example" not in expected.lower()
        assert re.search(r"\b(?:one|two|three|\d+)\s+(?:plan\s+)?nodes?\b", expected.lower()) is None

    def test_planning_system_message_locks_terminal_protocol(self) -> None:
        ctx = _minimal_ctx(role="planning")
        system = ContextTemplateBuilder(ctx).build_messages()[0]["content"].lower()

        for field in (
            "role='planning'",
            "terminal_status",
            "reason",
            "summary",
            "orchestration_summary",
            "child_attempt_ids",
        ):
            assert field in system
        assert "use completed only when orchestration is genuinely complete" in system
        assert "report_blocked" in system
        assert "return blocked with a non-empty reason" in system

    def test_planning_system_message_routes_children_by_final_deliverable(self) -> None:
        ctx = _minimal_ctx(role="planning")
        system = ContextTemplateBuilder(ctx).build_messages()[0]["content"].lower()

        assert "final deliverable" in system
        assert "semantic map" in system
        assert "blind-spot evidence" in system
        assert "use mapping" in system
        assert "code diagnosis needed to implement a change" in system
        assert "use executing" in system
        assert "independent read-only review" in system
        assert "use sidecar" in system
        assert "vague verbs" in system
        assert "generic research role or fallback" in system

    def test_user_payload_contains_context_layers(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        messages = builder.build_messages()
        user_msg = messages[1]
        assert user_msg["role"] == "user"
        payload = json.loads(user_msg["content"])
        assert "instruction" in payload
        assert "node" in payload
        assert "short_term_memory" in payload
        assert "tool_context" in payload
        assert "long_term_memory" not in payload
        assert "rag" not in payload

    def test_user_payload_preserves_original_fields(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        messages = builder.build_messages()
        payload = json.loads(messages[1]["content"])
        assert payload["instruction"] == "Implement feature X"
        assert payload["node"]["id"] == "n1"
        assert payload["allowed_files"] == ["src/a.py"]

    def test_short_term_memory_default_empty(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        messages = builder.build_messages()
        payload = json.loads(messages[1]["content"])
        assert payload["short_term_memory"] == []

    def test_tool_context_default_empty_without_authorized_registry_snapshot(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        messages = builder.build_messages()
        payload = json.loads(messages[1]["content"])
        assert payload["tool_context"] == []

    def test_tool_context_explicit_override_replaces_default(self) -> None:
        ctx = _minimal_ctx()
        custom = [{"name": "custom_tool", "purpose": "Custom"}]
        builder = ContextTemplateBuilder(ctx, tool_context=custom)
        payload = builder.build_payload()
        assert len(payload.tool_context) == 1
        assert payload.tool_context[0]["name"] == "custom_tool"

    def test_build_payload_returns_structured_object(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        payload = builder.build_payload()
        assert isinstance(payload, ContextPayload)
        assert payload.instruction == "Implement feature X"
        assert not hasattr(payload, "long_term_memory")
        assert not hasattr(payload, "rag")

    def test_context_renders_only_one_short_term_memory_entry(self) -> None:
        ctx = _minimal_ctx(
            accessible_context={
                "project": {"name": "demo"},
                "skills": ["pytest"],
                "session_role": "parent",
            }
        )
        builder = ContextTemplateBuilder(
            ctx,
            short_term_memory=[
                {"role": "system", "content": "[compacted] prior work"},
                {"role": "user", "content": "latest request"},
            ],
            child_agent_results=[
                {
                    "node_id": "n2",
                    "status": "completed",
                    "result_summary": "done",
                }
            ],
        )

        payload = json.loads(builder.build_messages()[1]["content"])

        assert list(key for key in payload if key == "short_term_memory") == [
            "short_term_memory"
        ]
        assert payload["accessible_context"]["project"]["name"] == "demo"
        assert payload["accessible_context"]["skills"] == ["pytest"]
        assert payload["accessible_context"]["session_role"] == "parent"
        assert payload["child_agent_results"][0]["node_id"] == "n2"
        assert "long_term_memory" not in payload
        assert "rag" not in payload

    def test_proposal_output_format_in_system(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        messages = builder.build_messages()
        content = messages[0]["content"]
        assert "summary" in content
        assert "tests_to_run" in content
        assert "file_patches" in content


class TestContextTemplateBuilderWithMemory:
    def test_short_term_memory_injected(self) -> None:
        ctx = _minimal_ctx()
        memory = [{"role": "user", "content": "previous instruction"}]
        builder = ContextTemplateBuilder(ctx, short_term_memory=memory)
        messages = builder.build_messages()
        payload = json.loads(messages[1]["content"])
        assert len(payload["short_term_memory"]) == 1
        assert payload["short_term_memory"][0]["content"] == "previous instruction"

    def test_tool_context_injected(self) -> None:
        ctx = _minimal_ctx()
        tool_ctx = [{"name": "run_command", "purpose": "Read files"}]
        builder = ContextTemplateBuilder(ctx, tool_context=tool_ctx)
        messages = builder.build_messages()
        payload = json.loads(messages[1]["content"])
        assert len(payload["tool_context"]) == 1
        assert payload["tool_context"][0]["name"] == "run_command"

    def test_child_agent_results_default_empty(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        payload = builder.build_payload()
        assert payload.child_agent_results == []

    def test_child_agent_results_injected(self) -> None:
        ctx = _minimal_ctx()
        results = [
            {
                "node_id": "n2",
                "status": "completed",
                "result_summary": "Done",
                "test_summary": "2/2 passed",
                "metrics_summary": "1/1 ok",
            },
        ]
        builder = ContextTemplateBuilder(ctx, child_agent_results=results)
        messages = builder.build_messages()
        payload = json.loads(messages[1]["content"])
        assert len(payload["child_agent_results"]) == 1
        assert payload["child_agent_results"][0]["node_id"] == "n2"
        assert payload["child_agent_results"][0]["status"] == "completed"

    def test_child_agent_results_pending_node(self) -> None:
        ctx = _minimal_ctx()
        results = [
            {"node_id": "n3", "status": "pending", "result_summary": "", "test_summary": "", "metrics_summary": ""},
        ]
        builder = ContextTemplateBuilder(ctx, child_agent_results=results)
        payload = builder.build_payload()
        assert payload.child_agent_results[0]["status"] == "pending"

    def test_child_agent_results_only_summary_no_raw(self) -> None:
        ctx = _minimal_ctx()
        results = [
            {
                "node_id": "n2",
                "status": "completed",
                "result_summary": "Done",
                "test_summary": "2/2 passed",
                "metrics_summary": "1/1 ok",
                "raw_patch": "should not appear",
                "full_log": "should not appear",
            },
        ]
        builder = ContextTemplateBuilder(ctx, child_agent_results=results)
        messages = builder.build_messages()
        payload_str = messages[1]["content"]
        assert "raw_patch" not in payload_str
        assert "full_log" not in payload_str


class TestContextTemplateBuilderLogEvents:
    def test_build_emits_context_template_built(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        caplog.set_level(logging.INFO, logger="bridle")
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx, run_id="r1", node_id="n1")
        builder.build_messages()
        events = [
            r for r in caplog.records
            if getattr(r, "action", None) == "context_template_built"
        ]
        assert len(events) == 1
        detail = getattr(events[0], "detail", {})
        assert detail.get("layer_count") is not None

    def test_build_with_tool_context_emits_tool_context_disclosed(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        caplog.set_level(logging.INFO, logger="bridle")
        ctx = _minimal_ctx()
        descriptors = [definition.descriptor for definition in TOOL_DEFINITIONS[:2]]
        tool_dicts = [d.model_dump() for d in descriptors]
        builder = ContextTemplateBuilder(ctx, tool_context=tool_dicts, run_id="r1", node_id="n1")
        builder.build_messages()
        events = [
            r for r in caplog.records
            if getattr(r, "action", None) == "tool_context_disclosed"
        ]
        assert len(events) == 1
        detail = getattr(events[0], "detail", {})
        assert detail.get("tool_count") == len(tool_dicts)
        assert "stdout" not in json.dumps(detail)
        assert "stderr" not in json.dumps(detail)

    def test_build_with_child_results_emits_child_agent_results_attached(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import logging

        caplog.set_level(logging.INFO, logger="bridle")
        ctx = _minimal_ctx()
        results = [{"node_id": "n2", "status": "completed", "result_summary": "Done"}]
        builder = ContextTemplateBuilder(ctx, child_agent_results=results, run_id="r1", node_id="n1")
        builder.build_messages()
        events = [
            r for r in caplog.records
            if getattr(r, "action", None) == "child_agent_results_attached"
        ]
        assert len(events) == 1
        detail = getattr(events[0], "detail", {})
        assert detail.get("result_count") == 1
        assert "stdout" not in json.dumps(detail)
        assert "stderr" not in json.dumps(detail)
        assert "raw_patch" not in json.dumps(detail)


class TestToolContextDisclosure:
    def test_each_catalog_descriptor_has_standard_fields(self) -> None:
        descriptors = [definition.descriptor for definition in TOOL_DEFINITIONS]
        for d in descriptors:
            assert d.name
            assert d.purpose
            assert d.when_to_use
            assert d.input_summary
            assert d.output_summary
            assert d.constraints

    def test_base_tool_names_are_the_catalog_prefix(self) -> None:
        assert tuple(definition.name for definition in TOOL_DEFINITIONS[:2]) == BASE_TOOL_NAMES

    def test_catalog_descriptors_do_not_leak_raw_results(self) -> None:
        descriptors = [definition.descriptor for definition in TOOL_DEFINITIONS]
        for d in descriptors:
            dumped = d.model_dump()
            assert "stdout" not in dumped
            assert "stderr" not in dumped
            assert "raw_result" not in dumped
            assert "arguments" not in dumped

    def test_builder_with_tool_context_from_registry(self) -> None:
        ctx = _minimal_ctx()
        descriptors = [definition.descriptor for definition in TOOL_DEFINITIONS[:2]]
        tool_dicts = [d.model_dump() for d in descriptors]
        builder = ContextTemplateBuilder(ctx, tool_context=tool_dicts)
        messages = builder.build_messages()
        payload = json.loads(messages[1]["content"])
        assert len(payload["tool_context"]) == 2
        assert payload["tool_context"][0]["name"] == "run_command"

    def test_tool_context_is_minimal(self) -> None:
        assert BASE_TOOL_NAMES == ("run_command", "report_blocked")

    def test_system_message_contains_circuit_breaker_guidance(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        messages = builder.build_messages()
        content = messages[0]["content"].lower()
        assert "fail" in content or "repeat" in content or "change" in content

    def test_system_message_uses_generalized_tool_boundary(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        messages = builder.build_messages()
        content = messages[0]["content"].lower()
        assert "provided tools" in content
        assert "descriptor" in content
        assert "sandbox policy" in content

    def test_system_message_no_longer_lists_only_four_tools(self) -> None:
        ctx = _minimal_ctx()
        builder = ContextTemplateBuilder(ctx)
        messages = builder.build_messages()
        content = messages[0]["content"]
        old_four_tool_phrase = (
            "read allowed files, propose patches, "
            "run allowlisted tests, or report blocked status"
        )
        assert old_four_tool_phrase not in content

