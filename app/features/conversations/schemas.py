from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict


class ConversationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    created_at: AwareDatetime
