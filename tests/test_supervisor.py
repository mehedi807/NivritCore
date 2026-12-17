import importlib.util
import json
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
        (self.input / "files").mkdir()
        uid = 65532 if os.geteuid() == 0 else os.getuid()
        patches = [
            patch.object(supervisor, "INPUT", self.input),
            patch.object(supervisor, "OUTPUT", self.output),
            patch.object(supervisor, "WORKSPACE", self.workspace),
            patch.object(supervisor, "TMP", self.tmp),
            patch.object(supervisor, "READY", self.output / "ready"),
            patch.object(supervisor, "SHUTDOWN", self.output / "shutdown"),
            patch.object(supervisor, "CONFIG", self.input / "config.json"),
            patch.object(supervisor, "UID", uid),
            patch.dict(supervisor.COMMANDS, {"python": [sys.executable, "-"]}),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def spec(self, operation_id, code):
        return {
            "operation_id": str(operation_id),
            "language": "python",
            "code": code,
            "timeout_seconds": 10,
            "max_file_bytes": 1_000_000,
            "max_saved_bytes": 5_000_000,
            "max_saved_files": 100,
            "max_output_bytes": 65_536,
        }

    def run_job(self, spec, baseline):
        path = self.input / f"job-{spec['operation_id']}.json"
        path.write_text(json.dumps(spec))
        updated = supervisor.process_job(path, spec, baseline)
        self.assertFalse(path.exists())
        outcome = self.output / f"outcome-{spec['operation_id']}.json"
        self.assertTrue(outcome.is_file())
        result = json.loads(outcome.read_text())
        self.assertIsNone(result["reason"], result)
        return updated

    def test_two_jobs_share_workspace_and_stray_process_is_killed(self):
        beforeEach = self.input / "files" / "seed.txt"
        beforeEach.write_text("seed")
        supervisor.restore(self.input / "files")
        baseline = None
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
        baseline = self.run_job(first, baseline)
        pid = int((self.workspace / "stray.pid").read_text())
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
        baseline = self.run_job(second, baseline)
        self.assertEqual((self.workspace / "second.txt").read_text(), "second")
        self.assertTrue((self.output / f"files-{first_id}").is_dir() is False)
        self.assertTrue((self.output / f"files-{second_id}" / "second.txt").is_file())
        self.assertEqual(baseline, str(second_id))


if __name__ == "__main__":
    unittest.main()
