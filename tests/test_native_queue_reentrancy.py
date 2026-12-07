"""原生队列重入必须在子进程验证，避免回归时锁死整个测试进程。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class NativeQueueReentrancyTests(unittest.TestCase):
    def run_scenario(self, name):
        with tempfile.TemporaryDirectory(prefix="native-queue-", dir=ROOT / "tmp") as directory:
            environment = {**os.environ, "TMP": directory, "TEMP": directory, "TMPDIR": directory}
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("native_queue_reentrancy_scenario.py")), name, directory],
                cwd=ROOT,
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=8,
                check=False,
            )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout.strip().splitlines()[-1])["heartbeat_ran"])

    def test_gc_cleanup_can_log_while_a_record_is_enqueued(self):
        self.run_scenario("logging_gc")

    def test_gc_cleanup_can_finish_another_capture(self):
        self.run_scenario("recording_gc")

    def test_writer_drop_logging_does_not_hold_capture_lock(self):
        self.run_scenario("recording_log_inversion")

    def test_gc_during_writer_start_preserves_single_worker_and_budget(self):
        self.run_scenario("recording_startup_gc")

    def test_log_format_cleanup_can_wait_for_worker_that_logs(self):
        self.run_scenario("logging_worker_reentrancy")


if __name__ == "__main__":
    unittest.main()
