import asyncio
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse

from app.core.dependencies import AppSettings, ApplicationID, DatabaseSession
from app.features.operations import service
from app.features.operations.models import Operation
from app.features.operations.schemas import FileInfo, FilePath, FileRequest, OperationResponse, RunRequest
from app.features.operations.storage import Storage, stream_body
from app.features.operations.tools import TOOLS

router = APIRouter()
CONVERSATION = "/conversations/{conversation_id}"
RequestKey = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[!-~]{1,128}$")]
IMAGE_MEDIA_TYPES = {
    ".avif": "image/avif", ".gif": "image/gif", ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
}


def operation_response(response: Response, operation: Operation) -> OperationResponse:
    response.headers["Location"] = (
        f"/api/v1/conversations/{operation.conversation_id}/operations/{operation.id}"
    )
    if operation.status in service.ACTIVE:
        response.headers["Retry-After"] = "1"
    else:
        response.status_code = 200
    return OperationResponse.model_validate(operation)


@router.post(CONVERSATION + "/runs", status_code=202)
async def run_code(
    conversation_id: UUID, payload: RunRequest, response: Response, request_key: RequestKey,
    application_id: ApplicationID, session: DatabaseSession, settings: AppSettings,
) -> OperationResponse:
    operation = await service.submit(
        session, settings, application_id, conversation_id, request_key, "run", payload.model_dump()
    )
    return operation_response(response, operation)


@router.post(CONVERSATION + "/file-operations", status_code=202)
async def change_file(
    conversation_id: UUID, payload: FileRequest, response: Response, request_key: RequestKey,
    application_id: ApplicationID, session: DatabaseSession, settings: AppSettings,
) -> OperationResponse:
    operation = await service.submit(
        session, settings, application_id, conversation_id, request_key,
        payload.kind, payload.model_dump(exclude={"kind"}),
    )
    return operation_response(response, operation)


async def wake_on_disconnect(request: Request, event: asyncio.Event) -> None:
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            event.set()
            return


@router.get(
    CONVERSATION + "/operations/{operation_id}",
    responses={202: {"model": OperationResponse, "description": "Operation still active after waiting"}},
)
async def operation_status(
    conversation_id: UUID, operation_id: UUID, request: Request, response: Response,
    application_id: ApplicationID, settings: AppSettings,
    wait: Annotated[int, Query(ge=0, description="Seconds to wait for completion, up to MAX_WAIT_SECONDS")] = 0,
) -> OperationResponse:
    if wait > settings.max_wait_seconds:
        raise RequestValidationError([{"loc": ("query", "wait"), "type": "less_than_equal"}])

    async def current_operation() -> OperationResponse:
        async with request.app.state.session_factory() as session:
            operation = await service.get_operation(
                session, settings, application_id, conversation_id, operation_id
            )
            return OperationResponse.model_validate(operation)

    if wait:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        with request.app.state.operation_events.register(operation_id) as event:
            disconnect = asyncio.create_task(wake_on_disconnect(request, event))
            try:
                while True:
                    # Clear before reading so a commit during the check cannot lose its wakeup.
                    event.clear()
                    operation = await current_operation()
                    remaining = deadline - loop.time()
                    if operation.status not in service.ACTIVE or remaining <= 0 or disconnect.done():
                        break
                    try:
                        await asyncio.wait_for(event.wait(), timeout=remaining)
                    except TimeoutError:
                        pass
                    if disconnect.done():
                        break
            finally:
                disconnect.cancel()
                await asyncio.gather(disconnect, return_exceptions=True)
    else:
        operation = await current_operation()

    if operation.status in service.ACTIVE:
        response.headers["Retry-After"] = "1"
        if wait:
            response.status_code = 202
            response.headers["Location"] = f"/api/v1/conversations/{conversation_id}/operations/{operation_id}"
    return operation


@router.delete(CONVERSATION, status_code=202)
async def delete_conversation(
    conversation_id: UUID, response: Response, application_id: ApplicationID, session: DatabaseSession,
) -> OperationResponse:
    operation = await service.delete_conversation(session, application_id, conversation_id)
    return operation_response(response, operation)


@router.get(CONVERSATION + "/files")
async def list_files(
    conversation_id: UUID, application_id: ApplicationID, session: DatabaseSession, settings: AppSettings,
) -> list[FileInfo]:
    conversation = await service.find_conversation(session, application_id, conversation_id, lock=True)
    service.require_active(conversation, settings)
    conversation.last_used_at = datetime.now(UTC)
    await session.commit()
    return [FileInfo(path=path, **info) for path, info in sorted(conversation.files.items())]


@router.get(CONVERSATION + "/file", response_class=StreamingResponse)
async def read_file(
    conversation_id: UUID, path: FilePath, application_id: ApplicationID, session: DatabaseSession,
    settings: AppSettings, view_image: bool = False,
) -> StreamingResponse:
    conversation = await service.find_conversation(session, application_id, conversation_id, lock=True)
    service.require_active(conversation, settings)
    info = conversation.files.get(path)
    if info is None:
        raise service.ServiceError(404, "file_not_found", "File not found")
    media_type = "application/octet-stream"
    disposition = "attachment"
    if view_image:
        media_type = IMAGE_MEDIA_TYPES.get(PurePosixPath(path).suffix.lower())
        if media_type is None:
            raise service.ServiceError(415, "unsupported_image", "Use a supported raster image format")
        disposition = "inline"
    conversation.last_used_at = datetime.now(UTC)
    try:
        body = await asyncio.to_thread(lambda: Storage(settings).open(conversation_id, info["sha256"]))
    except (BotoCoreError, ClientError, ValueError):
        raise service.ServiceError(503, "storage_unavailable", "File storage is unavailable") from None
    try:
        await session.commit()
    except BaseException:
        body.close()
        raise
    name = quote(PurePosixPath(path).name, safe="")
    return StreamingResponse(
        stream_body(body),
        media_type=media_type,
        headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{name}",
            "Content-Length": str(info["size"]),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/runtime")
async def runtime_versions(
    application_id: ApplicationID, session: DatabaseSession, settings: AppSettings
) -> dict:
    versions = await service.runtime_versions(session, settings)
    if versions is None:
        raise service.ServiceError(503, "worker_unavailable", "The sandbox worker is unavailable")
    return versions


@router.get("/tools")
async def tool_descriptions(application_id: ApplicationID) -> list[dict]:
    return TOOLS
