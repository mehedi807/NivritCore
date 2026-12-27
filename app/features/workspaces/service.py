import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import ServiceSettings
from app.features.operations.models import Operation, Worker
from app.features.workspaces.models import Workspace, WorkspaceSession


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


def healthy(settings):
    cutoff = datetime.now(UTC) - timedelta(seconds=settings.worker_stale_seconds)
    return (Worker.capacity > 0) & (Worker.heartbeat_at > cutoff)


def unavailable():
    return ServiceError(503, "workspace_unavailable", "The assigned workspace is unavailable", 5)


def require_active(workspace: Workspace, item: WorkspaceSession | None = None):
    if workspace.state == "deleting":
        raise ServiceError(410, "workspace_deleted", "Workspace deleted")
    if item is not None and item.state != "active":
        raise ServiceError(410, "session_deleted", "Session deleted")


async def require_host(db, settings, workspace):
    if not await db.scalar(select(Worker.id).where(
        Worker.host_id == workspace.host_id, healthy(settings),
    )):
        raise unavailable()


def workspace_filter(application_id: str, workspace_id: str):
    return (Workspace.application_id == application_id) & (Workspace.external_id == workspace_id)


async def find_workspace(db: AsyncSession, application_id: str, workspace_id: str) -> Workspace:
    workspace = await db.scalar(select(Workspace).where(workspace_filter(application_id, workspace_id)))
    if workspace is None:
        raise ServiceError(404, "workspace_not_found", "Workspace not found")
    return workspace


async def allocate(db: AsyncSession, settings: ServiceSettings, application_id: str, workspace_id: str):
    running = select(func.count()).select_from(Operation).where(
        Operation.worker_id == Worker.id, Operation.status == "running", Operation.kind == "run",
    ).correlate(Worker).scalar_subquery()
    worker = await db.scalar(
        select(Worker)
        .where(healthy(settings), Worker.free_bytes >= settings.max_saved_bytes)
        .order_by((Worker.capacity - running).desc(), Worker.free_bytes.desc())
        .limit(1)
    )
    if worker is None:
        raise unavailable()
    workspace = Workspace(application_id=application_id, external_id=workspace_id, host_id=worker.host_id)
    db.add(workspace)
    worker.free_bytes -= settings.max_saved_bytes
    await db.flush()
    logging.info("workspace_assigned id=%s host=%s", workspace.id, workspace.host_id)
    return workspace


async def resolve_session(
    db: AsyncSession, application_id: str, workspace_id: str, session_id: str,
    *, create: ServiceSettings | None = None,
) -> tuple[Workspace, WorkspaceSession]:
    """Creation runs under the queue lock, in the first operation's transaction."""
    row = (await db.execute(
        select(Workspace, WorkspaceSession)
        .outerjoin(WorkspaceSession, (WorkspaceSession.workspace_id == Workspace.id)
                   & (WorkspaceSession.external_id == session_id))
        .where(workspace_filter(application_id, workspace_id))
    )).one_or_none()
    if row is None:
        if create is None:
            raise ServiceError(404, "workspace_not_found", "Workspace not found")
        workspace = await allocate(db, create, application_id, workspace_id)
        item = None
    else:
        workspace, item = row
    require_active(workspace)
    if item is None:
        if create is None:
            raise ServiceError(404, "session_not_found", "Session not found")
        item = WorkspaceSession(workspace_id=workspace.id, external_id=session_id)
        db.add(item)
        await db.flush()
    return workspace, item
