import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from app.core.config import DatabaseSettings
from app.core.database import make_engine
from app.features.operations.waits import CHANNEL, OperationEvents


class EventTests(unittest.IsolatedAsyncioTestCase):
    async def test_notification_targets_all_matching_waiters(self):
        events = OperationEvents()
        operation_id = uuid4()
        other_id = uuid4()
        with events.register(operation_id) as first, events.register(other_id) as other:
            with events.register(operation_id) as second:
                events.on_notification(None, 0, CHANNEL, "invalid")
                self.assertFalse(first.is_set())
                events.on_notification(None, 0, CHANNEL, str(operation_id))
                self.assertTrue(first.is_set())
                self.assertTrue(second.is_set())
                self.assertFalse(other.is_set())
            self.assertEqual(events.waiters[operation_id], {first})
        self.assertFalse(events.waiters)

    async def test_listener_reconnects_and_wakes_waiters(self):
        settings = DatabaseSettings(
            database_url="postgresql+asyncpg://user:p%40ss@db/test?ssl=require&prepared_statement_cache_size=0",
        )
        engine = make_engine(settings)
        self.addAsyncCleanup(engine.dispose)
        connections = [Mock(add_listener=AsyncMock()), Mock(add_listener=AsyncMock())]
        for connection in connections:
            connection.is_closed.return_value = False
        events = OperationEvents()
        with (
            patch("app.features.operations.waits.asyncpg.connect", new=AsyncMock(side_effect=connections)) as connect,
            events.register(uuid4()) as first,
            events.register(uuid4()) as second,
        ):
            task = asyncio.create_task(events.listen(engine, settings))
            try:
                await asyncio.wait_for(first.wait(), 2)
                self.assertTrue(second.is_set())
                self.assertEqual(connect.call_args.kwargs["ssl"], "require")
                self.assertEqual(connect.call_args.kwargs["password"], "p@ss")
                self.assertNotIn("prepared_statement_cache_size", connect.call_args.kwargs)
                first.clear()
                second.clear()
                connections[0].is_closed.return_value = True
                connections[0].add_termination_listener.call_args.args[0](connections[0])
                await asyncio.wait_for(first.wait(), 3)
                self.assertTrue(second.is_set())
                self.assertEqual(connect.await_count, 2)
                for connection in connections:
                    connection.add_listener.assert_awaited_once_with(CHANNEL, events.on_notification)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        connections[1].terminate.assert_called_once()
        self.assertFalse(events.waiters)
