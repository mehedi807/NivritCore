import asyncio
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from logging import getLogger
from uuid import UUID

import asyncpg
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import DatabaseSettings
from app.core.database import connect_args

CHANNEL = "operation_finished"
logger = getLogger(__name__)


async def notify_operations(session: AsyncSession, operation_ids: Iterable[UUID]) -> None:
    for operation_id in operation_ids:
        await session.execute(select(func.pg_notify(CHANNEL, str(operation_id))))


class OperationEvents:
    def __init__(self) -> None:
        self.waiters: dict[UUID, set[asyncio.Event]] = {}

    @contextmanager
    def register(self, operation_id: UUID) -> Iterator[asyncio.Event]:
        event = asyncio.Event()
        events = self.waiters.setdefault(operation_id, set())
        events.add(event)
        try:
            yield event
        finally:
            events.remove(event)
            if not events:
                del self.waiters[operation_id]

    def wake(self, operation_id: UUID) -> None:
        for event in self.waiters.get(operation_id, ()):
            event.set()

    def wake_all(self) -> None:
        for events in self.waiters.values():
            for event in events:
                event.set()

    def on_notification(self, connection, pid: int, channel: str, payload: str) -> None:
        try:
            operation_id = UUID(payload)
        except ValueError:
            return
        self.wake(operation_id)

    async def listen(self, engine: AsyncEngine, settings: DatabaseSettings) -> None:
        # Use the same URL parsing and SSL settings as the SQLAlchemy pool.
        args, options = engine.dialect.create_connect_args(engine.url)
        options.pop("prepared_statement_cache_size", None)
        options.pop("prepared_statement_name_func", None)
        options.update(connect_args(settings), timeout=5, command_timeout=5)
        delay = 1
        while True:
            connection = None
            try:
                connection = await asyncpg.connect(*args, **options)
                terminated = asyncio.Event()
                connection.add_termination_listener(lambda _, event=terminated: event.set())
                await connection.add_listener(CHANNEL, self.on_notification)
                # LISTEN is committed. Recheck potentially missed changes on all subscriptions.
                self.wake_all()
                delay = 1
                await terminated.wait()
                logger.warning("operation_listener_disconnected")
            except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
                logger.warning("operation_listener_unavailable type=%s", type(exc).__name__)
            finally:
                if connection is not None and not connection.is_closed():
                    connection.terminate()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
