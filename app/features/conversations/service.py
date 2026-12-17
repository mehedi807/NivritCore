from sqlalchemy.ext.asyncio import AsyncSession

from app.features.conversations.models import Conversation


async def create_conversation(session: AsyncSession, application_id: str) -> Conversation:
    conversation = Conversation(application_id=application_id)
    session.add(conversation)
    await session.commit()
    return conversation
