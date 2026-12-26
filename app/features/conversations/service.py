import logging
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.features.conversations.models import Conversation, Workspace
from app.features.operations import service as operations
from app.features.operations.models import Operation, Worker
from app.features.operations.service import ServiceError, lock_queue


async def create_conversation(
    session: AsyncSession, settings: Settings, application_id: str, user_id: str
) -> Conversation:
    await lock_queue(session)
    workspace = await session.scalar(select(Workspace).where(
        Workspace.application_id == application_id, Workspace.user_id == user_id,
    ))
    if workspace is None:
        running = select(func.count()).select_from(Operation).where(
            Operation.worker_id == Worker.id, Operation.status == "running", Operation.kind == "run",
        ).correlate(Worker).scalar_subquery()
        worker = await session.scalar(
            select(Worker)
            .where(operations.healthy(settings), Worker.free_bytes >= settings.max_saved_bytes)
            .order_by((Worker.capacity - running).desc(), Worker.free_bytes.desc())
            .limit(1)
        )
        if worker is None:
            raise operations.unavailable()
        workspace = Workspace(application_id=application_id, user_id=user_id, host_id=worker.host_id)
        session.add(workspace)
        await session.flush()
        worker.free_bytes -= settings.max_saved_bytes
        logging.info("workspace_assigned id=%s host=%s", workspace.id, workspace.host_id)
    else:
        await operations.require_host(session, settings, workspace)
    conversation = Conversation(application_id=application_id, workspace_id=workspace.id)
    session.add(conversation)
    await session.commit()
    return conversation


async def find_workspace(session: AsyncSession, application_id: str, workspace_id: UUID) -> Workspace:
    workspace = await session.scalar(select(Workspace).where(
        Workspace.id == workspace_id, Workspace.application_id == application_id,
    ))
    if workspace is None:
        raise ServiceError(404, "workspace_not_found", "Workspace not found")
    return workspace


async def delete_workspace(session: AsyncSession, application_id: str, workspace_id: UUID):
    await lock_queue(session)
    workspace = await find_workspace(session, application_id, workspace_id)
    if workspace.state == "deleting":
        return
    workspace.state = "deleting"
    ids = list(await session.scalars(
        update(Conversation).where(Conversation.workspace_id == workspace_id)
        .values(state="deleted").returning(Conversation.id)
    ))
    await operations.revoke(session, ids, "workspace_deleted")
    # A workspace and its first conversation are always created in the same transaction.
    session.add(Operation(conversation_id=ids[0], kind="purge_workspace"))
    await session.commit()
