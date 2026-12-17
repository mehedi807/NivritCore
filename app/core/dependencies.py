from collections.abc import AsyncIterator
from hmac import compare_digest
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.session_factory() as session:
        yield session


async def get_application_id(
    request: Request,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Security(HTTPBearer(scheme_name="GatewayToken", auto_error=False)),
    ],
) -> str:
    if credentials is not None:
        token = credentials.credentials.encode()
        for application_id, secret in request.app.state.settings.gateway_tokens.items():
            if compare_digest(token, secret.get_secret_value().encode()):
                return application_id

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="A valid gateway token is required",
        headers={"WWW-Authenticate": "Bearer"},
    )


ApplicationID = Annotated[str, Depends(get_application_id)]
DatabaseSession = Annotated[AsyncSession, Depends(get_session)]


async def get_settings(request: Request) -> Settings:
    return request.app.state.settings


AppSettings = Annotated[Settings, Depends(get_settings)]
