import asyncio
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from sqlalchemy import delete

from app.core.dependencies import AppSettings, ApplicationID, DatabaseSession
from app.features.operations import service
from app.features.operations.models import Operation
from app.features.operations.schemas import Scope, FileMetadata, FilePath, FileRequest, OperationResponse, RunRequest
from app.features.operations.tools import TOOLS

router = APIRouter()
CONVERSATION = "/conversations/{conversation_id}"
RequestKey = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[!-~]{1,128}$")]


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
        session, settings, application_id, conversation_id, request_key, "run", payload.model_dump(exclude_none=True)
    )
    return operation_response(response, operation)


@router.post(CONVERSATION + "/file-operations", status_code=202)
async def change_file(
    conversation_id: UUID, payload: FileRequest, response: Response, request_key: RequestKey,
    application_id: ApplicationID, session: DatabaseSession, settings: AppSettings,
) -> OperationResponse:
    operation = await service.submit(
        session, settings, application_id, conversation_id, request_key,
        payload.kind, payload.model_dump(exclude={"kind"}, exclude_defaults=True),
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


async def worker_request(request, session, settings, application_id, conversation_id, kind, payload):
    operation = await service.submit(
        session, settings, application_id, conversation_id, None, kind, payload
    )
    try:
        return await wait_for_metadata(request, settings, application_id, conversation_id, operation.id)
    finally:
        # These GET requests have no public operation URL or idempotency key.
        # Cancel unclaimed work and discard the transient response after reading.
        await session.execute(delete(Operation).where(
            Operation.id == operation.id, Operation.status != "running",
        ))
        await session.commit()


async def wait_for_metadata(request, settings, application_id, conversation_id, operation_id):
    # Never hold a DB connection while waiting for the worker.
    with request.app.state.operation_events.register(operation_id) as event:
        deadline = asyncio.get_running_loop().time() + min(10, settings.max_wait_seconds)
        while True:
            event.clear()
            async with request.app.state.session_factory() as current:
                row = await service.get_operation(
                    current, settings, application_id, conversation_id, operation_id
                )
            if row.status not in service.ACTIVE:
                if row.status == "succeeded":
                    return row.result
                reason = row.result["reason"]
                if reason in ("file_not_found", "invalid_path"):
                    raise service.ServiceError(404, "file_not_found", "File not found")
                raise service.unavailable()
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise service.unavailable()
            try:
                await asyncio.wait_for(event.wait(), remaining)
            except TimeoutError:
                pass


@router.get(CONVERSATION + "/files", response_model_exclude_none=True)
async def list_files(
    request: Request, conversation_id: UUID, application_id: ApplicationID, session: DatabaseSession,
    settings: AppSettings, scope: Scope = "conversation",
) -> list[FileMetadata]:
    result = await worker_request(request, session, settings, application_id, conversation_id,
                                  "list", {"scope": scope})
    return result["files"]


@router.get(CONVERSATION + "/file")
async def read_file(
    request: Request, conversation_id: UUID, path: FilePath, application_id: ApplicationID,
    session: DatabaseSession, settings: AppSettings, scope: Scope = "conversation",
) -> FileMetadata:
    result = await worker_request(request, session, settings, application_id, conversation_id,
                                  "stat", {"scope": scope, "path": path})
    return result["file"]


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
