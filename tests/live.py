"""Exercise a running NivritCore API with its configured gVisor worker and S3 bucket."""

import argparse
import http.client
import json
import os
import time
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

import boto3
from botocore.config import Config

FIXTURES = Path(__file__).parent
MAX_RUN_SECONDS = 300
MAX_FILE_BYTES = 200_000_000
MAX_SAVED_BYTES = 500_000_000


class API:
    def __init__(self, url: str, token: str, storage, wait_seconds: int = 55):
        self.url = url.rstrip("/")
        self.token = token
        self.storage = storage
        self.wait_seconds = wait_seconds

    def request(self, method, path, payload=None, *, key=None, expect=200, timeout=20):
        headers = {"Authorization": f"Bearer {self.token}"}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        if key is not None:
            headers["Idempotency-Key"] = key
        request = Request(self.url + path, data=body, headers=headers, method=method)
        with self.open_response(request, timeout) as response:
            assert response.status in (expect if isinstance(expect, tuple) else (expect,)), (
                method, path, response.status, response.read(1024).decode(errors="replace")
            )
            return json.loads(response.read())

    @staticmethod
    def open_response(request, timeout):
        try:
            return urlopen(request, timeout=timeout)
        except HTTPError as error:
            return error

    def submit(self, conversation, kind, payload, key=None):
        path = f"{conversation}/{'runs' if kind == 'run' else 'file-operations'}"
        return self.request("POST", path, payload, key=key or str(uuid4()), expect=(200, 202))

    def wait(self, conversation, operation, reason=None):
        path = f"{conversation}/operations/{operation['id']}?wait={self.wait_seconds}"
        until = time.monotonic() + 480
        while time.monotonic() < until:
            current = self.request("GET", path, expect=(200, 202), timeout=max(20, self.wait_seconds + 10))
            if current["status"] in ("succeeded", "failed"):
                assert current["result"]["reason"] == reason, current["result"]
                return current
            time.sleep(1)
        raise AssertionError(f"Operation {operation['id']} did not finish")

    def run(self, conversation, code, *, language="python", reason=None):
        return self.wait(conversation, self.submit(conversation, "run", {"language": language, "code": code}), reason)

    def read(self, conversation, path):
        return self.wait(conversation, self.submit(conversation, "file", {"kind": "read", "path": path}))["result"]["text"].encode("utf-8")

    def get(self, conversation, path):
        return self.wait(conversation, self.submit(conversation, "file", {"kind": "get", "path": path}))["result"]["file"]

    def read_object(self, file):
        assert "url" not in file
        body = self.storage.get_object(Bucket=file["bucket"], Key=file["key"])["Body"]
        try:
            return body.read()
        finally:
            body.close()

    def disconnect_after_submission(self, conversation, payload, key):
        parsed = urlsplit(self.url)
        transport = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        connection = transport(parsed.hostname, port=parsed.port, timeout=10)
        try:
            connection.request(
                "POST", parsed.path + conversation + "/runs", body=json.dumps(payload),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + self.token,
                    "Idempotency-Key": key,
                },
            )
        finally:
            connection.close()


def verify_files(api, conversation):
    created = api.run(conversation, (FIXTURES / "render_fixtures.py").read_text())
    expected = {"sample." + suffix for suffix in ("txt", "py", "pdf", "docx", "xlsx", "pptx", "png", "mp4")}
    assert "files" not in created["result"]
    created_files = {file["path"]: file for file in api.request("GET", conversation + "/files")}
    assert set(created_files) == expected
    assert all({"url", "bucket", "key"}.isdisjoint(file) for file in created_files.values())
    assert api.read_object(api.get(conversation, "sample.png")).startswith(b"\x89PNG")
    summary = json.loads(created["result"]["stdout"])
    print("Video workload:", json.dumps(summary, sort_keys=True))
    elapsed = (
        datetime.fromisoformat(created["finished_at"])
        - datetime.fromisoformat(created["created_at"])
    ).total_seconds()
    print(f"Video operation wall time: {elapsed:.3f} seconds")
    assert elapsed <= MAX_RUN_SECONDS, (
        f"Video operation took {elapsed:.3f} seconds, over {MAX_RUN_SECONDS} seconds"
    )
    assert summary["total_seconds"] <= MAX_RUN_SECONDS, (
        f"Video script took {summary['total_seconds']} seconds, over {MAX_RUN_SECONDS} seconds"
    )
    assert (summary["width"], summary["height"]) == (1920, 1080), summary
    assert (summary["duration_s"], summary["fps"]) == (30, 30), summary
    files = {item["path"]: item["size"] for item in api.request("GET", conversation + "/files")}
    video_bytes = files["sample.mp4"]
    saved_bytes = sum(files.values())
    print(f"Video file: {video_bytes} bytes; saved folder: {saved_bytes} bytes")
    assert video_bytes <= MAX_FILE_BYTES, (
        f"Video file is {video_bytes} bytes, over {MAX_FILE_BYTES} bytes"
    )
    assert saved_bytes <= MAX_SAVED_BYTES, (
        f"Saved folder is {saved_bytes} bytes, over {MAX_SAVED_BYTES} bytes"
    )
    edited = api.run(conversation, (FIXTURES / "edit_fixtures.py").read_text())
    assert "files" not in edited["result"]
    edited_files = {file["path"]: file for file in api.request("GET", conversation + "/files")}
    assert set(edited_files) == expected
    for name, signature in (
        ("sample.txt", b"Edited text"), ("sample.py", b"print(43)"), ("sample.pdf", b"%PDF"),
        ("sample.docx", b"PK"), ("sample.xlsx", b"PK"), ("sample.pptx", b"PK"),
        ("sample.png", b"\x89PNG"), ("sample.mp4", b"\x00\x00\x00"),
    ):
        assert {"url", "bucket", "key"}.isdisjoint(edited_files[name])
        assert api.read_object(api.get(conversation, name)).startswith(signature), name
    return api.get(conversation, "sample.txt")["bucket"]


