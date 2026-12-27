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
from app.features.workspaces.schemas import GatewayID

router = APIRouter()
SESSION = "/workspaces/{workspace_id}/sessions/{session_id}"
RequestKey = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[!-~]{1,128}$")]


def public_operation(operation: Operation, workspace_id: str, session_id: str) -> OperationResponse:
    return OperationResponse(
        id=operation.id, workspace_id=workspace_id, session_id=session_id,
        kind=operation.kind, status=operation.status, result=operation.result,
        created_at=operation.created_at, started_at=operation.started_at, finished_at=operation.finished_at,
    )


def operation_url(workspace_id: str, session_id: str, operation_id: UUID) -> str:
    return f"/api/v1/workspaces/{workspace_id}/sessions/{session_id}/operations/{operation_id}"


def operation_response(response: Response, operation: Operation, workspace_id: str, session_id: str) -> OperationResponse:
    response.headers["Location"] = operation_url(workspace_id, session_id, operation.id)
    if operation.status in service.ACTIVE:
        response.headers["Retry-After"] = "1"
    else:
        response.status_code = 200
    return public_operation(operation, workspace_id, session_id)


@router.post(SESSION + "/runs", status_code=202)
async def run_code(
    workspace_id: GatewayID, session_id: GatewayID, payload: RunRequest, response: Response, request_key: RequestKey,
    application_id: ApplicationID, session: DatabaseSession, settings: AppSettings,
) -> OperationResponse:
    operation = await service.submit(
        session, settings, application_id, workspace_id, session_id, request_key, "run", payload.model_dump(exclude_none=True)
    )
    return operation_response(response, operation, workspace_id, session_id)


@router.post(SESSION + "/file-operations", status_code=202)
async def change_file(
    workspace_id: GatewayID, session_id: GatewayID, payload: FileRequest, response: Response, request_key: RequestKey,
    application_id: ApplicationID, session: DatabaseSession, settings: AppSettings,
) -> OperationResponse:
    operation = await service.submit(
        session, settings, application_id, workspace_id, session_id, request_key,
        payload.kind, payload.model_dump(exclude={"kind"}, exclude_defaults=True),
    )
    return operation_response(response, operation, workspace_id, session_id)


async def wake_on_disconnect(request: Request, event: asyncio.Event) -> None:
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            event.set()
            return


@router.get(
    SESSION + "/operations/{operation_id}",
    responses={202: {"model": OperationResponse, "description": "Operation still active after waiting"}},
)
async def operation_status(
    workspace_id: GatewayID, session_id: GatewayID, operation_id: UUID, request: Request, response: Response,
    application_id: ApplicationID, settings: AppSettings,
    wait: Annotated[int, Query(ge=0, description="Seconds to wait for completion, up to MAX_WAIT_SECONDS")] = 0,
) -> OperationResponse:
    if wait > settings.max_wait_seconds:
        raise RequestValidationError([{"loc": ("query", "wait"), "type": "less_than_equal"}])

    async def current_operation() -> OperationResponse:
        async with request.app.state.session_factory() as session:
            operation = await service.get_operation(
                session, application_id, workspace_id, session_id, operation_id
            )
            return public_operation(operation, workspace_id, session_id)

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
            response.headers["Location"] = operation_url(workspace_id, session_id, operation_id)
    return operation


@router.delete(SESSION, status_code=202)
async def delete_session(
    workspace_id: GatewayID, session_id: GatewayID, response: Response, application_id: ApplicationID, session: DatabaseSession,
) -> OperationResponse:
    operation = await service.delete_session(session, application_id, workspace_id, session_id)
    return operation_response(response, operation, workspace_id, session_id)


async def worker_request(request, session, settings, application_id, workspace_id, session_id, kind, payload):
    operation = await service.submit(
        session, settings, application_id, workspace_id, session_id, None, kind, payload
    )
    try:
        return await wait_for_metadata(request, settings, application_id, workspace_id, session_id, operation.id)
    finally:
        # These GET requests have no public operation URL or idempotency key.
        # Cancel unclaimed work and discard the transient response after reading.
        await session.execute(delete(Operation).where(
            Operation.id == operation.id, Operation.status != "running",
        ))
        await session.commit()


async def wait_for_metadata(request, settings, application_id, workspace_id, session_id, operation_id):
    # Never hold a DB connection while waiting for the worker.
    with request.app.state.operation_events.register(operation_id) as event:
        deadline = asyncio.get_running_loop().time() + min(10, settings.max_wait_seconds)
        while True:
            event.clear()
            async with request.app.state.session_factory() as current:
                row = await service.get_operation(
                    current, application_id, workspace_id, session_id, operation_id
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


@router.get(SESSION + "/files", response_model_exclude_none=True)
async def list_files(
    request: Request, workspace_id: GatewayID, session_id: GatewayID, application_id: ApplicationID, session: DatabaseSession,
    settings: AppSettings, scope: Scope = "session",
) -> list[FileMetadata]:
    result = await worker_request(request, session, settings, application_id, workspace_id, session_id,
                                  "list", {"scope": scope})
    return result["files"]


@router.get(SESSION + "/file")
async def read_file(
    request: Request, workspace_id: GatewayID, session_id: GatewayID, path: FilePath, application_id: ApplicationID,
    session: DatabaseSession, settings: AppSettings, scope: Scope = "session",
) -> FileMetadata:
    result = await worker_request(request, session, settings, application_id, workspace_id, session_id,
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
