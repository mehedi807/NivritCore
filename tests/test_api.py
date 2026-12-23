import asyncio
import json
import os
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy import delete, update

from app.core.dependencies import get_session
from app.features.conversations.models import Conversation
from app.features.operations import service
from app.features.operations.models import Operation, Worker
from app.features.operations.waits import OperationEvents
from app.main import app
from app.workers.executor import finish
from app.workers.recovery import recover_operations
from app.workers.scheduler import claim


async def fake_session():
    yield object()


async def request(method, path, headers=None, payload=None, disconnect=None):
    messages = []
    path, _, query = path.partition("?")
    body = json.dumps(payload).encode() if payload is not None else b""
    outgoing = [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    if body:
        outgoing.append((b"content-type", b"application/json"))
    scope = {
        "type": "http", "http_version": "1.1", "scheme": "http", "method": method,
        "path": path, "query_string": query.encode(), "headers": outgoing, "server": ("localhost", 80),
    }

    received = False

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        if disconnect is None:
            await asyncio.Future()
        else:
            await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    await app(scope, receive, send)
    start, *chunks = messages
    return (
        start["status"], dict(start["headers"]),
        json.loads(b"".join(message["body"] for message in chunks)),
    )


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_admission_and_payload_errors(self):
        gateway_token = "a" * 43
        authorization = {"Authorization": "Bearer " + gateway_token}
        headers = authorization | {"Idempotency-Key": "request-1"}
        conversation = uuid4()
        route = f"/api/v1/conversations/{conversation}/runs"
        operation = SimpleNamespace(
            id=uuid4(), conversation_id=conversation, kind="run", status="queued", result=None,
            created_at=datetime.now(UTC), started_at=None, finished_at=None,
        )
        environment = {
            "DATABASE_URL": "postgresql+asyncpg://nivritcore@db/nivritcore",
            "GATEWAY_TOKENS": json.dumps({"backend": gateway_token}),
            "S3_ENDPOINT_URL": "https://example.r2.cloudflarestorage.com",
            "S3_BUCKET": "testing",
        }
        with (
            patch.dict(os.environ, environment),
            patch.dict(app.dependency_overrides, {get_session: fake_session}),
            patch.object(OperationEvents, "listen", new_callable=AsyncMock),
        ):
            async with app.router.lifespan_context(app):
                code, _, error = await request("GET", "/api/v1/tools")
                self.assertEqual(code, 401)
                self.assertEqual(error["detail"], "A valid gateway token is required")
                code, response_headers, tools = await request("GET", "/api/v1/tools", authorization)
                self.assertEqual(code, 200)
                self.assertEqual(len(tools), 8)
                self.assertNotIn("export_file", {tool["name"] for tool in tools})
                self.assertEqual(response_headers[b"cache-control"], b"private, no-store")

                with patch("app.features.operations.router.service.submit", new=AsyncMock(return_value=operation)) as submit:
                    code, result_headers, result = await request(
                        "POST", route, headers, {"language": "python", "code": "print(1)"},
                    )
                    self.assertEqual(code, 202)
                    self.assertEqual(result["id"], str(operation.id))
                    self.assertTrue(result_headers[b"location"].endswith(str(operation.id).encode()))
                    self.assertEqual(submit.call_args.args[2:6], ("backend", conversation, "request-1", "run"))
                    code, _, error = await request(
                        "POST", route, headers, {"language": "invalid", "code": "PRIVATE_CODE"},
                    )
                    self.assertEqual(code, 422)
                    self.assertNotIn("PRIVATE_CODE", json.dumps(error))
                    code, _, _ = await request(
                        "POST", route, headers, {"language": "python", "code": "a" * 3_200_001},
                    )
                    self.assertEqual(code, 413)
                    submit.assert_awaited_once()
                    code, _, _ = await request(
                        "POST", f"/api/v1/conversations/{conversation}/file-operations",
                        headers, {"kind": "export", "path": "hello.txt", "url": "https://example.org"},
                    )
                    self.assertEqual(code, 422)
                    submit.assert_awaited_once()

    async def test_file_endpoints_return_storage_metadata(self):
        conversation_id = uuid4()
        path = f"/api/v1/conversations/{conversation_id}"
        token = "a" * 43
        auth = {"Authorization": "Bearer " + token}
        digest = "a" * 64
        conversation = SimpleNamespace(
            state="active", last_used_at=datetime.now(UTC),
            files={"hello.txt": {"size": 5, "sha256": digest}},
        )
        session = SimpleNamespace(commit=AsyncMock())

        async def metadata_session():
            yield session

        with (
            patch.dict(os.environ, {
                "DATABASE_URL": "postgresql+asyncpg://nivritcore@db/nivritcore",
                "GATEWAY_TOKENS": json.dumps({"backend": token}),
                "S3_ENDPOINT_URL": "https://example.r2.cloudflarestorage.com",
                "S3_BUCKET": "testing",
            }),
            patch.dict(app.dependency_overrides, {get_session: metadata_session}),
            patch.object(OperationEvents, "listen", new_callable=AsyncMock),
            patch.object(service, "find_conversation", new=AsyncMock(return_value=conversation)) as find,
        ):
            async with app.router.lifespan_context(app):
                code, _, result = await request("GET", path + "/file?path=hello.txt", auth)
                self.assertEqual(code, 200)
                key = f"conversations/{conversation_id}/{digest}"
                self.assertEqual(result, {
                    "path": "hello.txt", "size": 5, "sha256": digest,
                    "url": f"https://example.r2.cloudflarestorage.com/testing/{key}",
                })
                find.assert_awaited_with(session, "backend", conversation_id, lock=True)
                code, _, files = await request("GET", path + "/files", auth)
                self.assertEqual(code, 200)
                self.assertEqual(files, [result])
                code, _, _ = await request("GET", path + "/file?path=missing.txt", auth)
                self.assertEqual(code, 404)
                code, _, _ = await request("GET", path + "/file?path=hello.txt")
                self.assertEqual(code, 401)


class OperationStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        gateway_token = "a" * 43
        self.authorization = {"Authorization": "Bearer " + gateway_token}
        self.operation = SimpleNamespace(
            id=uuid4(), conversation_id=uuid4(), kind="run", status="queued", result=None,
            created_at=datetime.now(UTC), started_at=None, finished_at=None,
        )
        self.path = f"/api/v1/conversations/{self.operation.conversation_id}/operations/{self.operation.id}"
        self.enterContext(patch.dict(os.environ, {
            "DATABASE_URL": "postgresql+asyncpg://nivritcore@db/nivritcore",
            "GATEWAY_TOKENS": json.dumps({"backend": gateway_token}),
            "S3_ENDPOINT_URL": "https://example.r2.cloudflarestorage.com",
            "S3_BUCKET": "testing",
            "MAX_WAIT_SECONDS": "10",
        }))
        self.enterContext(patch.object(OperationEvents, "listen", new_callable=AsyncMock))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.events = app.state.operation_events
        self.checked_out = 0
        self.closed = asyncio.Queue()

        @asynccontextmanager
        async def session():
            self.checked_out += 1
            try:
                yield object()
            finally:
                self.checked_out -= 1
                self.closed.put_nowait(None)

        app.state.session_factory = session
        self.get_operation = self.enterContext(patch.object(
            service, "get_operation", new_callable=AsyncMock, return_value=self.operation,
        ))

    async def status(self, query="", disconnect=None):
        return await request("GET", self.path + query, self.authorization, disconnect=disconnect)

    def complete(self):
        self.operation.status = "succeeded"
        self.operation.result = {"reason": None, "stdout": "done"}
        self.operation.finished_at = datetime.now(UTC)

    async def park(self, query="?wait=10", disconnect=None):
        task = asyncio.create_task(self.status(query, disconnect))
        self.addAsyncCleanup(self.cancel, task)
        await asyncio.wait_for(self.closed.get(), 2)
        self.assertEqual(self.checked_out, 0)
        self.assertFalse(task.done())
        return task

    @staticmethod
    async def cancel(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_zero_wait_preserves_response_and_invalid_wait_is_rejected(self):
        for query in ("", "?wait=0"):
            code, headers, body = await self.status(query)
            self.assertEqual(code, 200)
            self.assertEqual(body["status"], "queued")
            self.assertEqual(headers[b"retry-after"], b"1")
            self.assertNotIn(b"location", headers)
        for query in ("?wait=-1", "?wait=11", "?wait=1.5", "?wait=invalid"):
            code, _, error = await self.status(query)
            self.assertEqual(code, 422)
            self.assertEqual(error["detail"][0]["loc"], ["query", "wait"])
        self.assertEqual(self.get_operation.await_count, 2)
        self.assertFalse(self.events.waiters)

    async def test_terminal_immediate(self):
        self.complete()
        for query in ("", "?wait=0", "?wait=10"):
            code, headers, body = await asyncio.wait_for(self.status(query), 2)
            self.assertEqual(code, 200)
            self.assertEqual(body["result"]["stdout"], "done")
            self.assertNotIn(b"retry-after", headers)
            self.assertNotIn(b"location", headers)
        self.assertFalse(self.events.waiters)

    async def test_timeout_returns_current_operation(self):
        task = await self.park("?wait=1")
        self.operation.status = "running"
        code, headers, body = await asyncio.wait_for(task, 2)
        self.assertEqual(code, 202)
        self.assertEqual(body["status"], "running")
        self.assertEqual(headers[b"retry-after"], b"1")
        self.assertEqual(headers[b"location"].decode(), self.path)
        self.assertEqual(self.get_operation.await_count, 2)
        self.assertFalse(self.events.waiters)

    async def test_missed_notification_still_returns_terminal_result(self):
        task = await self.park("?wait=1")
        self.complete()
        code, headers, body = await asyncio.wait_for(task, 2)
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "succeeded")
        self.assertNotIn(b"retry-after", headers)
        self.assertEqual(self.get_operation.await_count, 2)
        self.assertFalse(self.events.waiters)

    async def test_notification_wakes_all_waiters_and_releases_sessions(self):
        first = await self.park()
        second = await self.park()
        self.assertEqual(len(self.events.waiters[self.operation.id]), 2)
        self.complete()
        self.events.wake(self.operation.id)
        for task in (first, second):
            code, _, body = await asyncio.wait_for(task, 2)
            self.assertEqual(code, 200)
            self.assertEqual(body["status"], "succeeded")
        self.assertEqual(self.get_operation.await_count, 4)
        self.assertEqual(self.checked_out, 0)
        self.assertFalse(self.events.waiters)

    async def test_notification_during_initial_read_is_not_lost(self):
        active = SimpleNamespace(**vars(self.operation))

        async def check(*args):
            if self.get_operation.await_count == 1:
                self.complete()
                self.events.wake(self.operation.id)
                return active
            return self.operation

        self.get_operation.side_effect = check
        code, _, body = await asyncio.wait_for(self.status("?wait=10"), 2)
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "succeeded")
        self.assertEqual(self.get_operation.await_count, 2)
        self.assertFalse(self.events.waiters)

    async def test_access_errors_and_mid_wait_deletion(self):
        code, _, _ = await request("GET", self.path + "?wait=10")
        self.assertEqual(code, 401)
        self.get_operation.assert_not_awaited()
        for status, error_code in (
            (404, "conversation_not_found"), (404, "operation_not_found"),
            (410, "conversation_expired"), (410, "conversation_deleted"),
        ):
            self.get_operation.side_effect = service.ServiceError(status, error_code, error_code)
            code, _, error = await self.status("?wait=10")
            self.assertEqual(code, status)
            self.assertEqual(error["error"]["code"], error_code)
            self.assertFalse(self.events.waiters)
            self.closed.get_nowait()

        self.get_operation.side_effect = None
        task = await self.park()
        self.get_operation.side_effect = service.ServiceError(410, "conversation_deleted", "deleted")
        self.events.wake(self.operation.id)
        code, _, error = await asyncio.wait_for(task, 2)
        self.assertEqual(code, 410)
        self.assertEqual(error["error"]["code"], "conversation_deleted")
        self.assertFalse(self.events.waiters)

    async def test_disconnect_and_cancellation_unregister_waiters(self):
        disconnect = asyncio.Event()
        task = await self.park(disconnect=disconnect)
        disconnect.set()
        await asyncio.wait_for(task, 2)
        self.assertFalse(self.events.waiters)
        self.assertEqual(self.checked_out, 0)
        task = await self.park()
        await self.cancel(task)
        self.assertFalse(self.events.waiters)
        self.assertEqual(self.checked_out, 0)