def verify_runs(api, conversation, *, long_run: bool, capacity: bool):
    payload = {
        "language": "python",
        "code": "from pathlib import Path\np=Path('count.txt')\np.write_text(str(1+int(p.read_text()) if p.exists() else 1))",
    }
    key = str(uuid4())
    api.disconnect_after_submission(conversation, payload, key)
    initial = api.submit(conversation, "run", payload, key)
    completed = api.wait(conversation, initial)
    retry = api.submit(conversation, "run", payload, key)
    assert retry["id"] == completed["id"] and retry["status"] == "succeeded"
    assert "files" not in completed["result"]
    assert api.read(conversation, "count.txt") == b"1"
    api.request(
        "POST", conversation + "/runs", {"language": "python", "code": "print('different')"},
        key=key, expect=409,
    )
    first = api.submit(conversation, "run", {
        "language": "shell",
        "code": "sleep 5; printf 'first' > ordered.txt",
    })
    second = api.submit(conversation, "run", {
        "language": "node",
        "code": "import fs from 'node:fs'; if (fs.readFileSync('ordered.txt', 'utf8') !== 'first') process.exit(1);",
    })
    if capacity:
        created = api.request("POST", "/api/v1/conversations", {"user_id": str(uuid4())}, expect=201)
        other = "/api/v1/conversations/" + created["id"]
        try:
            busy = api.request(
                "POST", other + "/runs", {"language": "python", "code": "pass"},
                key=str(uuid4()), expect=503,
            )
            assert busy["error"]["code"] == "busy"
        finally:
            api.request("DELETE", "/api/v1/workspaces/" + created["workspace_id"], expect=202)
    api.wait(conversation, first)
    api.wait(conversation, second)
    if long_run:
        api.run(conversation, "import time; time.sleep(295); print('long run completed')")


def verify_isolation(api, conversation, *, limits: bool):
    result = api.run(conversation, """
import os
import socket
from pathlib import Path
assert not any('KEY' in name or 'TOKEN' in name for name in os.environ)
assert not Path('/var/run/docker.sock').exists()
assert not os.access('/nivrit-input', os.R_OK)
assert not os.access('/nivrit-output', os.W_OK)
assert all(name == 'lo' for _, name in socket.if_nameindex())
print('x' * 1100000)
""")
    assert result["result"]["stdout_truncated"]
    if limits:
        api.run(conversation, "data=[]\nwhile True: data.append(bytearray(16 * 1024 * 1024))", reason="memory_limit")
        api.run(conversation, "from pathlib import Path; assert Path('sample.txt').read_text() == 'Edited text\\n'; print('server still usable')")


def verify_links(api, conversation, download):
    written = api.wait(conversation, api.submit(
        conversation, "file", {"kind": "write", "path": "direct.txt", "text": "written"},
    ))
    assert {"url", "bucket", "key"}.isdisjoint(written["result"]["file"])
    assert api.read(conversation, "direct.txt") == b"written"
    edited = api.wait(conversation, api.submit(
        conversation, "file",
        {"kind": "edit", "path": "direct.txt", "old_text": "written", "new_text": "edited"},
    ))
    assert {"url", "bucket", "key"}.isdisjoint(edited["result"]["file"])
    assert api.read_object(api.get(conversation, "direct.txt")) == b"edited"
    removed = api.wait(conversation, api.submit(
        conversation, "file", {"kind": "remove", "path": "direct.txt"},
    ))
    assert removed["result"]["reason"] is None
    api.request("GET", conversation + "/file?path=direct.txt", expect=404)
    if download:
        operation = api.submit(conversation, "file", {"kind": "import", "path": "uploaded.txt", "url": download})
        imported = api.wait(conversation, operation)
        assert {"url", "bucket", "key"}.isdisjoint(imported["result"]["file"])
        assert api.read(conversation, "uploaded.txt") == b"uploaded\n"
        edited = api.run(conversation, "from pathlib import Path\np=Path('uploaded.txt')\np.write_text(p.read_text().upper())")
        assert "files" not in edited["result"]
        assert api.read(conversation, "uploaded.txt") == b"UPLOADED\n"


