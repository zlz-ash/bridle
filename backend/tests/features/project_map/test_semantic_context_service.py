"""Token-adaptive semantic context planning over the complete fact index."""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from bridle.features.project_map.semantic_context_service import (
    SemanticContextBatch,
    SemanticContextService,
    SemanticCoverageError,
    TokenBudget,
)


def _entity(index: int, *, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": f"entity-{index:04d}",
        "path": f"pkg_{index // 20}/module_{index // 5}.py::symbol_{index}",
        "kind": "function",
        "name": f"symbol_{index}",
        "parent_id": f"file-{index // 5:04d}",
        "payload": payload or {
            "signature": f"symbol_{index}(value: int) -> int",
            "docstring": "Return one deterministic value.",
        },
    }


class _PagedFactStore:
    def __init__(
        self,
        entities: list[dict[str, Any]],
        relations: list[dict[str, Any]] | None = None,
        blind_spots: list[dict[str, Any]] | None = None,
        *,
        events: list[str] | None = None,
    ) -> None:
        self.entities = entities
        self.relations = relations or []
        self.blind_spots = blind_spots or []
        self.events = events if events is not None else []

    @staticmethod
    def _page(
        items: list[dict[str, Any]],
        cursor: str | None,
        limit: int,
    ) -> dict[str, Any]:
        start = int(cursor or 0)
        page = items[start : start + limit]
        next_offset = start + len(page)
        next_cursor = str(next_offset) if next_offset < len(items) else None
        return {
            "items": page,
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
        }

    def list_code_entities(self, *, cursor: str | None, limit: int) -> dict[str, Any]:
        self.events.append(f"entities:{cursor or 'start'}")
        return self._page(self.entities, cursor, limit)

    def list_code_relations(
        self,
        *,
        cursor: str | None,
        limit: int,
        kinds: list[str] | None = None,
    ) -> dict[str, Any]:
        del kinds
        self.events.append(f"relations:{cursor or 'start'}")
        return self._page(self.relations, cursor, limit)

    def list_blind_spots(self, *, cursor: str | None, limit: int) -> dict[str, Any]:
        self.events.append(f"blind_spots:{cursor or 'start'}")
        return self._page(self.blind_spots, cursor, limit)


