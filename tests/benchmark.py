"""Run on an otherwise idle disposable worker for each version, with identical limits."""

import argparse
import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from live import API


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def containers():
    return docker("ps", "-q", "--filter", "label=org.nivritcore.sandbox=true").splitlines()


def measure(api, version, mb, device):
    legacy = version == "v0.5.8"
    if legacy:
        created = api.request("POST", "/api/v1/conversations", expect=201)
        path = "/api/v1/conversations/" + created["id"]
    else:
        workspace = f"/api/v1/workspaces/{uuid4()}"
        path = workspace + "/sessions/benchmark"

    def disk():
        fields = device.read_text().split()
        return int(fields[2]) * 512, int(fields[6]) * 512

    try:
        api.run(path, f"""
import os
for i in range(0, {mb}, 100):
    with open(str(i), "wb") as f:
        for _ in range(min({mb}-i,100)):
            f.write(os.urandom(1000000))
""")
        until = time.monotonic() + 300
        while containers():
            if time.monotonic() > until:
                raise TimeoutError("Use SANDBOX_IDLE_SECONDS=10 and an idle test worker")
            time.sleep(1)
        row = {"version": version, "workspace_mb": mb}
        for mode in ("cold", "warm"):
            reads, writes = disk()
            start = time.monotonic()
            op = api.run(path, f"from pathlib import Path; assert sum(p.stat().st_size for p in Path('.').glob('*')) == {mb}000000")
            row[mode + "_wall_ms"] = round((time.monotonic() - start) * 1000)
            admitted = datetime.fromisoformat(op["created_at"])
            started = datetime.fromisoformat(op["result"]["code_started_at"])
            row[mode + "_startup_ms"] = round((started - admitted).total_seconds() * 1000)
            read_end, write_end = disk()
            row[mode + "_read_bytes"] = read_end - reads
            row[mode + "_written_bytes"] = write_end - writes
        start = time.monotonic()
        api.wait(path, api.submit(path, "file", {"kind": "list"}))
        row["list_ms"] = round((time.monotonic() - start) * 1000)
        container, = containers()
        row["idle_memory"] = docker("stats", "--no-stream", "--format", "{{.MemUsage}}", container)
        print(json.dumps(row), flush=True)
    finally:
        if legacy:
            api.wait(path, api.request("DELETE", path, expect=202))
        else:
            api.request("DELETE", workspace, expect=202)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", choices=("v0.5.8", "v0.6.0"))
    parser.add_argument("device", help="Block device name of the test SSD")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    client = API(args.url, os.environ["NIVRITCORE_TEST_GATEWAY_TOKEN"], None)
    for size in (0, 10, 400):
        measure(client, args.version, size, Path("/sys/class/block") / args.device / "stat")