def verify_startup(api, conversation):
    api.run(conversation, """
with open('startup-fixture.bin', 'wb') as file:
    for _ in range(90):
        file.write(b'0' * 1_000_000)
""")
    operation = api.submit(
        conversation, "file",
        {"kind": "write", "path": "startup-marker.txt", "text": "marker"},
    )
    api.wait(conversation, operation)
    operation = api.run(
        conversation,
        "from pathlib import Path\n"
        "assert Path('startup-fixture.bin').stat().st_size == 90_000_000\n"
        "assert Path('startup-marker.txt').read_text() == 'marker'",
    )
    started = datetime.fromisoformat(operation["result"]["code_started_at"])
    admitted = datetime.fromisoformat(operation["created_at"])
    latency = (started - admitted).total_seconds()
    print(f"Sandbox startup after local write: {latency:.3f} seconds")
    assert latency <= 5, f"Startup with a warm 90 MB workspace took {latency:.3f} seconds"
    reused = api.run(
        conversation,
        "from pathlib import Path\n"
        "assert Path('startup-fixture.bin').stat().st_size == 90_000_000\n"
        "assert Path('startup-marker.txt').read_text() == 'marker'",
    )
    started = datetime.fromisoformat(reused["result"]["code_started_at"])
    admitted = datetime.fromisoformat(reused["created_at"])
    latency = (started - admitted).total_seconds()
    print(f"Reused sandbox startup: {latency:.3f} seconds")
    assert latency <= 1, f"Reused sandbox startup took {latency:.3f} seconds"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--wait-seconds", type=int, default=55, help="operation status wait per request")
    parser.add_argument("--long-run", action="store_true", help="include a roughly five-minute run")
    parser.add_argument("--capacity", action="store_true", help="verify busy on a server configured with one slot")
    parser.add_argument("--limits", action="store_true", help="include the sandbox memory-limit probe")
    parser.add_argument("--startup", action="store_true", help="check startup latency with a warm 90 MB workspace")
    parser.add_argument("--keep", action="store_true", help="keep the fixtures for a restart check")
    parser.add_argument("--resume", help="verify files in a previously kept conversation")
    args = parser.parse_args()
    if not 0 <= args.wait_seconds <= 110:
        parser.error("--wait-seconds must be between 0 and 110")
    storage = boto3.client(
        "s3", endpoint_url=os.environ["S3_ENDPOINT_URL"], region_name=os.environ.get("S3_REGION", "auto"),
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                      request_checksum_calculation="when_required", response_checksum_validation="when_required"),
    )
    api = API(args.url, os.environ["NIVRITCORE_TEST_GATEWAY_TOKEN"], storage, args.wait_seconds)
    if args.resume:
        assert api.read("/api/v1/conversations/" + args.resume, "sample.txt") == b"Edited text\n"
        print("Saved files survived the restart")
        return
    api.request("GET", "/health")
    tools = api.request("GET", "/api/v1/runtime")
    assert {"python", "node", "ffmpeg", "pango"} <= tools.keys()
    created = api.request("POST", "/api/v1/conversations", {"user_id": str(uuid4())}, expect=201)
    conversation = "/api/v1/conversations/" + created["id"]
    print(f"Conversation {conversation.rsplit('/', 1)[1]}", flush=True)
    bucket = None
    try:
        bucket = verify_files(api, conversation)
        verify_runs(api, conversation, long_run=args.long_run, capacity=args.capacity)
        verify_isolation(api, conversation, limits=args.limits)
        verify_links(api, conversation, os.environ.get("NIVRITCORE_TEST_DOWNLOAD_URL"))
        if args.startup:
            verify_startup(api, conversation)
        if other_token := os.environ.get("NIVRITCORE_TEST_SECOND_GATEWAY_TOKEN"):
            API(args.url, other_token, storage).request("GET", conversation + "/files", expect=404)
    finally:
        if not args.keep:
            api.wait(conversation, api.request("DELETE", conversation, expect=(200, 202)))
            error = api.request("GET", conversation, expect=410)
            assert error["error"]["code"] == "conversation_deleted"
            if bucket is not None:
                objects = storage.list_objects_v2(
                    Bucket=bucket,
                    Prefix=f"conversations/{conversation.rsplit('/', 1)[1]}/",
                )
                assert not objects.get("Contents")
            api.request("DELETE", "/api/v1/workspaces/" + created["workspace_id"], expect=202)
    print("Live checks passed")


if __name__ == "__main__":
    main()
