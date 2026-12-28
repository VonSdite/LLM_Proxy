"""在独立进程中验证 OAuth 并发，锁回归时由进程超时结束测试。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class OAuthConcurrencyTests(unittest.TestCase):
    def run_scenario(self, name):
        with tempfile.TemporaryDirectory(prefix="oauth-concurrency-", dir=ROOT / "tmp") as directory:
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("oauth_concurrency_scenario.py")), name, directory],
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

    def test_exhausted_quota_refresh_and_request_preparation_complete(self):
        self.run_scenario("quota_lock_order")

    def test_slow_quota_does_not_hold_other_accounts_or_cooldown_updates(self):
        self.run_scenario("independent_accounts")

    def test_concurrent_requests_prepare_same_account_once(self):
        self.run_scenario("single_preparation")

    def test_account_lock_yields_even_when_threading_is_not_monkey_patched(self):
        self.run_scenario("unpatched_preparation")


if __name__ == "__main__":
    unittest.main()
