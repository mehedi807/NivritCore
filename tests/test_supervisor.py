import importlib.util
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

SUPERVISOR_PATH = Path(__file__).resolve().parents[1] / "sandbox" / "supervisor.py"
SPEC = importlib.util.spec_from_file_location("nivrit_supervisor", SUPERVISOR_PATH)
supervisor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(supervisor)


def alive(pid: int) -> bool:
    try:
        status = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    state = status.rsplit(")", 1)[1].split()[0]
    return state != "Z"


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.input = self.root / "input"
        self.output = self.root / "output"
        self.workspace = self.root / "workspace"
        self.tmp = self.root / "tmp"
        for directory in (self.input, self.output, self.workspace, self.tmp):
            directory.mkdir()
        self.conversation = uuid4()
        self.cwd = self.workspace / "conversations" / str(self.conversation)
        self.cwd.mkdir(parents=True)
        uid = 65532 if os.geteuid() == 0 else os.getuid()
        os.chown(self.cwd, uid, uid)
        self.root.chmod(0o755)
        patches = [
            patch.object(supervisor, "INPUT", self.input),
            patch.object(supervisor, "OUTPUT", self.output),
            patch.object(supervisor, "WORKSPACE", self.workspace),
            patch.object(supervisor, "TMP", self.tmp),
            patch.object(supervisor, "READY", self.output / "ready"),
            patch.object(supervisor, "SHUTDOWN", self.output / "shutdown"),
            patch.object(supervisor, "UID", uid),
            patch.dict(supervisor.COMMANDS, {"python": [sys.executable, "-"]}),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def spec(self, operation_id, code):
        return {
            "conversation_id": str(self.conversation),
            "language": "python",
            "code": code,
            "timeout_seconds": 10,
            "max_file_bytes": 1_000_000,
            "max_saved_bytes": 5_000_000,
            "max_saved_files": 100,
            "max_output_bytes": 65_536,
        }

    def run_job(self, spec, reason=None):
        result = supervisor.execute(spec, spec["code"].encode())
        self.assertEqual(result["reason"], reason, result)
        self.assertNotIn("files", result)

    def test_failed_and_timed_out_writes_remain(self):
        spec = self.spec(uuid4(), "open('failed', 'w').write('saved'); raise ValueError()")
        self.run_job(spec, "code_error")
        spec["code"] = "open('timeout', 'w').write('saved'); import time; time.sleep(15)"
        spec["timeout_seconds"] = 1
        self.run_job(spec, "time_limit")
        for name in ("failed", "timeout"):
            self.assertEqual((self.cwd / name).read_text(), "saved")

    def test_two_jobs_share_workspace_and_stray_process_is_killed(self):
        (self.cwd / "seed.txt").write_text("seed")
        first_id, second_id = uuid4(), uuid4()
        first = self.spec(
            first_id,
            """
import pathlib, subprocess
child = subprocess.Popen(["/bin/sleep", "60"])
pathlib.Path("stray.pid").write_text(str(child.pid))
pathlib.Path("shared.txt").write_text("first")
""",
        )
        self.run_job(first)
        pid = int((self.cwd / "stray.pid").read_text())
        until = time.monotonic() + 1
        while alive(pid) and time.monotonic() < until:
            time.sleep(0.01)
        self.assertFalse(alive(pid), "stray process survived job 1")
        second = self.spec(
            second_id,
            """
from pathlib import Path
assert Path("seed.txt").read_text() == "seed"
assert Path("shared.txt").read_text() == "first"
Path("second.txt").write_text("second")
""",
        )
        self.run_job(second)
        self.assertEqual((self.cwd / "second.txt").read_text(), "second")
        self.assertFalse(list(self.output.iterdir()))
