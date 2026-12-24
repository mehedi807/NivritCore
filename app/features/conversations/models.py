from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, String, false, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    application_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    state: Mapped[str] = mapped_column(String(16), server_default="active")
    files: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    imported_skill_ids: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    storage_dirty: Mapped[bool] = mapped_column(server_default=false())
    cleaning_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
