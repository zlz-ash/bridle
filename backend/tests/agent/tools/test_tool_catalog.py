from __future__ import annotations

import pytest
from pydantic import ValidationError

from bridle.agent.tools.catalog import (
    BASE_TOOL_NAMES,
    TOOL_DEFINITIONS,
    TOOL_DEFINITIONS_BY_NAME,
    AwaitChildResultArguments,
    DispatchChildAgentArguments,
    ExecutePlanNodeArguments,
    ProposeSemanticAnnotationArguments,
    ReadProjectMapArguments,
    ReportBlockedArguments,
    RunCommandArguments,
    build_openai_function_tools,
)
from bridle.features.project_map.patch_schemas import PlanPatchSchema

EXPECTED_TOOL_NAMES = (
    "run_command",
    "report_blocked",
    "read_project_map",
    "patch_plan_nodes",
    "execute_plan_node",
    "propose_semantic_annotation",
    "dispatch_child_agent",
    "await_child_result",
)


def _schema_by_name() -> dict[str, dict]:
    return {
        item["function"]["name"]: item["function"]
        for item in build_openai_function_tools(TOOL_DEFINITIONS)
    }


def test_catalog_has_one_ordered_definition_for_each_production_tool() -> None:
    assert tuple(definition.name for definition in TOOL_DEFINITIONS) == EXPECTED_TOOL_NAMES
    assert tuple(TOOL_DEFINITIONS_BY_NAME) == EXPECTED_TOOL_NAMES
    assert BASE_TOOL_NAMES == ("run_command", "report_blocked")


def test_openai_function_schema_comes_from_catalog_without_strict() -> None:
    schemas = _schema_by_name()

    assert tuple(schemas) == EXPECTED_TOOL_NAMES
    for definition in TOOL_DEFINITIONS:
        function = schemas[definition.name]
        assert function["description"] == definition.descriptor.purpose
        assert function["parameters"]["type"] == "object"
        assert "strict" not in function
        assert function["parameters"]["additionalProperties"] is False


def test_generic_schema_builder_does_not_accept_strict_configuration() -> None:
    with pytest.raises(TypeError, match="strict"):
        build_openai_function_tools(TOOL_DEFINITIONS, strict=True)  # type: ignore[call-arg]


@pytest.mark.parametrize("value", [None, 7, "", "   "])
def test_run_command_rejects_missing_non_string_or_blank_command(value: object) -> None:
    payload = {} if value is None else {"command": value}

    with pytest.raises(ValidationError):
        RunCommandArguments.model_validate(payload)


def test_run_command_preserves_valid_command_whitespace_and_rejects_extra_fields() -> None:
    command = "  python -V  "

    assert RunCommandArguments.model_validate({"command": command}).command == command
    with pytest.raises(ValidationError):
        RunCommandArguments.model_validate({"command": command, "authority": "formal"})


def test_report_blocked_defaults_evidence_to_none_and_trims_reason() -> None:
    arguments = ReportBlockedArguments.model_validate({"reason": "  dependency missing  "})

    assert arguments.model_dump() == {
        "reason": "dependency missing",
        "evidence": None,
    }


def test_read_project_map_defaults_and_clamps_existing_bounds() -> None:
    defaults = ReadProjectMapArguments.model_validate({})
    bounded = ReadProjectMapArguments.model_validate(
        {"mode": "subgraph", "limit": 999, "depth": -3}
    )

    assert defaults.mode == "overview"
    assert defaults.limit == 50
    assert defaults.depth == 1
    assert bounded.limit == 200
    assert bounded.depth == 0


def test_read_project_map_execution_requires_and_normalizes_wait_id() -> None:
    with pytest.raises(ValidationError, match="wait_id"):
        ReadProjectMapArguments.model_validate({"mode": "execution"})

    arguments = ReadProjectMapArguments.model_validate(
        {"mode": "execution", "wait_id": "  wait-1  "}
    )
    assert arguments.wait_id == "wait-1"


def test_patch_plan_nodes_reuses_real_schema_and_preserves_nested_extra_policy() -> None:
    definition = TOOL_DEFINITIONS_BY_NAME["patch_plan_nodes"]
    assert definition.arguments_model is PlanPatchSchema

    with pytest.raises(ValidationError):
        PlanPatchSchema.model_validate({"unexpected": True})

    patch = PlanPatchSchema.model_validate(
        {
            "add_nodes": [
                {
                    "id": "node-1",
                    "title": "Title",
                    "goal": "Goal",
                    "compatible_extension": True,
                }
            ]
        }
    )
    assert patch.add_nodes[0].model_extra == {"compatible_extension": True}

    parameters = _schema_by_name()["patch_plan_nodes"]["parameters"]
    assert parameters["additionalProperties"] is False
    assert parameters["$defs"]["PlanNodePatchSchema"]["additionalProperties"] is True
    assert {"id", "title", "goal"} <= set(
        parameters["$defs"]["PlanNodePatchSchema"]["properties"]
    )


def test_dispatch_child_agent_defaults_target_role_and_rejects_unknown_role() -> None:
    arguments = DispatchChildAgentArguments.model_validate({"node_id": "  node-1  "})
    sidecar = DispatchChildAgentArguments.model_validate(
        {"node_id": "node-2", "target_role": "sidecar"}
    )

    assert arguments.model_dump() == {
        "node_id": "node-1",
        "target_role": "mapping",
    }
    assert sidecar.model_dump() == {
        "node_id": "node-2",
        "target_role": "sidecar",
    }
    with pytest.raises(ValidationError):
        DispatchChildAgentArguments.model_validate(
            {"node_id": "node-1", "target_role": "reviewing"}
        )


def test_await_child_result_requires_and_trims_attempt_id() -> None:
    arguments = AwaitChildResultArguments.model_validate(
        {"attempt_id": "  attempt-1  "}
    )

    assert arguments.attempt_id == "attempt-1"
    with pytest.raises(ValidationError):
        AwaitChildResultArguments.model_validate({"attempt_id": "   "})


def test_annotation_applies_defaults_bounds_and_mapping_seed_contract() -> None:
    arguments = ProposeSemanticAnnotationArguments.model_validate(
        {
            "source_id": "entity-1",
            "summary": "Observed dependency",
            "file_hash": "abc123",
            "seed_id": "seed-1",
        }
    )

    assert arguments.evidence == {}
    assert arguments.model == "agent"
    assert arguments.confidence == 0.0
    assert arguments.risk == "low"
    with pytest.raises(ValidationError):
        ProposeSemanticAnnotationArguments.model_validate(
            {
                "source_id": "entity-1",
                "summary": "Observed dependency",
                "file_hash": "abc123",
                "seed_id": "seed-1",
                "confidence": 1.01,
            }
        )
    with pytest.raises(ValidationError):
        ProposeSemanticAnnotationArguments.model_validate(
            {
                "source_id": "entity-1",
                "summary": "Observed dependency",
                "file_hash": "abc123",
            }
        )


def test_execute_plan_node_requires_and_trims_non_empty_node_id() -> None:
    assert ExecutePlanNodeArguments.model_validate(
        {"node_id": "  node-1  "}
    ).node_id == "node-1"
    with pytest.raises(ValidationError):
        ExecutePlanNodeArguments.model_validate({"node_id": "   "})
