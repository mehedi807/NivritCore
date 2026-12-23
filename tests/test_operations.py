import hashlib
import io
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from app.core.config import WorkerSettings
from app.features.operations import jobs, sandbox, service, transfers
from app.features.operations.schemas import validate_path
from app.features.operations.storage import Storage, file_info, validate_manifest


def settings(**overrides):
    values = {
        "database_url": "postgresql+asyncpg://nivritcore@db/nivritcore",
        "s3_endpoint_url": "https://example.r2.cloudflarestorage.com",
        "s3_bucket": "testing",
        "s3_access_key_id": "testing",
        "s3_secret_access_key": "testing",
        "transfer_hosts": {"files.example.org"},
    }
    return WorkerSettings(_env_file=None, **(values | overrides))


class MemoryStorage:
    def __init__(self):
        self.objects = {}

    def restore(self, conversation_id, info, target):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.objects[conversation_id, info["sha256"]])

    def put(self, conversation_id, digest, path):
        self.objects[conversation_id, digest] = path.read_bytes()

    def prune(self, conversation_id, files):
        keep = {info["sha256"] for info in files.values()}
        for address in list(self.objects):
            if address[0] == conversation_id and address[1] not in keep:
                del self.objects[address]


class OperationTests(unittest.TestCase):
    def setUp(self):
        self.settings = settings()
        self.storage = MemoryStorage()
        self.conversation_id = uuid4()

    def job(self, kind, payload, manifest=None):
        with tempfile.TemporaryDirectory() as root:
            return jobs.execute(
                self.settings, self.storage, self.conversation_id, uuid4(),
                kind, payload, manifest or {}, Path(root),
            )

    def test_write_edit_remove_and_purge(self):
        result, saved = self.job("write", {"path": "docs/file.txt", "text": "hello\r\n"})
        self.assertIsNone(result["reason"])
        created = result["file"]
        digest = hashlib.sha256(b"hello\r\n").hexdigest()
        key = f"conversations/{self.conversation_id}/{digest}"
        self.assertEqual(created, {
            "path": "docs/file.txt", "size": 7, "sha256": digest,
            "url": f"https://example.r2.cloudflarestorage.com/testing/{key}",
        })
        self.assertEqual(result["files"]["created"], [created])
        repeated, _ = self.job("write", {"path": "docs/file.txt", "text": "hello\r\n"}, saved)
        self.assertEqual(repeated["file"], created)
        self.assertEqual(repeated["files"]["created"], [])
        self.assertEqual(repeated["files"]["changed"], [])
        result, edited = self.job(
            "edit", {"path": "docs/file.txt", "old_text": "hello\r\n", "new_text": "hi\n"}, saved,
        )
        self.assertEqual(result["files"]["changed"], [result["file"]])
        self.assertNotEqual(result["file"]["url"], created["url"])
        self.assertEqual(self.storage.objects[self.conversation_id, edited["docs/file.txt"]["sha256"]], b"hi\n")
        result, empty = self.job("remove", {"path": "docs/file.txt"}, edited)
        self.assertEqual(empty, {})
        self.assertEqual(result["files"]["deleted"], ["docs/file.txt"])
        other = uuid4()
        self.storage.objects[other, "digest"] = b"private"
        result, _ = self.job("purge", {}, empty)
        self.assertIsNone(result["reason"])
        self.assertEqual(self.storage.objects, {(other, "digest"): b"private"})

    def test_failed_edit_preserves_manifest(self):
        _, saved = self.job("write", {"path": "file.txt", "text": "aaa"})
        result, unchanged = self.job(
            "edit", {"path": "file.txt", "old_text": "aa", "new_text": "b"}, saved,
        )
        self.assertEqual(result["reason"], "edit_conflict")
        self.assertEqual(saved, unchanged)
        self.assertNotIn("file", result)

    def test_import_returns_uploaded_object_reference(self):
        def download(settings, url, path):
            path.write_bytes(b"imported")

        with patch.object(jobs, "transfer_file", side_effect=download):
            result, saved = self.job("import", {"path": "upload.txt", "url": "https://files.example.org/file"})
        self.assertIsNone(result["reason"])
        self.assertEqual(result["files"]["created"], [result["file"]])
        self.assertEqual(self.storage.objects[self.conversation_id, saved["upload.txt"]["sha256"]], b"imported")

    def test_run_restores_and_persists_changed_files(self):
        _, saved = self.job("write", {"path": "file.txt", "text": "before"})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            container = SimpleNamespace(
                input=root / "in", output=root / "out", created=True,
            )

            def fake_ensure(worker_id, conversation_id, settings, prepare=None):
                container.input.mkdir()
                container.output.mkdir()
                if prepare is not None:
                    prepare(container.input)
                return container

            def fake_submit(handle, operation_id, spec, timeout):
                self.assertEqual((handle.input / "files" / "file.txt").read_text(), "before")
                output = handle.output / f"files-{operation_id}"
                output.mkdir()
                (output / "file.txt").write_text("after")
                return {"reason": "code_error", "stdout": "", "stderr": "test failure"}

            with (
                patch.object(sandbox, "ensure", side_effect=fake_ensure),
                patch.object(sandbox, "submit", side_effect=fake_submit),
            ):
                result, after = self.job("run", {"language": "python", "code": "example"}, saved)
        self.assertEqual(result["reason"], "code_error")
        self.assertEqual(
            result["files"]["changed"],
            [file_info(self.settings, self.conversation_id, "file.txt", after["file.txt"]).model_dump()],
        )
        self.assertEqual(self.storage.objects[self.conversation_id, after["file.txt"]["sha256"]], b"after")

    def test_failed_run_keeps_previous_files(self):
        _, saved = self.job("write", {"path": "file.txt", "text": "before"})
        with (
            patch.object(sandbox, "ensure", return_value=SimpleNamespace()),
            patch.object(sandbox, "submit", return_value={"reason": "memory_limit"}),
        ):
            result, after = self.job("run", {"language": "python", "code": "example"}, saved)
        self.assertEqual(result["reason"], "memory_limit")
        self.assertEqual(saved, after)

    def test_file_paths_and_manifest_limits(self):
        for path in ("", "../file", "a//b", "/file", "a/./b", "a\\b", "a\n", "a/" + "x" * 256):
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_path(path)
        self.assertEqual(validate_path("বাংলা/report.txt"), "বাংলা/report.txt")
        limits = settings(max_file_bytes=4, max_saved_bytes=6)
        for manifest in (
            {"a": {"size": 5}},
            {"a": {"size": 4}, "b": {"size": 3}},
            {"a": {"size": 1}, "a/b": {"size": 1}},
        ):
            with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                validate_manifest(manifest, limits)

    def test_sandbox_flags(self):
        conversation = uuid4()
        flags = sandbox.sandbox_options(self.settings, conversation)
        self.assertIn("--runtime=runsc", flags)
        self.assertIn("--network=none", flags)
        self.assertIn("--read-only", flags)
        self.assertIn("--security-opt=no-new-privileges", flags)
        self.assertIn("--memory-swap=1073741824", flags)
        self.assertIn("--label=org.nivritcore.sandbox=true", flags)
        self.assertIn(f"--label=org.nivritcore.conversation={conversation}", flags)
        self.assertTrue(any(flag.startswith("--pids-limit=") for flag in flags))
        self.assertTrue(any(flag.startswith("--tmpfs=/workspace") for flag in flags))
        self.assertTrue(any(flag.startswith("--tmpfs=/tmp") for flag in flags))


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.settings = settings()

    def test_wrong_hosts_credentials_and_protocols(self):
        urls = (
            "http://files.example.org/file",
            "https://files.example.org.evil.example/path",
            "https://secret@files.example.org/file",
            "https://files.example.org:8000/file",
            "https://files.example.org/file#fragment",
        )
        for url in urls:
            with self.subTest(url=url), self.assertRaises(transfers.TransferError):
                transfers.target(url, self.settings)

    def test_dns_is_pinned_and_private_addresses_are_rejected(self):
        url = "https://files.example.org/file?signature=abc%2Fdef"
        with patch.object(transfers.socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("1.1.1.1", 443))]):
            connection, path = transfers.target(url, self.settings)
        self.assertEqual(connection.address, "1.1.1.1")
        self.assertEqual(connection.host, "files.example.org")
        self.assertEqual(path, "/file?signature=abc%2Fdef")
        with patch.object(transfers.socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("127.0.0.1", 443))]):
            with self.assertRaises(transfers.TransferError):
                transfers.target(url, self.settings)

    def test_download_without_length_cannot_cross_limit(self):
        class Response(io.BytesIO):
            def getheader(self, header):
                return None

        with tempfile.TemporaryDirectory() as root, self.assertRaises(ValueError):
            transfers.download(Response(b"abcde"), Path(root) / "file", 4, float("inf"))


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.conversation_id = uuid4()
        self.conversation = SimpleNamespace(state="active", last_used_at=datetime.now(UTC))
        self.session = SimpleNamespace(
            scalar=AsyncMock(return_value=None),
            execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
            add=Mock(),
            commit=AsyncMock(),
        )
        self.settings = settings()
        queue = patch.object(service, "lock_queue", new_callable=AsyncMock)
        conversation = patch.object(service, "find_conversation", return_value=self.conversation)
        worker = patch.object(service, "worker_available", new_callable=AsyncMock, return_value=True)
        queue.start()
        conversation.start()
        worker.start()
        self.addCleanup(queue.stop)
        self.addCleanup(conversation.stop)
        self.addCleanup(worker.stop)

    async def submit(self, code="print(1)"):
        return await service.submit(
            self.session, self.settings, "backend", self.conversation_id, "same-key",
            "run", {"language": "python", "code": code},
        )

    async def test_idempotent_retry_survives_worker_unavailability(self):
        first = await self.submit()
        self.session.scalar.return_value = first
        with patch.object(service, "worker_available", new=AsyncMock(return_value=False)):
            self.assertIs(await self.submit(), first)
        self.session.commit.assert_awaited_once()
        with self.assertRaises(service.ServiceError) as error:
            await self.submit("print(2)")
        self.assertEqual(error.exception.status, 409)

    async def test_same_conversation_waits_and_another_conversation_is_busy(self):
        self.session.execute.return_value = SimpleNamespace(all=lambda: [(uuid4(), 1)])
        with self.assertRaises(service.ServiceError) as error:
            await self.submit()
        self.assertEqual(error.exception.code, "busy")
        self.assertIsNotNone(error.exception.retry_after)
        self.session.execute.return_value = SimpleNamespace(all=lambda: [(self.conversation_id, 1)])
        self.assertEqual((await self.submit()).conversation_id, self.conversation_id)

    async def test_expiry_does_not_reopen_conversation(self):
        self.conversation.last_used_at -= timedelta(days=self.settings.retention_days + 1)
        with self.assertRaises(service.ServiceError) as error:
            await self.submit()
        self.assertEqual(error.exception.status, 410)
        self.assertEqual(error.exception.code, "conversation_expired")
        self.session.add.assert_not_called()


