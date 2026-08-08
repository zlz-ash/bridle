"""Token-adaptive semantic context planning over the complete fact index."""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

_REDUCTION_PARENT_TOKEN_PLACEHOLDER = "semantic-reduce-" + "0" * 20


class SemanticFactStore(Protocol):
    def list_code_entities(self, *, cursor: str | None, limit: int) -> dict[str, Any]: ...

    def list_code_relations(
        self,
        *,
        cursor: str | None,
        limit: int,
        kinds: list[str] | None = None,
    ) -> dict[str, Any]: ...

    def list_blind_spots(self, *, cursor: str | None, limit: int) -> dict[str, Any]: ...


@dataclass(frozen=True)
class TokenBudget:
    """One model call's actual input allowance."""

    model_context_tokens: int
    fixed_prompt_tokens: int
    output_reserve_tokens: int
    safety_margin_tokens: int

    @property
    def available_tokens(self) -> int:
        available = (
            self.model_context_tokens
            - self.fixed_prompt_tokens
            - self.output_reserve_tokens
            - self.safety_margin_tokens
        )
        if available <= 0:
            raise ValueError("Semantic context token budget has no input capacity")
        return available


@dataclass
class SemanticContextBatch:
    stage: str
    batch_id: str
    parent_batch_id: str | None
    depth: int
    entity_ids: tuple[str, ...]
    payload: dict[str, Any]
    payload_token_count: int
    split_reason: str | None

    def semantic_batch_payload(self, *, available_tokens: int) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "batch_id": self.batch_id,
            "parent_batch_id": self.parent_batch_id,
            "depth": self.depth,
            "entity_ids": list(self.entity_ids),
            "payload": self.payload,
            "payload_token_count": self.payload_token_count,
            "available_tokens": available_tokens,
        }


@dataclass(frozen=True)
class SemanticContextPlan:
    available_tokens: int
    leaf_batches: tuple[SemanticContextBatch, ...]
    covered_entity_ids: tuple[str, ...]
    covered_blind_spot_ids: tuple[str, ...]
    blind_spot_owners: tuple[tuple[str, str], ...]
    relation_count: int


@dataclass(frozen=True)
class SemanticReductionPlan:
    available_tokens: int
    levels: tuple[tuple[SemanticContextBatch, ...], ...]
    covered_entity_ids: tuple[str, ...]


@dataclass(frozen=True)
class SemanticCoverage:
    expected_ids: tuple[str, ...]
    covered_ids: tuple[str, ...]


class SemanticCoverageError(ValueError):
    """AI group membership did not cover the immutable fact ID set exactly once."""

    def __init__(
        self,
        *,
        missing_ids: Iterable[str] = (),
        duplicate_ids: Iterable[str] = (),
        unexpected_ids: Iterable[str] = (),
    ) -> None:
        self.missing_ids = tuple(sorted(set(missing_ids)))
        self.duplicate_ids = tuple(sorted(set(duplicate_ids)))
        self.unexpected_ids = tuple(sorted(set(unexpected_ids)))
        detail = {
            "missing_ids": self.missing_ids,
            "duplicate_ids": self.duplicate_ids,
            "unexpected_ids": self.unexpected_ids,
        }
        super().__init__(f"semantic fact coverage mismatch: {json.dumps(detail)}")


def _estimated_tokens(payload: str) -> int:
    """Conservative dependency-free default; providers may inject an exact tokenizer."""
    return max(1, math.ceil(len(payload.encode("utf-8")) / 3))


def _stable_batch_id(kind: str, *parts: object) -> str:
    encoded = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return f"semantic-{kind}-{hashlib.sha256(encoded).hexdigest()[:20]}"


