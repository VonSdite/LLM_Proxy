"""OAuth 慢文件访问、事务并发及原子写入的协作边界。"""

import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gevent
import requests
from gevent.monkey import get_original
from src.config.provider_runtime_factory import ProviderRuntimeFactory
from src.services.claude_oauth_service import ClaudeOAuthService
from src.services.codex_oauth_service import CodexOAuthService
from src.services.oauth_file_io import write_json_file
from src.utils.blocking_io import run_blocking

ROOT = Path(__file__).resolve().parents[1]


class OAuthFileIOTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT / "tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.context = SimpleNamespace(
            root_path=self.root, config_manager=SimpleNamespace(), logger=logging.Logger("test")
        )

    def test_slow_auth_file_read_allows_heartbeat(self):
        for service_type in (CodexOAuthService, ClaudeOAuthService):
            with self.subTest(service=service_type.__name__):
                service = service_type(self.context)
                service._write_model_ids(["example"])
                path = service._auth_dir / "example.json"
                service._write_json_file(path, {"access_token": "example", "expired": "2999-01-01T00:00:00Z"})
                original_open = Path.open
                ticks, threads = [], []
                get_ident = get_original("_thread", "get_ident")
                caller = get_ident()

                def slow_open(target, *args, **kwargs):
                    if target == path:
                        threads.append(get_ident())
                        get_original("time", "sleep")(0.1)
                    return original_open(target, *args, **kwargs)

                timer = gevent.spawn_later(0.02, ticks.append, True)
                try:
                    with patch.object(Path, "open", slow_open):
                        candidates = service.iter_auth_candidates_for_model("example")
                    self.assertEqual(1, len(candidates))
                    self.assertEqual([True], ticks)
                    self.assertTrue(threads and all(thread != caller for thread in threads))
                finally:
                    timer.kill()

    def test_concurrent_claude_requests_share_one_expired_token_refresh(self):
        service = ClaudeOAuthService(self.context)
        path = service._auth_dir / "example.json"
        service._write_json_file(
            path, {"access_token": "old", "refresh_token": "rotate", "expired": "2000-01-01T00:00:00Z"}
        )

        def refresh(*args, **kwargs):
            gevent.sleep(0.03)
            return SimpleNamespace(status_code=200, json=lambda: {"access_token": "new", "expires_in": 3600})

        with patch.object(service, "_request_with_proxy_warning_retry", side_effect=refresh) as network:
            jobs = [gevent.spawn(service._build_auth_candidate, path) for _ in range(10)]
            gevent.joinall(jobs, timeout=3, raise_error=True)
            self.assertTrue(all(job.ready() and job.value and job.value.access_token == "new" for job in jobs))
            self.assertEqual(1, network.call_count)

    def test_close_stops_periodic_and_delayed_quota_refreshes(self):
        service = CodexOAuthService(self.context, log_repository=SimpleNamespace())
        service._active_auth_file_name = "example.json"
        with (
            patch.object(service, "_seconds_until_next_quota_snapshot_refresh", return_value=60),
            patch("src.services.codex_oauth_service.CODEX_USAGE_ACTIVE_REFRESH_DELAY_SECONDS", 0.05),
            patch.object(service, "refresh_auth_file_quota_snapshot") as refresh,
        ):
            service.start_quota_auto_refresh_worker()
            worker = service._quota_auto_refresh_worker
            service._schedule_active_auth_file_usage_refresh("example.json")
            gevent.sleep(0)
            service.close()
            service.close()
            gevent.sleep(0.08)
            self.assertTrue(worker.dead)
            refresh.assert_not_called()

    def test_oauth_control_request_has_a_total_deadline(self):
        for service_type, module in ((CodexOAuthService, "codex"), (ClaudeOAuthService, "claude")):
            with self.subTest(service=module):
                service = service_type(self.context)
                service._config_manager = None
                ticks, deadlines = [], []

                def short_deadline(seconds, exception):
                    deadlines.append(seconds)
                    return gevent.Timeout(0.03, exception)

                def slow_request(*args, **kwargs):
                    gevent.sleep(1)

                timer = gevent.spawn_later(0.01, ticks.append, True)
                try:
                    with (
                        patch(f"src.services.{module}_oauth_service.Timeout", short_deadline),
                        patch.object(requests.Session, "request", slow_request),
                        self.assertRaises(requests.exceptions.Timeout),
                    ):
                        service._request_with_proxy_warning_retry("POST", "https://example.com/token", timeout=30)
                    self.assertEqual([30], deadlines)
                    self.assertEqual([True], ticks)
                finally:
                    timer.kill()

    def test_state_updates_preserve_each_account_and_last_success_pointer(self):
        for service_type in (CodexOAuthService, ClaudeOAuthService):
            with self.subTest(service=service_type.__name__):
                service = service_type(self.context)
                jobs = [
                    gevent.spawn(service._update_auth_file_state, f"account-{index}.json", {"value": index})
                    for index in range(20)
                ]
                jobs.append(gevent.spawn(service._remember_last_success_auth_file, "account-0.json"))
                gevent.joinall(jobs, timeout=5, raise_error=True)
                self.assertTrue(all(job.ready() for job in jobs))
                state = service._load_auth_file_state()
                self.assertEqual(20, len(state["files"]))
                self.assertEqual("account-0.json", state["last_success_auth_file"])
                self.assertEqual(set(range(20)), {item["value"] for item in state["files"].values()})

    def test_waiting_state_writers_leave_native_workers_available(self):
        service = CodexOAuthService(self.context)
        original_write = service._write_json_file
        entered = get_original("queue", "SimpleQueue")()
        release = get_original("queue", "SimpleQueue")()
        first = True

        def held_write(path, payload):
            nonlocal first
            if first:
                first = False
                entered.put(True)
                release.get(timeout=3)
            original_write(path, payload)

        with patch.object(service, "_write_json_file", held_write):
            jobs = [
                gevent.spawn(service._update_auth_file_state, f"account-{index}.json", {"value": index})
                for index in range(20)
            ]
            try:
                with gevent.Timeout(2):
                    while entered.empty():
                        gevent.sleep(0.001)
                gevent.sleep(0.02)
                probe = gevent.spawn(run_blocking, lambda: "available")
                self.assertEqual("available", probe.get(timeout=1))
                self.assertTrue(all(not job.ready() for job in jobs))
            finally:
                release.put(True)
                gevent.joinall(jobs, timeout=5, raise_error=True)
        self.assertTrue(all(job.ready() for job in jobs))

    def test_failed_json_serialization_preserves_previous_file(self):
        path = self.root / "auth.json"
        write_json_file(path, {"previous": True})

        def fail_dump(payload, handle, **kwargs):
            handle.write('{"partial":')
            raise ValueError("Synthetic serialization failure")

        with patch("src.services.oauth_file_io.json.dump", fail_dump), self.assertRaises(ValueError):
            write_json_file(path, {"next": True})
        self.assertEqual({"previous": True}, json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual([], list(self.root.glob("*.tmp")))

    def test_slow_hook_source_read_allows_heartbeat(self):
        hook = self.root / "hooks" / "example.py"
        hook.parent.mkdir()
        hook.write_text("class Hook:\n    pass\n", encoding="utf-8", newline="\n")
        factory = ProviderRuntimeFactory(self.context)
        original_read = Path.read_text
        ticks = []

        def slow_read(path, *args, **kwargs):
            if path == hook:
                get_original("time", "sleep")(0.1)
            return original_read(path, *args, **kwargs)

        timer = gevent.spawn_later(0.02, ticks.append, True)
        try:
            with patch.object(Path, "read_text", slow_read):
                self.assertIsNotNone(factory._load_hook("example.py"))
            self.assertEqual([True], ticks)
        finally:
            timer.kill()


if __name__ == "__main__":
    unittest.main()