class StorageTests(unittest.TestCase):
    def test_s3_upload_restore_and_purge_share_tenant_prefix(self):
        storage = Storage(settings(s3_endpoint_url="https://example.r2.cloudflarestorage.com"))
        conversation = uuid4()
        data = b"test file"
        digest = hashlib.sha256(data).hexdigest()
        prefix = f"conversations/{conversation}/"
        key = prefix + digest
        reference = file_info(settings(), conversation, "test.txt", {"size": len(data), "sha256": digest})
        self.assertEqual(reference.url, f"https://example.r2.cloudflarestorage.com/testing/{key}")
        with Stubber(storage.client) as adapter, tempfile.TemporaryDirectory() as root:
            source = Path(root) / "source"
            destination = Path(root) / "restored"
            source.write_bytes(data)
            adapter.add_response("put_object", {}, {
                "Bucket": "testing", "Key": key, "Body": ANY, "ContentLength": len(data),
            })
            adapter.add_response(
                "get_object", {"Body": StreamingBody(io.BytesIO(data), len(data))},
                {"Bucket": "testing", "Key": key},
            )
            adapter.add_response(
                "list_objects_v2", {"Contents": [{"Key": key}]},
                {"Bucket": "testing", "Prefix": prefix},
            )
            adapter.add_response("delete_objects", {}, {
                "Bucket": "testing", "Delete": {"Objects": [{"Key": key}], "Quiet": True},
            })
            storage.put(conversation, digest, source)
            storage.restore(conversation, {"size": len(data), "sha256": digest}, destination)
            storage.prune(conversation, {})
            self.assertEqual(destination.read_bytes(), data)
            adapter.assert_no_pending_responses()


if __name__ == "__main__":
    unittest.main()
