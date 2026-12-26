from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Request, Response, status
from sqlalchemy import select

from app.core.dependencies import AppSettings, ApplicationID, DatabaseSession
from app.features.conversations import service
from app.features.conversations.schemas import ConversationResponse, CreateConversation, WorkspaceResponse
from app.features.conversations.models import Conversation, Workspace
from app.features.operations.router import worker_request
from app.features.operations import service as operations

router = APIRouter(
    tags=["Conversations"],
    responses={401: {"description": "A valid gateway token is required"}},
)


@router.post("/conversations", status_code=status.HTTP_201_CREATED)
async def create_conversation(
    payload: CreateConversation, settings: AppSettings, response: Response, application_id: ApplicationID, session: DatabaseSession
) -> ConversationResponse:
    conversation = await service.create_conversation(session, settings, application_id, payload.user_id)
    response.headers["Location"] = f"/api/v1/conversations/{conversation.id}"
    return ConversationResponse.model_validate(conversation)


@router.get(
    "/conversations/{conversation_id}",
    responses={404: {"description": "Conversation not found"}},
)
async def get_conversation(
    conversation_id: UUID, application_id: ApplicationID, session: DatabaseSession, settings: AppSettings
) -> ConversationResponse:
    conversation = await operations.find_conversation(session, application_id, conversation_id, lock=True)
    operations.require_active(conversation, settings)
    await operations.require_host(session, settings, await session.get(Workspace, conversation.workspace_id))
    conversation.last_used_at = datetime.now(UTC)
    await session.commit()
    return ConversationResponse.model_validate(conversation)


@router.get("/workspaces/{workspace_id}")
async def workspace_info(
    workspace_id: UUID, application_id: ApplicationID, session: DatabaseSession, settings: AppSettings,
) -> WorkspaceResponse:
    workspace = await service.find_workspace(session, application_id, workspace_id)
    await operations.require_host(session, settings, workspace)
    return WorkspaceResponse.model_validate(workspace)


@router.get("/workspaces/{workspace_id}/usage")
async def usage(
    request: Request, workspace_id: UUID, application_id: ApplicationID, session: DatabaseSession,
    settings: AppSettings,
) -> dict:
    workspace = await service.find_workspace(session, application_id, workspace_id)
    await operations.require_host(session, settings, workspace)
    conversation_id = await session.scalar(
        select(Conversation.id).where(Conversation.workspace_id == workspace_id)
        .order_by(Conversation.state, Conversation.last_used_at).limit(1)
    )
    await session.commit()
    result = await worker_request(request, session, settings, application_id, conversation_id, "usage", {})
    return result["usage"]


@router.delete("/workspaces/{workspace_id}", status_code=202)
async def delete_workspace(
    workspace_id: UUID, application_id: ApplicationID, session: DatabaseSession,
) -> dict:
    await service.delete_workspace(session, application_id, workspace_id)
    return {"id": workspace_id, "state": "deleting"}
