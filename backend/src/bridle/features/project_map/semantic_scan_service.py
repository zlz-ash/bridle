"""Default semantic scan: route open blind spots into reviewable annotations."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bridle.features.project_map.store import ProjectPlanStore

DEFAULT_BLIND_SPOT_BUDGET = 50


class SemanticScanService:
    """Deterministic fallback: defer unclassified blind spots without creating human work."""

    def __init__(self, *, budget: int = DEFAULT_BLIND_SPOT_BUDGET) -> None:
        self._budget = max(1, min(budget, 200))

    def run(self, store: ProjectPlanStore) -> dict[str, Any]:
        processed = 0
        routed = 0
        deferred = 0
        with store._connect() as connection:
            rows = connection.execute(
                "SELECT id FROM map_blind_spots "
                "WHERE status = 'open' ORDER BY file_path, id LIMIT ?",
                (self._budget,),
            ).fetchall()
            for row in rows:
                spot_id = str(row["id"])
                cursor = connection.execute(
                    "UPDATE map_blind_spots SET status = 'deferred' "
                    "WHERE id = ? AND status = 'open'",
                    (spot_id,),
                )
                if cursor.rowcount == 1:
                    deferred += 1
                    processed += 1
            remaining = int(
                connection.execute(
                    "SELECT COUNT(*) FROM map_blind_spots WHERE status = 'open'"
                ).fetchone()[0]
            )
        return {
            "processed": processed,
            "routed": routed,
            "deferred": deferred,
            "remaining": remaining,
        }
