import json
import os
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from app.core.dependencies import get_session
from app.main import app


async def fake_session():
    yield object()


async def request(method, path, headers=None, payload=None):
    messages = []
    body = json.dumps(payload).encode() if payload is not None else b""
    outgoing = [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    if body:
        outgoing.append((b"content-type", b"application/json"))
    scope = {
        "type": "http", "http_version": "1.1", "scheme": "http", "method": method,
        "path": path, "query_string": b"", "headers": outgoing, "server": ("localhost", 80),
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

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
        }
        with patch.dict(os.environ, environment), patch.dict(app.dependency_overrides, {get_session: fake_session}):
            async with app.router.lifespan_context(app):
                code, _, error = await request("GET", "/api/v1/tools")
                self.assertEqual(code, 401)
                self.assertEqual(error["detail"], "A valid gateway token is required")
                code, response_headers, tools = await request("GET", "/api/v1/tools", authorization)
                self.assertEqual(code, 200)
                self.assertEqual(len(tools), 9)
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


if __name__ == "__main__":
    unittest.main()