def _json_token_counter(events: list[str] | None = None) -> Callable[[str], int]:
    def count(payload: str) -> int:
        if events is not None:
            events.append("count")
        return max(1, len(payload.encode("utf-8")) // 4)

    return count


def _budget(context: int) -> TokenBudget:
    return TokenBudget(
        model_context_tokens=context,
        fixed_prompt_tokens=256,
        output_reserve_tokens=512,
        safety_margin_tokens=256,
    )


def _assert_complete_batch_token_count(
    batch: SemanticContextBatch,
    available_tokens: int,
) -> None:
    serialized = json.dumps(
        batch.semantic_batch_payload(available_tokens=available_tokens),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    assert batch.payload_token_count == _json_token_counter()(serialized)
    assert batch.payload_token_count <= available_tokens


def test_fact_plan_reads_every_cursor_before_planning_and_preserves_ids() -> None:
    events: list[str] = []
    entities = [_entity(index) for index in range(7)]
    relations = [
        {
            "source_id": entities[index]["id"],
            "target_id": entities[index + 1]["id"],
            "kind": "calls",
            "payload": {"line": index + 1},
        }
        for index in range(6)
    ]
    store = _PagedFactStore(entities, relations, events=events)
    service = SemanticContextService(
        page_size=2,
        token_counter=_json_token_counter(events),
    )

    plan = service.plan_facts(store, _budget(4096))

    first_count = events.index("count")
    assert events[:first_count] == [
        "entities:start",
        "entities:2",
        "entities:4",
        "entities:6",
        "relations:start",
        "relations:2",
        "relations:4",
        "blind_spots:start",
    ]
    assert set(plan.covered_entity_ids) == {item["id"] for item in entities}
    assert len(plan.covered_entity_ids) == len(entities)
    for batch in plan.leaf_batches:
        _assert_complete_batch_token_count(batch, plan.available_tokens)


def test_fact_plan_pages_and_attaches_every_blind_spot_exactly_once() -> None:
    entities = [_entity(index) for index in range(7)]
    blind_spots = [
        {
            "id": f"blind-{index:04d}",
            "kind": "dynamic_reference",
            "file_path": entities[index]["path"].split("::", 1)[0],
            "range": {"start_line": index + 1, "end_line": index + 1},
            "detail": {"expression": f"dynamic_{index}"},
            "source": "static",
            "status": "open",
        }
        for index in range(7)
    ]
    events: list[str] = []
    service = SemanticContextService(
        page_size=2,
        token_counter=_json_token_counter(events),
    )

    plan = service.plan_facts(
        _PagedFactStore(entities, blind_spots=blind_spots, events=events),
        _budget(2048),
    )

    first_count = events.index("count")
    assert events[:first_count][-4:] == [
        "blind_spots:start",
        "blind_spots:2",
        "blind_spots:4",
        "blind_spots:6",
    ]
    attached_ids = [
        str(spot["id"])
        for batch in plan.leaf_batches
        for spot in batch.payload.get("blind_spots", [])
    ]
    assert sorted(attached_ids) == [spot["id"] for spot in blind_spots]
    assert len(attached_ids) == len(set(attached_ids))
    assert plan.covered_blind_spot_ids == tuple(spot["id"] for spot in blind_spots)
    for batch in plan.leaf_batches:
        _assert_complete_batch_token_count(batch, plan.available_tokens)


def test_fact_plan_fails_when_blind_spot_has_no_indexed_file_owner() -> None:
    service = SemanticContextService(token_counter=_json_token_counter())
    orphan = {
        "id": "blind-orphan",
        "kind": "dynamic_reference",
        "file_path": "missing.py",
        "range": {},
        "detail": {},
        "source": "static",
        "status": "open",
    }

    with pytest.raises(ValueError, match="blind-orphan"):
        service.plan_facts(
            _PagedFactStore([_entity(1)], blind_spots=[orphan]),
            _budget(4096),
        )


@pytest.mark.parametrize("context", [4096, 8192, 32768])
def test_fact_plan_adapts_to_model_context_without_entity_limits(context: int) -> None:
    entities = [_entity(index) for index in range(244)]
    store = _PagedFactStore(entities)
    service = SemanticContextService(page_size=37, token_counter=_json_token_counter())

    plan = service.plan_facts(store, _budget(context))

    assert set(plan.covered_entity_ids) == {item["id"] for item in entities}
    for batch in plan.leaf_batches:
        _assert_complete_batch_token_count(batch, plan.available_tokens)
    assert not any("h11" in json.dumps(batch.payload).lower() for batch in plan.leaf_batches)


def test_smaller_context_increases_natural_split_depth_without_losing_facts() -> None:
    entities = [_entity(index) for index in range(244)]
    service = SemanticContextService(page_size=31, token_counter=_json_token_counter())

    plans = [
        service.plan_facts(_PagedFactStore(entities), _budget(context))
        for context in (4096, 8192, 32768)
    ]

    assert [len(plan.leaf_batches) for plan in plans] == sorted(
        (len(plan.leaf_batches) for plan in plans),
        reverse=True,
    )
    assert [set(plan.covered_entity_ids) for plan in plans] == [
        {item["id"] for item in entities}
    ] * 3
    assert max(batch.depth for batch in plans[0].leaf_batches) >= max(
        batch.depth for batch in plans[-1].leaf_batches
    )


def test_oversized_symbol_splits_to_source_ranges_and_remains_traceable() -> None:
    huge = _entity(
        1,
        payload={
            "signature": "huge(value: str) -> str",
            "docstring": "A deliberately oversized symbol.",
            "source": "\n".join(f"line_{index} = value" for index in range(3000)),
        },
    )
    service = SemanticContextService(page_size=10, token_counter=_json_token_counter())

    plan = service.plan_facts(_PagedFactStore([huge]), _budget(2048))

    assert plan.covered_entity_ids == (huge["id"],)
    assert len(plan.leaf_batches) > 1
    assert all(batch.payload_token_count <= plan.available_tokens for batch in plan.leaf_batches)
    assert all(huge["id"] in batch.entity_ids for batch in plan.leaf_batches)
    assert any(batch.split_reason == "source_range" for batch in plan.leaf_batches)
    assert all(batch.parent_batch_id for batch in plan.leaf_batches)


def test_reduction_uses_the_same_budget_recursively() -> None:
    service = SemanticContextService(token_counter=_json_token_counter())
    outputs = [
        {
            "batch_id": f"leaf-{index}",
            "entity_ids": [f"entity-{index}"],
            "summary": (f"summary-{index}-" * 90),
        }
        for index in range(18)
    ]

    plan = service.plan_reduction(outputs, _budget(2048))

    assert len(plan.levels) >= 2
    assert len(plan.levels[-1]) == 1
    assert all(
        batch.payload_token_count <= plan.available_tokens
        for level in plan.levels
        for batch in level
    )
    for level in plan.levels:
        for batch in level:
            _assert_complete_batch_token_count(batch, plan.available_tokens)
    assert all(
        batch.parent_batch_id is not None
        for level in plan.levels[:-1]
        for batch in level
    )
    assert set(plan.covered_entity_ids) == {f"entity-{index}" for index in range(18)}


def test_reduction_planning_returns_when_entity_ids_prevent_batch_count_progress() -> None:
    service = SemanticContextService(token_counter=_json_token_counter())
    outputs = [
        {
            "batch_id": f"leaf-{index}",
            "entity_ids": [
                f"entity-{index}-{member}-" + "x" * 36
                for member in range(32)
            ],
            "summary": {"module_groups": []},
        }
        for index in range(4)
    ]

    plan = service.plan_reduction(outputs, _budget(2048))

    assert len(plan.levels) == 1
    assert len(plan.levels[0]) == len(outputs)
    for batch in plan.levels[0]:
        _assert_complete_batch_token_count(batch, plan.available_tokens)


@pytest.mark.parametrize(
    ("assignments", "missing", "duplicates"),
    [
        ([{"member_ids": ["entity-1"]}], ("entity-2",), ()),
        (
            [
                {"member_ids": ["entity-1", "entity-2"]},
                {"member_ids": ["entity-2"]},
            ],
            (),
            ("entity-2",),
        ),
    ],
)
def test_coverage_mismatch_fails_closed(
    assignments: list[dict[str, list[str]]],
    missing: tuple[str, ...],
    duplicates: tuple[str, ...],
) -> None:
    service = SemanticContextService(token_counter=_json_token_counter())

    with pytest.raises(SemanticCoverageError) as caught:
        service.validate_coverage(
            expected_entity_ids=["entity-1", "entity-2"],
            assignments=assignments,
        )

    assert caught.value.missing_ids == missing
    assert caught.value.duplicate_ids == duplicates
