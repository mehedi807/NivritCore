import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import WorkerSettings
from app.features.conversations.models import Conversation
from app.features.operations import jobs, sandbox
from app.features.operations.models import Operation, Sandbox, Worker
from app.features.operations.service import ACTIVE, lock_queue
from app.features.operations.storage import Storage

logger = logging.getLogger("nivritcore.worker")


def handle(settings: WorkerSettings, row: Sandbox) -> sandbox.Sandbox:
    return sandbox.handle(settings, row.conversation_id, name=row.container_name)


def upload_checkpoint(settings: WorkerSettings, storage: Storage, row: Sandbox) -> None:
    source = jobs.snapshot_path(handle(settings, row), row.snapshot_id)
    uploaded = set(row.uploaded_digests)
    for path, info in row.files.items():
        digest = info["sha256"]
        if digest not in uploaded:
            storage.put(row.conversation_id, digest, source / path)
            uploaded.add(digest)


async def stop_row(
    sessions: async_sessionmaker, settings: WorkerSettings, storage: Storage,
    row: Sandbox, worker_id: UUID,
) -> None:
    try:
        async with sessions() as session:
            conversation = await session.get(Conversation, row.conversation_id)
            if conversation is None:
                return
            active = conversation.state == "active"
            changed = row.files != conversation.files or row.imported_skill_ids != conversation.imported_skill_ids
            dirty = conversation.storage_dirty
        if active:
            if changed:
                # The sandbox stays reserved until its checkpoint is durable.
                async with sessions.begin() as session:
                    conversation = await session.get(Conversation, row.conversation_id, with_for_update=True)
                    conversation.storage_dirty = True
                await asyncio.to_thread(upload_checkpoint, settings, storage, row)
                async with sessions.begin() as session:
                    conversation = await session.get(Conversation, row.conversation_id, with_for_update=True)
                    owned = await session.get(Sandbox, row.conversation_id)
                    if owned is None or owned.worker_id != worker_id or owned.state != "dying":
                        return
                    conversation.files = row.files
                    conversation.imported_skill_ids = row.imported_skill_ids
                dirty = True
            if dirty:
                try:
                    await asyncio.to_thread(storage.prune, row.conversation_id, row.files)
                except Exception as exc:
                    logger.warning("object_cleanup_failed type=%s", type(exc).__name__)
                else:
                    async with sessions.begin() as session:
                        conversation = await session.get(Conversation, row.conversation_id, with_for_update=True)
                        conversation.storage_dirty = False
        await asyncio.to_thread(sandbox.stop, handle(settings, row))
    except Exception as exc:
        logger.warning("sandbox_checkpoint_failed conversation_id=%s type=%s", row.conversation_id, type(exc).__name__)
        return
    async with sessions.begin() as session:
        await lock_queue(session)
        await session.execute(
            delete(Sandbox).where(
                Sandbox.conversation_id == row.conversation_id,
                Sandbox.worker_id == worker_id,
                Sandbox.state == "dying",
            )
        )


async def prune_dead(
    sessions: async_sessionmaker, settings: WorkerSettings,
) -> None:
    cutoff = datetime.now(UTC) - timedelta(seconds=settings.worker_stale_seconds)
    async with sessions.begin() as session:
        await lock_queue(session)
        await session.execute(
            delete(Sandbox).where(
                Sandbox.worker_id.not_in(select(Worker.id).where(Worker.heartbeat_at > cutoff))
            )
        )


async def reconcile(
    sessions: async_sessionmaker, settings: WorkerSettings,
) -> None:
    containers = await asyncio.to_thread(sandbox.list_containers)
    async with sessions() as session:
        rows = {row.conversation_id: row for row in await session.scalars(select(Sandbox))}
    for container in containers:
        row = rows.get(container.conversation_id) if container.conversation_id else None
        if row is not None:
            continue
        try:
            async with sessions.begin() as session:
                await lock_queue(session)
                if container.conversation_id is None:
                    await asyncio.to_thread(sandbox.stop, container.name)
                elif await session.get(Sandbox, container.conversation_id) is None:
                    await asyncio.to_thread(
                        sandbox.stop, sandbox.handle(settings, container.conversation_id, name=container.name)
                    )
        except sandbox.SandboxError:
            logger.warning("sandbox_reconcile_failed name=%s", container.name)


async def cleanup(
    sessions: async_sessionmaker, settings: WorkerSettings, storage: Storage,
    worker_id: UUID,
) -> None:
    cutoff = datetime.now(UTC) - timedelta(seconds=settings.sandbox_idle_seconds)
    async with sessions.begin() as session:
        await lock_queue(session)
        pending = select(Operation.id).where(
            Operation.conversation_id == Sandbox.conversation_id,
            Operation.status.in_(ACTIVE),
        ).exists()
        expired = list(await session.scalars(
            select(Sandbox).where(
                Sandbox.worker_id == worker_id,
                or_(
                    Sandbox.state == "dying",
                    (Sandbox.state == "idle") & (Sandbox.last_used_at <= cutoff) & ~pending,
                ),
            ).with_for_update(skip_locked=True)
        ))
        for row in expired:
            row.state = "dying"
    for row in expired:
        await stop_row(sessions, settings, storage, row, worker_id)
    await reconcile(sessions, settings)
