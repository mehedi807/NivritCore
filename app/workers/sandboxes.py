import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import WorkerSettings
from app.features.operations import sandbox
from app.features.operations.models import Sandbox, Worker
from app.features.operations.service import lock_queue

logger = logging.getLogger("nivritcore.worker")
INVALIDATING = frozenset({"write", "edit", "remove", "import", "purge"})


def handle(settings: WorkerSettings, row: Sandbox) -> sandbox.Sandbox:
    return sandbox.Sandbox(
        row.conversation_id, row.container_name,
        *sandbox.paths(settings, row.conversation_id),
    )


async def stop_row(
    sessions: async_sessionmaker, settings: WorkerSettings, row: Sandbox, worker_id: UUID
) -> None:
    try:
        await asyncio.to_thread(sandbox.stop, handle(settings, row))
    except sandbox.SandboxError:
        logger.warning("sandbox_stop_failed conversation_id=%s", row.conversation_id)
    async with sessions.begin() as session:
        await session.execute(
            delete(Sandbox).where(
                Sandbox.conversation_id == row.conversation_id,
                Sandbox.worker_id == worker_id,
                Sandbox.state == "dying",
            )
        )


async def acquire(
    sessions: async_sessionmaker,
    settings: WorkerSettings,
    worker_id: UUID,
    conversation_id: UUID,
) -> None:
    now = datetime.now(UTC)
    stop: list[Sandbox] = []
    async with sessions.begin() as session:
        await lock_queue(session)
        row = await session.get(Sandbox, conversation_id, with_for_update=True)
        if row is not None:
            if row.worker_id == worker_id and row.state != "dying":
                row.state = "running"
                row.last_used_at = now
                return
            if row.worker_id == worker_id:
                stop.append(row)
            await session.delete(row)
            await session.flush()
        count = await session.scalar(
            select(func.count())
            .select_from(Sandbox)
            .where(Sandbox.worker_id == worker_id, Sandbox.state != "dying")
        )
        if count >= settings.per_worker_slots:
            oldest = await session.scalar(
                select(Sandbox)
                .where(Sandbox.worker_id == worker_id, Sandbox.state == "idle")
                .order_by(Sandbox.last_used_at, Sandbox.created_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if oldest is not None:
                oldest.state = "dying"
                stop.append(oldest)
        session.add(
            Sandbox(
                conversation_id=conversation_id,
                worker_id=worker_id,
                container_name=sandbox.container_name(conversation_id),
                state="running",
                last_used_at=now,
            )
        )
    for item in stop:
        await stop_row(sessions, settings, item, worker_id)


async def release(
    sessions: async_sessionmaker, worker_id: UUID, conversation_id: UUID
) -> None:
    now = datetime.now(UTC)
    async with sessions.begin() as session:
        row = await session.get(Sandbox, conversation_id, with_for_update=True)
        if row is not None and row.worker_id == worker_id and row.state == "running":
            row.state = "idle"
            row.last_used_at = now


async def discard(
    sessions: async_sessionmaker,
    settings: WorkerSettings,
    worker_id: UUID,
    conversation_id: UUID,
) -> None:
    async with sessions.begin() as session:
        row = await session.get(Sandbox, conversation_id, with_for_update=True)
        if row is None:
            return
        row.state = "dying"
        owner = row.worker_id
    if owner != worker_id:
        return
    await stop_row(sessions, settings, row, worker_id)


async def prune_dead(
    sessions: async_sessionmaker, settings: WorkerSettings
) -> None:
    cutoff = datetime.now(UTC) - timedelta(seconds=settings.worker_stale_seconds)
    async with sessions() as session:
        dead = (
            await session.scalars(
                select(Sandbox.conversation_id).where(
                    Sandbox.worker_id.not_in(
                        select(Worker.id).where(Worker.heartbeat_at > cutoff)
                    )
                )
            )
        ).all()
    for conversation_id in dead:
        async with sessions.begin() as session:
            row = await session.scalar(
                select(Sandbox)
                .where(Sandbox.conversation_id == conversation_id)
                .with_for_update(skip_locked=True)
            )
            if row is None:
                continue
            live = await session.scalar(
                select(Worker.id).where(
                    Worker.id == row.worker_id, Worker.heartbeat_at > cutoff
                )
            )
            if live is not None:
                continue
            try:
                await asyncio.to_thread(sandbox.stop, handle(settings, row))
            except sandbox.SandboxError:
                logger.warning("sandbox_stop_failed conversation_id=%s", row.conversation_id)
            await session.delete(row)


async def reconcile(
    sessions: async_sessionmaker, settings: WorkerSettings, worker_id: UUID
) -> None:
    containers = await asyncio.to_thread(sandbox.list_containers)
    async with sessions() as session:
        rows = {
            row.conversation_id: row
            for row in await session.scalars(select(Sandbox))
        }
    for container in containers:
        row = rows.get(container.conversation_id) if container.conversation_id else None
        if (
            row is not None
            and row.worker_id == worker_id
            and row.state != "dying"
            and row.container_name == container.name
        ):
            continue
        try:
            if container.conversation_id is None:
                await asyncio.to_thread(sandbox.stop, container.name)
            else:
                await asyncio.to_thread(
                    sandbox.stop,
                    sandbox.Sandbox(
                        container.conversation_id, container.name,
                        *sandbox.paths(settings, container.conversation_id),
                    ),
                )
        except sandbox.SandboxError:
            logger.warning("sandbox_reconcile_failed name=%s", container.name)
    async with sessions.begin() as session:
        await session.execute(
            delete(Sandbox).where(
                Sandbox.worker_id == worker_id,
                Sandbox.state == "dying",
            )
        )


async def cleanup(
    sessions: async_sessionmaker, settings: WorkerSettings, worker_id: UUID
) -> None:
    cutoff = datetime.now(UTC) - timedelta(seconds=settings.sandbox_idle_seconds)
    async with sessions.begin() as session:
        await lock_queue(session)
        expired = list(
            await session.scalars(
                select(Sandbox)
                .where(
                    Sandbox.worker_id == worker_id,
                    Sandbox.state == "idle",
                    Sandbox.last_used_at < cutoff,
                )
                .with_for_update(skip_locked=True)
            )
        )
        for row in expired:
            row.state = "dying"
    for row in expired:
        await stop_row(sessions, settings, row, worker_id)
    await prune_dead(sessions, settings)
    await reconcile(sessions, settings, worker_id)
