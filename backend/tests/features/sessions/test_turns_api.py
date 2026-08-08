"""HTTP contracts for durable asynchronous Turns."""
from __future__ import annotations

from pathlib import Path

import pytest

from bridle.agent.runtime.gateway import AgentGateway
from bridle.features.sessions.service import ProjectSessionService
from bridle.features.sessions.turn_service import ProjectTurnService


async def _open_session(client, root: Path) -> dict:
    root.mkdir()
    project = (await client.post("/api/v1/projects/open", json={"path": str(root)})).json()
    return (await client.post("/api/v1/sessions", json={"project_id": project["id"]})).json()


@pytest.mark.asyncio
async def test_submit_returns_202_and_same_key_schedules_provider_once(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await _open_session(client, test_workspace / "turn-api-submit")
    scheduled = 0

    async def submit_turn(
        self,
        db,
        session_id: str,
        content: str,
        idempotency_key: str,
        node_id: str | None = None,
    ):
        nonlocal scheduled
        current = await ProjectSessionService.get(db, session_id)
        turn, created = await ProjectTurnService.create_or_get(
            db,
            session_id=session_id,
            content=content,
            idempotency_key=idempotency_key,
            execution_snapshot=ProjectTurnService.build_snapshot(
                project_id=current.project_id,
                session_id=current.id,
                role=current.role,
                node_id=node_id,
                candidate_id=None,
                map_revision=None,
                content=content,
            ),
            target_address=f"agent://{current.project_id}/session-{current.id}/1",
            target_agent_id=f"session-{current.id}",
            target_generation=1,
        )
        scheduled += int(created)
        return turn

    monkeypatch.setattr(AgentGateway, "submit_turn", submit_turn, raising=False)
    payload = {"content": "hello", "node_id": "node-1", "idempotency_key": "request-1"}
    first = await client.post(f"/api/v1/sessions/{session['id']}/turns", json=payload)
    second = await client.post(f"/api/v1/sessions/{session['id']}/turns", json=payload)

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["turn_id"] == second.json()["turn_id"]
    assert first.json()["status"] == "queued"
    assert "execution_snapshot_json" not in first.json()
    assert "context_message_ids" not in first.json()
    assert scheduled == 1


@pytest.mark.asyncio
async def test_get_list_cancel_and_retired_converse_route(
    client,
    test_workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await _open_session(client, test_workspace / "turn-api-history")

    async def submit_turn(self, db, session_id, content, idempotency_key, node_id=None):
        current = await ProjectSessionService.get(db, session_id)
        return (
            await ProjectTurnService.create_or_get(
                db,
                session_id=session_id,
                content=content,
                idempotency_key=idempotency_key,
                execution_snapshot=ProjectTurnService.build_snapshot(
                    project_id=current.project_id,
                    session_id=current.id,
                    role=current.role,
                    node_id=node_id,
                    candidate_id=None,
                    map_revision=None,
                    content=content,
                ),
                target_address=f"agent://{current.project_id}/session-{current.id}/1",
                target_agent_id=f"session-{current.id}",
                target_generation=1,
            )
        )[0]

    async def cancel_turn(self, db, turn_id):
        return await ProjectTurnService.cancel(db, turn_id)

    monkeypatch.setattr(AgentGateway, "submit_turn", submit_turn, raising=False)
    monkeypatch.setattr(AgentGateway, "cancel_turn", cancel_turn, raising=False)
    submitted = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "persist me", "idempotency_key": "history-1"},
    )
    turn_id = submitted.json()["turn_id"]
    fetched = await client.get(f"/api/v1/turns/{turn_id}")
    history = await client.get(f"/api/v1/sessions/{session['id']}/turns")
    cancelled = await client.post(f"/api/v1/turns/{turn_id}/cancel")
    cancelled_again = await client.post(f"/api/v1/turns/{turn_id}/cancel")
    retired = await client.post(
        f"/api/v1/sessions/{session['id']}/converse",
        json={"content": "old"},
    )

    assert fetched.status_code == 200
    assert fetched.json()["turn_id"] == turn_id
    assert [item["turn_id"] for item in history.json()] == [turn_id]
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled_again.json()["version"] == cancelled.json()["version"]
    assert retired.status_code == 404


@pytest.mark.asyncio
async def test_submit_requires_idempotency_key(client, test_workspace: Path) -> None:
    session = await _open_session(client, test_workspace / "turn-api-validation")
    response = await client.post(
        f"/api/v1/sessions/{session['id']}/turns",
        json={"content": "missing key"},
    )

    assert response.status_code == 422