class SemanticContextService:
    """Read every fact, compact it, and plan budget-safe map/reduce calls."""

    def __init__(
        self,
        *,
        page_size: int = 100,
        token_counter: Callable[[str], int] | None = None,
        event_sink: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._page_size = max(1, page_size)
        self._token_counter = token_counter or _estimated_tokens
        self._event_sink = event_sink

    def plan_facts(
        self,
        store: SemanticFactStore,
        budget: TokenBudget,
        *,
        correlation_id: str = "",
        job_id: str = "",
    ) -> SemanticContextPlan:
        entities = self._read_all_entities(store, correlation_id=correlation_id, job_id=job_id)
        relations = self._read_all_relations(store, correlation_id=correlation_id, job_id=job_id)
        blind_spots = self._read_all_blind_spots(
            store,
            correlation_id=correlation_id,
            job_id=job_id,
        )
        available = budget.available_tokens
        self._emit(
            "semantic_context.budget",
            correlation_id=correlation_id,
            job_id=job_id,
            model_context=budget.model_context_tokens,
            fixed_prompt_tokens=budget.fixed_prompt_tokens,
            output_reserve_tokens=budget.output_reserve_tokens,
            safety_margin_tokens=budget.safety_margin_tokens,
            available_token=available,
        )

        cards = [self._compact_entity(entity) for entity in entities]
        expected_ids = tuple(str(card["id"]) for card in cards)
        if len(expected_ids) != len(set(expected_ids)):
            duplicates = [item for item, count in Counter(expected_ids).items() if count > 1]
            raise SemanticCoverageError(duplicate_ids=duplicates)
        blind_spots_by_owner = self._assign_blind_spot_owners(cards, blind_spots)
        blind_spot_owners = tuple(
            sorted(
                (str(spot["id"]), owner_id)
                for owner_id, owned_spots in blind_spots_by_owner.items()
                for spot in owned_spots
            )
        )
        expected_blind_spot_ids = tuple(sorted(str(item["id"]) for item in blind_spots))

        leaves: list[SemanticContextBatch] = []
        self._split_fact_cards(
            cards,
            relations,
            blind_spots_by_owner,
            available=available,
            depth=0,
            parent_batch_id=None,
            inherited_reason=None,
            leaves=leaves,
            correlation_id=correlation_id,
            job_id=job_id,
        )
        covered = tuple(sorted(set(expected_ids)))
        attached_blind_spot_ids = [
            str(spot["id"])
            for batch in leaves
            for spot in batch.payload.get("blind_spots", [])
        ]
        blind_spot_counts = Counter(attached_blind_spot_ids)
        missing_blind_spots = set(expected_blind_spot_ids) - set(blind_spot_counts)
        duplicate_blind_spots = {
            spot_id for spot_id, count in blind_spot_counts.items() if count > 1
        }
        unexpected_blind_spots = set(blind_spot_counts) - set(expected_blind_spot_ids)
        if missing_blind_spots or duplicate_blind_spots or unexpected_blind_spots:
            detail = {
                "missing_ids": sorted(missing_blind_spots),
                "duplicate_ids": sorted(duplicate_blind_spots),
                "unexpected_ids": sorted(unexpected_blind_spots),
            }
            raise ValueError(f"semantic blind spot coverage mismatch: {json.dumps(detail)}")
        self._emit(
            "semantic_context.coverage",
            correlation_id=correlation_id,
            job_id=job_id,
            expected_count=len(expected_ids),
            covered_count=len(covered),
            missing_ids=[],
            duplicate_ids=[],
            blind_spot_count=len(expected_blind_spot_ids),
            map_status="planned",
        )
        return SemanticContextPlan(
            available_tokens=available,
            leaf_batches=tuple(leaves),
            covered_entity_ids=covered,
            covered_blind_spot_ids=expected_blind_spot_ids,
            blind_spot_owners=blind_spot_owners,
            relation_count=len(relations),
        )

    def plan_reduction(
        self,
        outputs: Sequence[dict[str, Any]],
        budget: TokenBudget,
        *,
        correlation_id: str = "",
        job_id: str = "",
    ) -> SemanticReductionPlan:
        available = budget.available_tokens
        normalized = [self._normalize_reduction_output(item) for item in outputs]
        if not normalized:
            return SemanticReductionPlan(available, (), ())

        levels: list[list[SemanticContextBatch]] = []
        current = self._pack_reduction_items(
            normalized,
            available=available,
            depth=0,
            correlation_id=correlation_id,
            job_id=job_id,
        )
        levels.append(current)
        depth = 1
        while len(current) > 1:
            references = [
                {
                    "batch_id": child.batch_id,
                    "entity_ids": list(child.entity_ids),
                    "summary": {"result_from_batch": child.batch_id},
                }
                for child in current
            ]
            parents = self._pack_reduction_items(
                references,
                available=available,
                depth=depth,
                correlation_id=correlation_id,
                job_id=job_id,
            )
            if len(parents) >= len(current):
                break
            parent_by_child = {
                str(item["batch_id"]): parent.batch_id
                for parent in parents
                for item in parent.payload["items"]
            }
            for child in current:
                child.parent_batch_id = parent_by_child[child.batch_id]
                self._refresh_batch_token_count(child, available=available)
            levels.append(parents)
            current = parents
            depth += 1

        covered = tuple(sorted({entity_id for item in normalized for entity_id in item["entity_ids"]}))
        return SemanticReductionPlan(
            available_tokens=available,
            levels=tuple(tuple(level) for level in levels),
            covered_entity_ids=covered,
        )

    def validate_coverage(
        self,
        *,
        expected_entity_ids: Sequence[str],
        assignments: Sequence[dict[str, Any]],
    ) -> SemanticCoverage:
        expected = tuple(sorted(set(str(item) for item in expected_entity_ids)))
        counts: Counter[str] = Counter()
        for assignment in assignments:
            counts.update(str(item) for item in assignment.get("member_ids", []))
        expected_set = set(expected)
        missing = expected_set - set(counts)
        duplicates = {item for item, count in counts.items() if count > 1 and item in expected_set}
        unexpected = set(counts) - expected_set
        if missing or duplicates or unexpected:
            self._emit(
                "semantic_context.coverage",
                expected_count=len(expected),
                covered_count=len(counts),
                missing_ids=sorted(missing),
                duplicate_ids=sorted(duplicates),
                unexpected_ids=sorted(unexpected),
                map_status="failed",
                failure_stage="coverage_validation",
            )
            raise SemanticCoverageError(
                missing_ids=missing,
                duplicate_ids=duplicates,
                unexpected_ids=unexpected,
            )
        return SemanticCoverage(expected_ids=expected, covered_ids=tuple(sorted(counts)))

    def _read_all_entities(
        self,
        store: SemanticFactStore,
        *,
        correlation_id: str,
        job_id: str,
    ) -> list[dict[str, Any]]:
        return self._read_all_pages(
            "entities",
            lambda cursor: store.list_code_entities(cursor=cursor, limit=self._page_size),
            correlation_id=correlation_id,
            job_id=job_id,
        )

    def _read_all_relations(
        self,
        store: SemanticFactStore,
        *,
        correlation_id: str,
        job_id: str,
    ) -> list[dict[str, Any]]:
        return self._read_all_pages(
            "relations",
            lambda cursor: store.list_code_relations(
                cursor=cursor,
                limit=self._page_size,
                kinds=None,
            ),
            correlation_id=correlation_id,
            job_id=job_id,
        )

    def _read_all_blind_spots(
        self,
        store: SemanticFactStore,
        *,
        correlation_id: str,
        job_id: str,
    ) -> list[dict[str, Any]]:
        return self._read_all_pages(
            "blind_spots",
            lambda cursor: store.list_blind_spots(cursor=cursor, limit=self._page_size),
            correlation_id=correlation_id,
            job_id=job_id,
        )

    def _read_all_pages(
        self,
        kind: str,
        fetch: Callable[[str | None], dict[str, Any]],
        *,
        correlation_id: str,
        job_id: str,
    ) -> list[dict[str, Any]]:
        cursor: str | None = None
        seen_cursors: set[str] = set()
        result: list[dict[str, Any]] = []
        page_index = 0
        while True:
            page = fetch(cursor)
            items = page.get("items", [])
            if not isinstance(items, list):
                raise ValueError(f"semantic {kind} page items must be a list")
            result.extend(dict(item) for item in items)
            next_cursor = page.get("next_cursor")
            self._emit(
                "semantic_context.page",
                correlation_id=correlation_id,
                job_id=job_id,
                fact_kind=kind,
                page_index=page_index,
                cursor=cursor,
                item_count=len(items),
                next_cursor=next_cursor,
                pagination_complete=next_cursor is None,
            )
            if next_cursor is None:
                break
            next_cursor = str(next_cursor)
            if next_cursor in seen_cursors or next_cursor == cursor:
                raise ValueError(f"semantic {kind} pagination cursor did not advance")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
            page_index += 1
        return result

    @staticmethod
    def _compact_entity(entity: dict[str, Any]) -> dict[str, Any]:
        payload = entity.get("payload") if isinstance(entity.get("payload"), dict) else {}
        compact_payload = {
            key: payload[key]
            for key in (
                "signature",
                "docstring",
                "comments",
                "source",
                "start_line",
                "end_line",
                "evidence_ids",
            )
            if key in payload and payload[key] not in (None, "", [])
        }
        return {
            "id": str(entity.get("id", "")),
            "path": str(entity.get("path", "")),
            "kind": str(entity.get("kind", "unknown")),
            "name": str(entity.get("name", "")),
            "parent_id": entity.get("parent_id"),
            "payload": compact_payload,
        }

    @staticmethod
    def _compact_blind_spot(blind_spot: dict[str, Any], *, owner_entity_id: str) -> dict[str, Any]:
        return {
            "id": str(blind_spot.get("id", "")),
            "kind": str(blind_spot.get("kind", "unknown")),
            "file_path": str(blind_spot.get("file_path", "")),
            "range": blind_spot.get("range") if isinstance(blind_spot.get("range"), dict) else {},
            "detail": blind_spot.get("detail") if isinstance(blind_spot.get("detail"), dict) else {},
            "source": str(blind_spot.get("source", "")),
            "owner_entity_id": owner_entity_id,
        }

    def _assign_blind_spot_owners(
        self,
        cards: list[dict[str, Any]],
        blind_spots: list[dict[str, Any]],
    ) -> dict[str, list[dict[str, Any]]]:
        cards_by_file: dict[str, list[dict[str, Any]]] = {}
        for card in cards:
            file_path = self._normalized_file_path(str(card.get("path", "")))
            cards_by_file.setdefault(file_path, []).append(card)

        by_owner: dict[str, list[dict[str, Any]]] = {}
        orphan_ids: list[str] = []
        for blind_spot in blind_spots:
            file_path = self._normalized_file_path(str(blind_spot.get("file_path", "")))
            candidates = cards_by_file.get(file_path, [])
            if not candidates:
                orphan_ids.append(str(blind_spot.get("id", "")))
                continue
            owner = min(
                candidates,
                key=lambda card: (
                    0 if str(card.get("path", "")) == file_path else 1,
                    str(card.get("path", "")),
                    str(card.get("id", "")),
                ),
            )
            owner_id = str(owner["id"])
            by_owner.setdefault(owner_id, []).append(
                self._compact_blind_spot(blind_spot, owner_entity_id=owner_id)
            )
        if orphan_ids:
            raise ValueError(
                "semantic blind spots have no indexed file owner: "
                + json.dumps(sorted(orphan_ids))
            )
        return by_owner

    @staticmethod
    def _normalized_file_path(path: str) -> str:
        normalized = path.replace("\\", "/").split("::", 1)[0]
        return normalized.removeprefix("./")

    def _split_fact_cards(
        self,
        cards: list[dict[str, Any]],
        relations: list[dict[str, Any]],
        blind_spots_by_owner: dict[str, list[dict[str, Any]]],
        *,
        available: int,
        depth: int,
        parent_batch_id: str | None,
        inherited_reason: str | None,
        leaves: list[SemanticContextBatch],
        correlation_id: str,
        job_id: str,
    ) -> None:
        entity_ids = tuple(str(card["id"]) for card in cards)
        relevant = self._relations_for_ids(relations, set(entity_ids))
        owned_blind_spots = [
            spot
            for entity_id in entity_ids
            for spot in blind_spots_by_owner.get(entity_id, [])
        ]
        payload = {"kind": "fact_batch", "cards": cards, "relations": relevant}
        if owned_blind_spots:
            payload["blind_spots"] = owned_blind_spots
        batch_id = _stable_batch_id("facts", depth, entity_ids, parent_batch_id)
        token_count = self._planned_batch_token_count(
            stage="facts",
            batch_id=batch_id,
            parent_batch_id=parent_batch_id,
            depth=depth,
            entity_ids=entity_ids,
            payload=payload,
            available=available,
        )
        if token_count <= available:
            leaves.append(
                self._batch(
                    stage="facts",
                    batch_id=batch_id,
                    parent_batch_id=parent_batch_id,
                    depth=depth,
                    entity_ids=entity_ids,
                    payload=payload,
                    split_reason=inherited_reason,
                    correlation_id=correlation_id,
                    job_id=job_id,
                    available=available,
                )
            )
            return
        if len(cards) == 1:
            leaves.extend(
                self._split_single_card(
                    cards[0],
                    relevant,
                    owned_blind_spots,
                    available=available,
                    depth=depth + 1,
                    parent_batch_id=batch_id,
                    correlation_id=correlation_id,
                    job_id=job_id,
                )
            )
            return

        split_at = len(cards) // 2
        reason = self._fact_split_reason(cards)
        self._emit(
            "semantic_context.split",
            correlation_id=correlation_id,
            job_id=job_id,
            batch_id=batch_id,
            parent_batch_id=parent_batch_id,
            depth=depth,
            batch_range=[entity_ids[0], entity_ids[-1]],
            payload_token=token_count,
            available_token=available,
            split_reason=reason,
            child_count=2,
        )
        for child in (cards[:split_at], cards[split_at:]):
            self._split_fact_cards(
                child,
                relations,
                blind_spots_by_owner,
                available=available,
                depth=depth + 1,
                parent_batch_id=batch_id,
                inherited_reason=reason,
                leaves=leaves,
                correlation_id=correlation_id,
                job_id=job_id,
            )

    def _split_single_card(
        self,
        card: dict[str, Any],
        relations: list[dict[str, Any]],
        blind_spots: list[dict[str, Any]],
        *,
        available: int,
        depth: int,
        parent_batch_id: str,
        correlation_id: str,
        job_id: str,
    ) -> list[SemanticContextBatch]:
        payload_detail = dict(card.get("payload", {}))
        source = str(payload_detail.pop("source", "") or "")
        base_card = {**card, "payload": payload_detail}
        symbol_payload = {"kind": "fact_symbol", "card": base_card, "relations": relations}
        if blind_spots:
            symbol_payload["blind_spots"] = blind_spots
        units: list[tuple[str, dict[str, Any]]] = [("symbol", symbol_payload)]
        if source:
            for start, end, text in self._split_text(
                source,
                base_card,
                available,
                depth=depth,
                parent_batch_id=parent_batch_id,
            ):
                units.append(
                    (
                        "source_range",
                        {
                            "kind": "fact_source_range",
                            "card": base_card,
                            "source_range": {"start_line": start, "end_line": end, "text": text},
                        },
                    )
                )

        batches: list[SemanticContextBatch] = []
        for index, (reason, payload) in enumerate(units):
            batch_id = _stable_batch_id(reason, card["id"], index, payload)
            token_count = self._planned_batch_token_count(
                stage="facts",
                batch_id=batch_id,
                parent_batch_id=parent_batch_id,
                depth=depth,
                entity_ids=(str(card["id"]),),
                payload=payload,
                available=available,
            )
            if token_count > available:
                if reason == "symbol" and relations:
                    batches.extend(
                        self._split_relation_payload(
                            base_card,
                            relations,
                            blind_spots,
                            available=available,
                            depth=depth,
                            parent_batch_id=parent_batch_id,
                            correlation_id=correlation_id,
                            job_id=job_id,
                        )
                    )
                    continue
                raise ValueError(
                    f"semantic fact {card['id']} cannot be represented within the token budget"
                )
            batches.append(
                self._batch(
                    stage="facts",
                    batch_id=batch_id,
                    parent_batch_id=parent_batch_id,
                    depth=depth,
                    entity_ids=(str(card["id"]),),
                    payload=payload,
                    split_reason=reason,
                    correlation_id=correlation_id,
                    job_id=job_id,
                    available=available,
                )
            )
        return batches

    def _split_text(
        self,
        source: str,
        base_card: dict[str, Any],
        available: int,
        *,
        depth: int,
        parent_batch_id: str,
    ) -> list[tuple[int, int, str]]:
        lines = source.splitlines() or [source]
        pending: list[tuple[int, int, list[str]]] = [(1, len(lines), lines)]
        result: list[tuple[int, int, str]] = []
        while pending:
            start, end, selected = pending.pop(0)
            text = "\n".join(selected)
            payload = {
                "kind": "fact_source_range",
                "card": base_card,
                "source_range": {"start_line": start, "end_line": end, "text": text},
            }
            batch_id = _stable_batch_id("source_range", base_card["id"], start, end)
            if self._planned_batch_token_count(
                stage="facts",
                batch_id=batch_id,
                parent_batch_id=parent_batch_id,
                depth=depth,
                entity_ids=(str(base_card["id"]),),
                payload=payload,
                available=available,
            ) <= available:
                result.append((start, end, text))
                continue
            if len(selected) == 1:
                midpoint = max(1, len(text) // 2)
                if midpoint >= len(text):
                    raise ValueError("single source range exceeds the semantic token budget")
                pending.insert(0, (start, end, [text[midpoint:]]))
                pending.insert(0, (start, end, [text[:midpoint]]))
                continue
            midpoint = len(selected) // 2
            pending.insert(0, (start + midpoint, end, selected[midpoint:]))
            pending.insert(0, (start, start + midpoint - 1, selected[:midpoint]))
        return result

    def _split_relation_payload(
        self,
        card: dict[str, Any],
        relations: list[dict[str, Any]],
        blind_spots: list[dict[str, Any]],
        *,
        available: int,
        depth: int,
        parent_batch_id: str,
        correlation_id: str,
        job_id: str,
    ) -> list[SemanticContextBatch]:
        chunks: list[list[dict[str, Any]]] = [relations]
        def payload_for(index: int, chunk: list[dict[str, Any]]) -> dict[str, Any]:
            payload: dict[str, Any] = {
                "kind": "fact_relation_range",
                "card": card,
                "relations": chunk,
            }
            if index == 0 and blind_spots:
                payload["blind_spots"] = blind_spots
            return payload

        def token_count_for(index: int, chunk: list[dict[str, Any]]) -> int:
            payload = payload_for(index, chunk)
            return self._planned_batch_token_count(
                stage="facts",
                batch_id=_stable_batch_id("relations", card["id"], index, payload),
                parent_batch_id=parent_batch_id,
                depth=depth,
                entity_ids=(str(card["id"]),),
                payload=payload,
                available=available,
            )

        while any(
            token_count_for(index, chunk) > available
            for index, chunk in enumerate(chunks)
        ):
            next_chunks: list[list[dict[str, Any]]] = []
            for index, chunk in enumerate(chunks):
                payload = payload_for(index, chunk)
                if token_count_for(index, chunk) <= available:
                    next_chunks.append(chunk)
                elif len(chunk) > 1:
                    middle = len(chunk) // 2
                    next_chunks.extend((chunk[:middle], chunk[middle:]))
                else:
                    raise ValueError("single semantic relation exceeds the token budget")
            chunks = next_chunks
        result: list[SemanticContextBatch] = []
        for index, chunk in enumerate(chunks):
            payload = payload_for(index, chunk)
            result.append(
                self._batch(
                    stage="facts",
                    batch_id=_stable_batch_id("relations", card["id"], index, payload),
                    parent_batch_id=parent_batch_id,
                    depth=depth,
                    entity_ids=(str(card["id"]),),
                    payload=payload,
                    split_reason="relation_range",
                    correlation_id=correlation_id,
                    job_id=job_id,
                    available=available,
                )
            )
        return result

    def _pack_reduction_items(
        self,
        items: list[dict[str, Any]],
        *,
        available: int,
        depth: int,
        correlation_id: str,
        job_id: str,
    ) -> list[SemanticContextBatch]:
        groups: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        for item in items:
            candidate = [*current, item]
            candidate_index = len(groups)
            candidate_ids = tuple(
                sorted({entity_id for value in candidate for entity_id in value["entity_ids"]})
            )
            candidate_payload = {"kind": "reduce_batch", "items": candidate}
            candidate_batch_id = _stable_batch_id(
                "reduce",
                depth,
                candidate_index,
                [value["batch_id"] for value in candidate],
            )
            if current and self._planned_batch_token_count(
                stage="reduce",
                batch_id=candidate_batch_id,
                parent_batch_id=_REDUCTION_PARENT_TOKEN_PLACEHOLDER,
                depth=depth,
                entity_ids=candidate_ids,
                payload=candidate_payload,
                available=available,
            ) > available:
                groups.append(current)
                current = [item]
            else:
                current = candidate
            current_index = len(groups)
            current_ids = tuple(
                sorted({entity_id for value in current for entity_id in value["entity_ids"]})
            )
            current_payload = {"kind": "reduce_batch", "items": current}
            current_batch_id = _stable_batch_id(
                "reduce",
                depth,
                current_index,
                [value["batch_id"] for value in current],
            )
            if self._planned_batch_token_count(
                stage="reduce",
                batch_id=current_batch_id,
                parent_batch_id=_REDUCTION_PARENT_TOKEN_PLACEHOLDER,
                depth=depth,
                entity_ids=current_ids,
                payload=current_payload,
                available=available,
            ) > available:
                raise ValueError("single semantic reduction result exceeds the token budget")
        if current:
            groups.append(current)

        result: list[SemanticContextBatch] = []
        for index, group in enumerate(groups):
            entity_ids = tuple(sorted({entity_id for item in group for entity_id in item["entity_ids"]}))
            payload = {"kind": "reduce_batch", "items": group}
            result.append(
                self._batch(
                    stage="reduce",
                    batch_id=_stable_batch_id("reduce", depth, index, [item["batch_id"] for item in group]),
                    parent_batch_id=None,
                    depth=depth,
                    entity_ids=entity_ids,
                    payload=payload,
                    split_reason="recursive_reduce" if depth else None,
                    correlation_id=correlation_id,
                    job_id=job_id,
                    available=available,
                )
            )
        return result

    @staticmethod
    def _normalize_reduction_output(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "batch_id": str(item.get("batch_id", "")),
            "entity_ids": sorted(set(str(value) for value in item.get("entity_ids", []))),
            "summary": item.get("summary", ""),
        }

    @staticmethod
    def _relations_for_ids(
        relations: list[dict[str, Any]],
        entity_ids: set[str],
    ) -> list[dict[str, Any]]:
        return [
            {
                "source_id": str(item.get("source_id", "")),
                "target_id": str(item.get("target_id", "")),
                "kind": str(item.get("kind", "")),
                "payload": item.get("payload", {}),
            }
            for item in relations
            if str(item.get("source_id")) in entity_ids or str(item.get("target_id")) in entity_ids
        ]

    @staticmethod
    def _fact_split_reason(cards: list[dict[str, Any]]) -> str:
        modules = {str(card.get("path", "")).split("/", 1)[0] for card in cards}
        files = {str(card.get("path", "")).split("::", 1)[0] for card in cards}
        if len(modules) > 1:
            return "subgraph"
        if len(files) > 1:
            return "file"
        return "symbol"

    def _count_payload(self, payload: dict[str, Any]) -> int:
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        count = int(self._token_counter(serialized))
        if count <= 0:
            raise ValueError("semantic token counter must return a positive value")
        return count

    def _planned_batch_token_count(
        self,
        *,
        stage: str,
        batch_id: str,
        parent_batch_id: str | None,
        depth: int,
        entity_ids: tuple[str, ...],
        payload: dict[str, Any],
        available: int,
    ) -> int:
        batch = SemanticContextBatch(
            stage=stage,
            batch_id=batch_id,
            parent_batch_id=parent_batch_id,
            depth=depth,
            entity_ids=entity_ids,
            payload=payload,
            payload_token_count=0,
            split_reason=None,
        )
        for _ in range(8):
            count = self._count_payload(batch.semantic_batch_payload(available_tokens=available))
            if count == batch.payload_token_count:
                return count
            batch.payload_token_count = count
        raise ValueError("semantic batch token count did not converge")

    def _refresh_batch_token_count(
        self,
        batch: SemanticContextBatch,
        *,
        available: int,
    ) -> None:
        batch.payload_token_count = self._planned_batch_token_count(
            stage=batch.stage,
            batch_id=batch.batch_id,
            parent_batch_id=batch.parent_batch_id,
            depth=batch.depth,
            entity_ids=batch.entity_ids,
            payload=batch.payload,
            available=available,
        )
        if batch.payload_token_count > available:
            raise ValueError("semantic batch exceeds the token budget after parent assignment")

    def _batch(
        self,
        *,
        stage: str,
        batch_id: str,
        parent_batch_id: str | None,
        depth: int,
        entity_ids: tuple[str, ...],
        payload: dict[str, Any],
        split_reason: str | None,
        correlation_id: str,
        job_id: str,
        available: int,
    ) -> SemanticContextBatch:
        payload_token_count = self._planned_batch_token_count(
            stage=stage,
            batch_id=batch_id,
            parent_batch_id=parent_batch_id,
            depth=depth,
            entity_ids=entity_ids,
            payload=payload,
            available=available,
        )
        if payload_token_count > available:
            raise ValueError("semantic batch exceeds the token budget")
        self._emit(
            "semantic_context.batch",
            correlation_id=correlation_id,
            job_id=job_id,
            batch_id=batch_id,
            parent_batch_id=parent_batch_id,
            depth=depth,
            batch_range=[entity_ids[0], entity_ids[-1]] if entity_ids else [],
            entity_count=len(entity_ids),
            payload_token=payload_token_count,
            available_token=available,
            split_reason=split_reason,
            map_status="planned",
        )
        return SemanticContextBatch(
            stage=stage,
            batch_id=batch_id,
            parent_batch_id=parent_batch_id,
            depth=depth,
            entity_ids=entity_ids,
            payload=payload,
            payload_token_count=payload_token_count,
            split_reason=split_reason,
        )

    def _emit(self, event: str, **fields: Any) -> None:
        if self._event_sink is not None:
            self._event_sink({"event": event, **fields})
