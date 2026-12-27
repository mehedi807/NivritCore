from typing import Annotated

from fastapi import Path
from pydantic import AwareDatetime, BaseModel

GatewayID = Annotated[str, Path(
    min_length=1, max_length=255, pattern=r"^[A-Za-z0-9_~-][A-Za-z0-9._~-]*$",
    description="Stable, case-sensitive identifier supplied by the gateway",
)]


class WorkspaceResponse(BaseModel):
    workspace_id: str
    state: str
    created_at: AwareDatetime
    updated_at: AwareDatetime


class SessionResponse(BaseModel):
    workspace_id: str
    session_id: str
    created_at: AwareDatetime
