from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Response, status

from app.core.dependencies import AppSettings, ApplicationID, DatabaseSession
from app.features.conversations import service
from app.features.conversations.schemas import ConversationResponse
from app.features.operations import service as operations

router = APIRouter(
    prefix="/conversations",
    tags=["Conversations"],
    responses={401: {"description": "A valid gateway token is required"}},
)


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_conversation(
    response: Response, application_id: ApplicationID, session: DatabaseSession
) -> ConversationResponse:
    conversation = await service.create_conversation(session, application_id)
    response.headers["Location"] = f"/api/v1/conversations/{conversation.id}"
    return ConversationResponse.model_validate(conversation)


@router.get(
    "/{conversation_id}",
    responses={404: {"description": "Conversation not found"}},
)
async def get_conversation(
    conversation_id: UUID, application_id: ApplicationID, session: DatabaseSession, settings: AppSettings
) -> ConversationResponse:
    conversation = await operations.find_conversation(session, application_id, conversation_id, lock=True)
    operations.require_active(conversation, settings)
    conversation.last_used_at = datetime.now(UTC)
    await session.commit()
    return ConversationResponse.model_validate(conversation)
