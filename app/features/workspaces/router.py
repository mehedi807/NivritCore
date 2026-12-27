from fastapi import APIRouter, Request

from app.core.dependencies import AppSettings, ApplicationID, DatabaseSession
from app.features.operations import service as operations
from app.features.operations.router import worker_request
from app.features.workspaces import service
from app.features.workspaces.schemas import GatewayID, SessionResponse, WorkspaceResponse

router = APIRouter(
    prefix="/workspaces/{workspace_id}",
    tags=["Workspaces"],
    responses={401: {"description": "A valid gateway token is required"}},
)


@router.get("/sessions/{session_id}")
async def get_session_info(
    workspace_id: GatewayID, session_id: GatewayID, application_id: ApplicationID,
    session: DatabaseSession, settings: AppSettings,
) -> SessionResponse:
    workspace, item = await service.resolve_session(session, application_id, workspace_id, session_id)
    service.require_active(workspace, item)
    await service.require_host(session, settings, workspace)
    return SessionResponse(workspace_id=workspace_id, session_id=session_id, created_at=item.created_at)


@router.get("")
async def workspace_info(
    workspace_id: GatewayID, application_id: ApplicationID, session: DatabaseSession, settings: AppSettings,
) -> WorkspaceResponse:
    workspace = await service.find_workspace(session, application_id, workspace_id)
    service.require_active(workspace)
    await service.require_host(session, settings, workspace)
    return WorkspaceResponse(workspace_id=workspace.external_id, state=workspace.state,
                             created_at=workspace.created_at, updated_at=workspace.updated_at)


@router.get("/usage")
async def usage(
    request: Request, workspace_id: GatewayID, application_id: ApplicationID, session: DatabaseSession,
    settings: AppSettings,
) -> dict:
    result = await worker_request(request, session, settings, application_id, workspace_id, None, "usage", {})
    return result["usage"]


@router.delete("", status_code=202)
async def delete_workspace(
    workspace_id: GatewayID, application_id: ApplicationID, session: DatabaseSession,
) -> dict:
    await operations.delete_workspace(session, application_id, workspace_id)
    return {"workspace_id": workspace_id, "state": "deleting"}
