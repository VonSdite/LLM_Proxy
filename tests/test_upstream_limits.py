"""错误响应边界、退避以及下游限流信号回归。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

import requests
from src.utils.upstream_limits import buffer_error_response, retry_after_seconds, retry_delay_seconds

ROOT = Path(__file__).resolve().parents[1]


class UpstreamLimitTests(unittest.TestCase):
    def run_scenario(self, name):
        with tempfile.TemporaryDirectory(prefix="upstream-limit-", dir=ROOT / "tmp") as directory:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("upstream_limits_scenario.py")), name, directory],
                cwd=ROOT,
                env={**os.environ, "TMP": directory, "TEMP": directory, "TMPDIR": directory},
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
                check=False,
            )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertTrue(json.loads(result.stdout.strip().splitlines()[-1])["completed"])

    def test_endless_error_body_finishes_for_streaming_and_nonstreaming_requests(self):
        self.run_scenario("error_deadline")

    def test_model_testing_and_discovery_do_not_wait_forever_on_heartbeats(self):
        self.run_scenario("control_deadlines")

    def test_plain_group_and_mapping_preserve_retry_after_without_retry_storm(self):
        self.run_scenario("cooling_routes")

    def test_retry_after_and_exponential_backoff(self):
        with patch("src.utils.upstream_limits.random.uniform", return_value=0):
            self.assertEqual([0.5, 1, 2, 4, 8, 16, 30], [retry_delay_seconds(index) for index in range(7)])
            self.assertEqual(5, retry_delay_seconds(0, {"retry-after": "5"}))
            self.assertIsNone(retry_delay_seconds(0, {"Retry-After": "120"}))
            self.assertEqual(0.5, retry_delay_seconds(0, {"Retry-After": "NaN"}))
            self.assertEqual(30, retry_delay_seconds(10000))
        deadline = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120), usegmt=True)
        self.assertGreater(retry_after_seconds({"Retry-After": deadline}), 118)
        self.assertIsNone(retry_delay_seconds(0, {"Retry-After": deadline}))

    def test_error_body_limit_preserves_status_and_retry_after(self):
        response = requests.Response()
        response.status_code = 429
        response.headers = {"Retry-After": "60", "Content-Type": "text/plain"}
        response._content = b"x" * 33
        response._content_consumed = True
        with patch("src.utils.upstream_limits.MAX_ERROR_BODY_BYTES", 32):
            buffered = buffer_error_response(response)
        self.assertEqual(429, buffered.status_code)
        self.assertEqual("60", buffered.headers["Retry-After"])
        self.assertEqual("upstream_error_body_too_large", json.loads(buffered.content)["error"]["code"])


if __name__ == "__main__":
    unittest.main()
