import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from asyncpg import InterfaceError, PostgresError
from fastapi import FastAPI, HTTPException, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.datastructures import MutableHeaders

from app.core.config import Settings
from app.core.database import make_engine
from app.core.dependencies import DatabaseSession
from app.features.conversations.router import router as conversations_router
from app.features.operations.router import router as operations_router
from app.features.operations.service import ServiceError
from app.features.operations.waits import OperationEvents


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings()
    engine = make_engine(settings)
    app.state.settings = settings
    app.state.session_factory = async_sessionmaker(engine, expire_on_commit=False)
    events = OperationEvents()
    app.state.operation_events = events
    listener = asyncio.create_task(events.listen(engine, settings))
    try:
        yield
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        await engine.dispose()


app = FastAPI(
    title="NivritCore",
    description="Run code in isolated containers and manage persistent user workspaces.",
    version="0.6.0",
    lifespan=lifespan,
)
app.include_router(conversations_router, prefix="/api/v1")
app.include_router(operations_router, prefix="/api/v1")


@app.exception_handler(ServiceError)
async def service_error(request, exc: ServiceError) -> JSONResponse:
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
    return JSONResponse(
        status_code=exc.status,
        content={"error": {"code": exc.code, "message": str(exc)}},
        headers=headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc: RequestValidationError) -> JSONResponse:
    errors = [
        {"loc": error["loc"], "type": error["type"]}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


class BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        size = 0

        async def bounded_receive():
            nonlocal size
            message = await receive()
            size += len(message.get("body", b""))
            if size > 3_200_000:
                raise HTTPException(413, "Request body exceeds the API limit")
            return message

        async def private_send(message):
            if message["type"] == "http.response.start" and scope["path"].startswith("/api/v1/"):
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "private, no-store"
            await send(message)

        await self.app(scope, bounded_receive, private_send)


app.add_middleware(BodyLimit)


@app.get("/health", responses={503: {"description": "Database unavailable"}})
async def health(session: DatabaseSession) -> dict[str, str]:
    try:
        async with asyncio.timeout(3):
            await session.execute(text("SELECT 1"))
    except (SQLAlchemyError, PostgresError, InterfaceError, OSError, TimeoutError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unavailable",
        ) from None
    return {"status": "ok"}
