"""Unified project conversation API."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from bridle.agent.runtime.gateway import AgentGateway
from bridle.agent.runtime.role_policy import RuntimeRolePolicy
from bridle.api.deps import get_agent_gateway, get_db
from bridle.features.sessions.schemas import (
    ProjectMessageCreateSchema,
    ProjectSessionCreateSchema,
    ProjectTurnCreateSchema,
    SessionRoleChangeSchema,
)
from bridle.features.sessions.service import ProjectSessionService
from bridle.features.sessions.turn_service import ProjectTurnService

router = APIRouter(tags=["project-sessions"])
session_router = APIRouter(prefix="/sessions")
turn_router = APIRouter(prefix="/turns")
_DB_DEPENDENCY = Depends(get_db)
_GATEWAY_DEPENDENCY = Depends(get_agent_gateway)


@session_router.post("", status_code=201)
async def create_session(data: ProjectSessionCreateSchema, db: AsyncSession = _DB_DEPENDENCY) -> dict:
    """Create one project conversation; request input exits as planning runtime state."""
    session = await ProjectSessionService.create(db, project_id=data.project_id, title=data.title)
    return session.model_dump(mode="json")


@session_router.get("")
async def list_sessions(project_id: str | None = None, db: AsyncSession = _DB_DEPENDENCY) -> list[dict]:
    """List conversation history; optional project input exits as serialized sessions."""
    sessions = await ProjectSessionService.list(db, project_id=project_id)
    return [session.model_dump(mode="json") for session in sessions]


@session_router.post("/{session_id}/role")
async def change_role(
    session_id: str,
    data: SessionRoleChangeSchema,
    db: AsyncSession = _DB_DEPENDENCY,
) -> dict:
    """Change planning/executing role; user transition input exits as updated session state."""
    session = await ProjectSessionService.change_role(db, session_id, data)
    return session.model_dump(mode="json")


@session_router.post("/{session_id}/messages", status_code=201)
async def create_message(
    session_id: str,
    data: ProjectMessageCreateSchema,
    db: AsyncSession = _DB_DEPENDENCY,
) -> dict:
    """Append a session message; request input exits as persisted message data."""
    message = await ProjectSessionService.create_message(db, session_id, data)
    return message.model_dump(mode="json")


@session_router.post("/{session_id}/turns", status_code=202)
async def submit_turn(
    session_id: str,
    data: ProjectTurnCreateSchema,
    db: AsyncSession = _DB_DEPENDENCY,
    gateway: AgentGateway = _GATEWAY_DEPENDENCY,
) -> dict:
    """Accept one Turn for background execution and return its durable queued state."""
    turn = await gateway.submit_turn(
        db,
        session_id,
        data.content,
        data.idempotency_key,
        node_id=data.node_id,
    )
    return turn.model_dump(mode="json")


@session_router.post("/{session_id}/close")
async def close_session(
    session_id: str,
    db: AsyncSession = _DB_DEPENDENCY,
    gateway: AgentGateway = _GATEWAY_DEPENDENCY,
) -> dict:
    """Close one session, destroy its runtimes, and preserve readable history."""
    session = await gateway.close_session(db, session_id)
    return session.model_dump(mode="json")


@session_router.get("/{session_id}/messages")
async def list_messages(session_id: str, db: AsyncSession = _DB_DEPENDENCY) -> list[dict]:
    """Read message history; session ID input exits as ordered messages even if project is missing."""
    messages = await ProjectSessionService.list_messages(
        db,
        session_id,
        agent_id="main",
    )
    return [message.model_dump(mode="json") for message in messages]


@session_router.get("/{session_id}/capabilities")
async def get_capabilities(session_id: str, db: AsyncSession = _DB_DEPENDENCY) -> dict:
    """Read shared tool permissions; session ID input exits as role and fail-closed manifest."""
    session = await ProjectSessionService.get(db, session_id)
    return {"role": session.role, "tools": RuntimeRolePolicy.manifest(session.role)}


@session_router.get("/{session_id}/turns")
async def list_turns(session_id: str, db: AsyncSession = _DB_DEPENDENCY) -> list[dict]:
    """Read durable Turn history for one session, newest first."""
    turns = await ProjectTurnService.list(db, session_id=session_id)
    return [turn.model_dump(mode="json") for turn in turns]


@turn_router.get("/{turn_id}")
async def get_turn(turn_id: str, db: AsyncSession = _DB_DEPENDENCY) -> dict:
    """Read one durable Turn after refresh or process restart."""
    turn = await ProjectTurnService.get(db, turn_id)
    return turn.model_dump(mode="json")


@turn_router.post("/{turn_id}/cancel")
async def cancel_turn(
    turn_id: str,
    db: AsyncSession = _DB_DEPENDENCY,
    gateway: AgentGateway = _GATEWAY_DEPENDENCY,
) -> dict:
    """Request idempotent cancellation and return the durable resulting state."""
    turn = await gateway.cancel_turn(db, turn_id)
    return turn.model_dump(mode="json")


router.include_router(session_router)
router.include_router(turn_router)