@unittest.skipUnless(os.environ.get("NIVRITCORE_TEST_DATABASE_URL"), "requires a migrated test PostgreSQL database")
class OperationDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        token = "a" * 43
        self.authorization = {"Authorization": "Bearer " + token}
        self.enterContext(patch.dict(os.environ, {
            "DATABASE_URL": os.environ["NIVRITCORE_TEST_DATABASE_URL"],
            "GATEWAY_TOKENS": json.dumps({"wait-test": token, "other": "b" * 43}),
            "S3_ENDPOINT_URL": "https://example.r2.cloudflarestorage.com",
            "S3_BUCKET": "testing",
            "MAX_WAIT_SECONDS": "60",
            "RETENTION_DAYS": "30",
        }))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        self.sessions = app.state.session_factory
        self.events = app.state.operation_events
        with self.events.register(uuid4()) as ready:
            await asyncio.wait_for(ready.wait(), 10)
        self.closed = asyncio.Queue()

        @asynccontextmanager
        async def session():
            async with self.sessions() as current:
                yield current
            self.closed.put_nowait(None)

        app.state.session_factory = session
        self.conversation_id = uuid4()
        self.worker_id = uuid4()
        now = datetime.now(UTC)
        async with self.sessions.begin() as session:
            session.add_all([
                Conversation(id=self.conversation_id, application_id="wait-test"),
                Worker(
                    id=self.worker_id, hostname="wait-test", started_at=now, heartbeat_at=now,
                    capacity=1, tools={},
                ),
            ])
        self.addAsyncCleanup(self.cleanup_rows)
        code, _, submitted = await request(
            "POST", f"/api/v1/conversations/{self.conversation_id}/runs",
            self.authorization | {"Idempotency-Key": str(uuid4())},
            {"language": "python", "code": "print('done')"},
        )
        self.assertEqual(code, 202)
        self.closed.get_nowait()
        claimed = await claim(self.sessions, app.state.settings.worker_stale_seconds, self.worker_id)
        self.assertIsNotNone(claimed)
        self.operation, _ = claimed
        self.assertEqual(str(self.operation.id), submitted["id"])

    async def cleanup_rows(self):
        async with self.sessions.begin() as session:
            await session.execute(delete(Operation).where(Operation.conversation_id == self.conversation_id))
            await session.execute(delete(Conversation).where(Conversation.id == self.conversation_id))
            await session.execute(delete(Worker).where(Worker.id == self.worker_id))

    async def create_operation(self, status):
        operation = Operation(
            conversation_id=self.conversation_id, kind="run", status=status,
            worker_id=uuid4() if status == "running" else None,
            started_at=datetime.now(UTC) if status == "running" else None,
        )
        async with self.sessions.begin() as session:
            session.add(operation)
        return operation

    def path(self, operation_id):
        return f"/api/v1/conversations/{self.conversation_id}/operations/{operation_id}"

    async def park(self, operation_id, wait=10):
        task = asyncio.create_task(request(
            "GET", self.path(operation_id) + f"?wait={wait}", self.authorization,
        ))
        self.addAsyncCleanup(OperationStatusTests.cancel, task)
        await asyncio.wait_for(self.closed.get(), 5)
        self.assertEqual(self.sessions.kw["bind"].pool.checkedout(), 0)
        self.assertFalse(task.done())
        return task

    async def test_finish_notifies_after_commit(self):
        task = await self.park(self.operation.id)
        await finish(self.sessions, self.operation, {"reason": None, "stdout": "done"}, {})
        code, _, body = await asyncio.wait_for(task, 3)
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "succeeded")
        self.assertEqual(body["result"]["stdout"], "done")

    async def test_recovery_notifications_require_commit(self):
        task = await self.park(self.operation.id)
        condition = Operation.id == self.operation.id
        with self.events.register(self.operation.id) as event:
            async with self.sessions() as session:
                await recover_operations(session, condition)
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(event.wait(), 0.1)
                await session.rollback()
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(event.wait(), 0.1)
            self.assertFalse(task.done())
            async with self.sessions.begin() as session:
                await recover_operations(session, condition)
            await asyncio.wait_for(event.wait(), 3)
        code, _, body = await asyncio.wait_for(task, 3)
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["result"]["reason"], "interrupted")

    async def test_missed_notification_is_recovered_at_deadline(self):
        task = await self.park(self.operation.id, wait=1)
        async with self.sessions.begin() as session:
            await session.execute(
                update(Operation).where(Operation.id == self.operation.id).values(
                    status="succeeded", result={"reason": None}, finished_at=datetime.now(UTC),
                )
            )
        code, _, body = await asyncio.wait_for(task, 3)
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "succeeded")

    async def test_delete_wakes_running_and_queued_waiters_and_purge_can_be_monitored(self):
        queued = await self.create_operation("queued")
        running_wait = await self.park(self.operation.id)
        queued_wait = await self.park(queued.id)
        async with self.sessions() as session:
            purge = await service.delete_conversation(session, "wait-test", self.conversation_id)
        for task in (running_wait, queued_wait):
            code, _, body = await asyncio.wait_for(task, 3)
            self.assertEqual(code, 410)
            self.assertEqual(body["error"]["code"], "conversation_deleted")
        await finish(self.sessions, self.operation, {"reason": None}, {})
        async with self.sessions.begin() as session:
            purge = await session.get(Operation, purge.id)
            purge.status = "running"
            purge.worker_id = uuid4()
        purge_wait = await self.park(purge.id)
        await finish(self.sessions, purge, {"reason": None}, {})
        code, _, body = await asyncio.wait_for(purge_wait, 3)
        self.assertEqual(code, 200)
        self.assertEqual(body["status"], "succeeded")

    async def test_owner_and_expiry_checks(self):
        code, _, _ = await request(
            "GET", self.path(self.operation.id) + "?wait=10", {"Authorization": "Bearer " + "b" * 43},
        )
        self.assertEqual(code, 404)
        code, _, _ = await request("GET", self.path(uuid4()) + "?wait=10", self.authorization)
        self.assertEqual(code, 404)
        task = await self.park(self.operation.id, wait=1)
        async with self.sessions.begin() as session:
            await session.execute(
                update(Conversation).where(Conversation.id == self.conversation_id).values(
                    last_used_at=datetime.now(UTC) - timedelta(days=31),
                )
            )
        code, _, body = await asyncio.wait_for(task, 3)
        self.assertEqual(code, 410)
        self.assertEqual(body["error"]["code"], "conversation_expired")


if __name__ == "__main__":
    unittest.main()
