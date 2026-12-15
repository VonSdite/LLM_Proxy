from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from zipfile import ZipFile

from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.application.app_context import AppContext
from src.services.codex_oauth_service import (
    CODEX_CLIENT_ID,
    CODEX_MODEL_REFERENCE_URLS,
    CODEX_QUOTA_AUTO_REFRESH_FILE_DELAY_SECONDS,
    CODEX_QUOTA_AUTO_REFRESH_INTERVAL_SECONDS,
    CODEX_QUOTA_USER_AGENT,
    CODEX_REDIRECT_URI,
    CODEX_RESET_CREDIT_CONSUME_URL,
    CODEX_RESET_CREDITS_URL,
    CODEX_USAGE_URL,
    DEFAULT_CODEX_IMAGE_MODEL_ID,
    DEFAULT_CODEX_IMAGE_MODEL_IDS,
    DEFAULT_CODEX_MODEL_IDS,
    CodexOAuthAuthenticationError,
    CodexOAuthService,
)


class FakeLogger:
    def info(self, msg: str, *args: Any) -> None:
        del msg, args

    def warning(self, msg: str, *args: Any) -> None:
        del msg, args

    def error(self, msg: str, *args: Any) -> None:
        del msg, args

    def debug(self, msg: str, *args: Any) -> None:
        del msg, args


class FakeConfigManager:
    def __init__(self, *, oauth_proxy: str | None = None, oauth_verify_ssl: bool = False) -> None:
        self._oauth_proxy = oauth_proxy
        self._oauth_verify_ssl = oauth_verify_ssl

    def get_oauth_proxy(self) -> str | None:
        return self._oauth_proxy

    def is_oauth_verify_ssl_enabled(self) -> bool:
        return self._oauth_verify_ssl


class FakeResponse:
    def __init__(
        self,
        payload: dict[str, Any],
        *,
        status_code: int = 200,
        text: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self._payload = payload
        self.status_code = status_code
        self.text = text or json.dumps(payload)
        self.headers = headers or {}
        self.closed = False

    def json(self) -> dict[str, Any]:
        return dict(self._payload)

    def close(self) -> None:
        self.closed = True


class FakeRequestsSession:
    def __init__(
        self,
        *,
        get: Any = None,
        post: Any = None,
    ) -> None:
        self._get = get
        self._post = post
        self.closed = False

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        if self._get is None:
            raise AssertionError(f"Unexpected GET request: {url}")
        return self._get(url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        if self._post is None:
            raise AssertionError(f"Unexpected POST request: {url}")
        return self._post(url, **kwargs)

    def close(self) -> None:
        self.closed = True


def patch_requests_session(*, get: Any = None, post: Any = None) -> Any:
    return patch(
        "src.services.codex_oauth_service.requests.Session",
        side_effect=lambda: FakeRequestsSession(get=get, post=post),
    )


def build_id_token(
    *,
    email: str = "codex@example.com",
    account_id: str = "account-123",
    plan_type: str = "plus",
) -> str:
    header = {"alg": "none"}
    payload = {
        "email": email,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": plan_type,
        },
    }

    def encode(value: dict[str, Any]) -> str:
        raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{encode(header)}.{encode(payload)}."


class CodexOAuthServiceTests(unittest.TestCase):
    def _build_service(
        self,
        root_path: Path,
        config_manager: FakeConfigManager | None = None,
    ) -> CodexOAuthService:
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=config_manager,  # type: ignore[arg-type]
            root_path=root_path,
            flask_app=Flask(__name__),
        )
        return CodexOAuthService(ctx)

    def test_expiry_and_unauthorized_refresh_share_one_token_exchange(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_file = root / "data" / "oauth" / "codex" / "codex-demo.json"
            auth_file.parent.mkdir(parents=True)
            auth_file.write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "access_token": "access-old",
                        "refresh_token": "refresh-old",
                        "expired": "2000-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            refresh_started = threading.Event()
            refresh_waiter = threading.Event()
            release_refresh = threading.Event()
            refresh_tokens: list[str] = []
            get_lock = service._get_token_refresh_lock

            def tracked_get_lock(name: str) -> threading.Lock:
                token_lock = get_lock(name)
                if refresh_started.is_set():
                    refresh_waiter.set()
                return token_lock

            def fake_post(url: str, **kwargs: Any) -> FakeResponse:
                self.assertEqual("application/json", kwargs["headers"]["Content-Type"])
                self.assertNotIn("scope", kwargs["json"])
                self.assertEqual("proactive_expiry", kwargs["json"]["refresh_reason"])
                self.assertEqual("refresh-old", kwargs["json"]["refresh_token"])
                refresh_tokens.append(kwargs["json"]["refresh_token"])
                refresh_started.set()
                self.assertTrue(release_refresh.wait(5), "Token exchange was not released")
                return FakeResponse({"access_token": "access-new", "refresh_token": "refresh-new", "expires_in": 3600})

            with (
                patch.object(service, "_get_token_refresh_lock", side_effect=tracked_get_lock),
                patch_requests_session(post=fake_post),
                ThreadPoolExecutor(max_workers=2) as executor,
            ):
                try:
                    expiry_refresh = executor.submit(service._build_auth_candidate, auth_file)
                    self.assertTrue(refresh_started.wait(5), "Expiry refresh did not start")
                    unauthorized_refresh = executor.submit(
                        service.refresh_auth_candidate,
                        auth_file.name,
                        failed_access_token="access-old",
                    )
                    self.assertTrue(refresh_waiter.wait(5), "Unauthorized refresh did not reach the account lock")
                finally:
                    release_refresh.set()
                expiry_candidate = expiry_refresh.result(timeout=5)
                unauthorized_candidate = unauthorized_refresh.result(timeout=5)

            self.assertIsNotNone(expiry_candidate)
            self.assertEqual("access-new", expiry_candidate.access_token)
            self.assertEqual("access-new", unauthorized_candidate.access_token)
            self.assertEqual("refresh-new", unauthorized_candidate.payload["refresh_token"])
            self.assertEqual(["refresh-old"], refresh_tokens)
            self.assertEqual("refresh-new", json.loads(auth_file.read_text(encoding="utf-8"))["refresh_token"])

    def test_token_refresh_of_another_account_does_not_wait_for_first_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            for name in ("first", "second"):
                (auth_dir / f"codex-{name}.json").write_text(
                    json.dumps(
                        {
                            "type": "codex",
                            "access_token": f"access-{name}",
                            "refresh_token": f"refresh-{name}",
                            "expired": "2000-01-01T00:00:00Z",
                        }
                    ),
                    encoding="utf-8",
                )
            service = self._build_service(root)
            first_started = threading.Event()
            release_first = threading.Event()

            def fake_post(url: str, **kwargs: Any) -> FakeResponse:
                refresh_token = kwargs["json"]["refresh_token"]
                if refresh_token == "refresh-first":
                    first_started.set()
                    self.assertTrue(release_first.wait(5), "First token exchange was not released")
                return FakeResponse({"access_token": f"new-{refresh_token}", "expires_in": 3600})

            with patch_requests_session(post=fake_post), ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(service.refresh_auth_candidate, "codex-first.json")
                try:
                    self.assertTrue(first_started.wait(5), "First account refresh did not start")
                    second = executor.submit(service.refresh_auth_candidate, "codex-second.json")
                    second_candidate = second.result(timeout=3)
                finally:
                    release_first.set()
                first_candidate = first.result(timeout=5)

            self.assertEqual("new-refresh-first", first_candidate.access_token)
            self.assertEqual("new-refresh-second", second_candidate.access_token)

    def test_start_quota_auto_refresh_worker_spawns_default_loop_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self._build_service(Path(tmp_dir))
            spawned: list[tuple[Any, tuple[Any, ...]]] = []

            class FakeWorker:
                dead = False

            def fake_spawn(func: Any, *args: Any) -> FakeWorker:
                spawned.append((func, args))
                return FakeWorker()

            with patch("gevent.spawn", side_effect=fake_spawn):
                service.start_quota_auto_refresh_worker()
                service.start_quota_auto_refresh_worker()

        self.assertEqual(1, len(spawned))
        self.assertEqual(service._run_quota_auto_refresh_loop, spawned[0][0])
        self.assertEqual(
            (
                CODEX_QUOTA_AUTO_REFRESH_INTERVAL_SECONDS,
                CODEX_QUOTA_AUTO_REFRESH_FILE_DELAY_SECONDS,
            ),
            spawned[0][1],
        )
        self.assertEqual(60 * 60, CODEX_QUOTA_AUTO_REFRESH_INTERVAL_SECONDS)

    def test_refresh_all_auth_file_quota_snapshots_skips_invalid_files_and_delays_between_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)

            def write_auth_payload(name: str, payload: dict[str, Any], mtime: int) -> None:
                path = auth_dir / name
                path.write_text(json.dumps(payload), encoding="utf-8")
                os.utime(path, (mtime, mtime))

            write_auth_payload(
                "codex-valid.json",
                {"type": "codex", "email": "valid@example.com", "access_token": "access-valid"},
                5000,
            )
            write_auth_payload(
                "codex-disabled.json",
                {"type": "codex", "email": "disabled@example.com", "access_token": "access-disabled"},
                4000,
            )
            write_auth_payload(
                "codex-auth-failed.json",
                {"type": "codex", "email": "failed@example.com", "access_token": "access-failed"},
                3000,
            )
            write_auth_payload(
                "codex-missing-token.json",
                {"type": "codex", "email": "missing@example.com"},
                2000,
            )
            write_auth_payload(
                "codex-invalid-type.json",
                {"type": "claude", "email": "invalid@example.com", "access_token": "access-invalid"},
                1000,
            )

            state_file = auth_dir / ".state" / "auth_files.json"
            state_file.parent.mkdir(parents=True)
            state_file.write_text(
                json.dumps(
                    {
                        "files": {
                            "codex-disabled.json": {"disabled": True},
                            "codex-auth-failed.json": {
                                "usage_status": "error",
                                "usage_status_code": 401,
                                "usage_error_type": "authentication_error",
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            refreshed_names: list[str] = []
            sleep_calls: list[float] = []

            def fake_get_quota(name: str) -> dict[str, Any]:
                refreshed_names.append(name)
                return {"status": "ok"}

            with (
                patch.object(service, "get_auth_file_quota", side_effect=fake_get_quota),
                patch.object(service, "get_auth_file_reset_cards", return_value={"status": "ok", "reset_cards": []}),
            ):
                result = service.refresh_all_auth_file_quota_snapshots(
                    file_delay_seconds=10,
                    sleep_func=sleep_calls.append,
                )

        self.assertEqual(["codex-valid.json", "codex-disabled.json"], refreshed_names)
        self.assertEqual([10.0], sleep_calls)
        self.assertEqual(["codex-valid.json", "codex-disabled.json"], result["refreshed"])
        self.assertEqual([], result["failed"])
        self.assertEqual(5, result["total"])
        self.assertEqual(
            {
                "codex-auth-failed.json": "auth_failed",
                "codex-missing-token.json": "missing_access_token",
                "codex-invalid-type.json": "invalid_auth_type",
            },
            {item["name"]: item["reason"] for item in result["skipped"]},
        )

    def test_refresh_due_auth_file_quota_snapshots_only_refreshes_elapsed_windows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            now = datetime.now(timezone.utc)
            for name in ("codex-due.json", "codex-future.json", "codex-attempted.json"):
                (auth_dir / name).write_text(
                    json.dumps(
                        {
                            "type": "codex",
                            "email": f"{name}@example.com",
                            "access_token": f"access-{name}",
                        }
                    ),
                    encoding="utf-8",
                )

            state_file = auth_dir / ".state" / "auth_files.json"
            state_file.parent.mkdir(parents=True)
            state_file.write_text(
                json.dumps(
                    {
                        "files": {
                            "codex-due.json": {
                                "quota": {
                                    "windows": [
                                        {
                                            "label": "Codex 5 小时",
                                            "reset_at": (now - timedelta(minutes=1)).isoformat(),
                                        }
                                    ]
                                },
                                "quota_refreshed_at": (now - timedelta(hours=1)).isoformat(),
                            },
                            "codex-future.json": {
                                "quota": {
                                    "windows": [
                                        {
                                            "label": "Codex 5 小时",
                                            "reset_at": (now + timedelta(hours=1)).isoformat(),
                                        }
                                    ]
                                },
                                "quota_refreshed_at": now.isoformat(),
                            },
                            "codex-attempted.json": {
                                "quota": {
                                    "windows": [
                                        {
                                            "label": "Codex 5 小时",
                                            "reset_at": (now - timedelta(minutes=2)).isoformat(),
                                        }
                                    ]
                                },
                                "quota_refreshed_at": now.isoformat(),
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            refreshed_names: list[str] = []

            with (
                patch.object(
                    service,
                    "get_auth_file_quota",
                    side_effect=lambda name: refreshed_names.append(name) or {"status": "ok"},
                ),
                patch.object(service, "get_auth_file_reset_cards", return_value={"status": "ok", "reset_cards": []}),
            ):
                result = service.refresh_due_auth_file_quota_snapshots(file_delay_seconds=0)

        self.assertEqual(["codex-due.json"], refreshed_names)
        self.assertEqual(["codex-due.json"], result["refreshed"])
        self.assertEqual([], result["failed"])

    def test_next_quota_snapshot_refresh_delay_uses_earliest_window_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                    }
                ),
                encoding="utf-8",
            )
            now = datetime.now(timezone.utc)
            state_file = auth_dir / ".state" / "auth_files.json"
            state_file.parent.mkdir(parents=True)
            state_file.write_text(
                json.dumps(
                    {
                        "files": {
                            "codex-demo.json": {
                                "quota": {
                                    "windows": [
                                        {
                                            "label": "Codex 5 小时",
                                            "reset_at": (now + timedelta(minutes=2)).isoformat(),
                                        }
                                    ]
                                },
                                "quota_refreshed_at": now.isoformat(),
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)

            delay_seconds = service._seconds_until_next_quota_snapshot_refresh(60 * 60)

        self.assertGreater(delay_seconds, 0)
        self.assertLessEqual(delay_seconds, 2 * 60)

    def test_start_login_builds_codex_pkce_authorization_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self._build_service(Path(tmp_dir))

            result = service.start_login()

        parsed = urlparse(result["authorization_url"])
        query = parse_qs(parsed.query)
        self.assertEqual("https", parsed.scheme)
        self.assertEqual("auth.openai.com", parsed.netloc)
        self.assertEqual("/oauth/authorize", parsed.path)
        self.assertEqual([CODEX_CLIENT_ID], query["client_id"])
        self.assertEqual([CODEX_REDIRECT_URI], query["redirect_uri"])
        self.assertEqual(["code"], query["response_type"])
        self.assertEqual(["S256"], query["code_challenge_method"])
        self.assertEqual(["true"], query["codex_cli_simplified_flow"])
        self.assertEqual(["codex_cli_rs"], query["originator"])
        self.assertEqual(["openid profile email offline_access"], query["scope"])
        self.assertNotIn("prompt", query)
        self.assertTrue(result["state"])

    def test_proactive_refresh_uses_selected_credential_and_reuses_updated_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            service = self._build_service(root)
            service.add_model("gpt-5.4")
            auth_dir = root / "data/oauth/codex"
            expiry = int(time.time()) + 120
            claims = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
            for name in ["first", "second"]:
                (auth_dir / f"{name}.json").write_text(
                    json.dumps(
                        {
                            "type": "codex",
                            "access_token": f"e30.{claims}.test",
                            "refresh_token": name,
                            "expired": "2999-01-01T00:00:00Z",
                            "plan_type": "pro",
                        }
                    ),
                    encoding="utf-8",
                )
            with patch.object(
                service,
                "_request_with_proxy_warning_retry",
                return_value=FakeResponse({"access_token": "new", "refresh_token": "new-refresh", "expires_in": 3600}),
            ) as post:
                candidates = service.iter_auth_candidates_for_model("gpt-5.4")
                self.assertEqual(2, len(candidates))
                post.assert_not_called()
                selected = candidates[0]
                self.assertEqual("new", service.prepare_auth_candidate_for_use(selected).access_token)
                self.assertEqual("new", service.prepare_auth_candidate_for_use(selected).access_token)
                post.assert_called_once()
                self.assertEqual("proactive_expiry", post.call_args.kwargs["json"]["refresh_reason"])
                self.assertEqual(selected.payload["refresh_token"], post.call_args.kwargs["json"]["refresh_token"])

    def test_refresh_schedule_and_expiry_use_official_token_fields(self) -> None:
        service = CodexOAuthService
        now = int(time.time())
        claims = base64.urlsafe_b64encode(json.dumps({"exp": now + 7200}).encode()).decode().rstrip("=")
        payload = {"access_token": f"e30.{claims}.test", "last_refresh": "2000-01-01T00:00:00Z", "expires_in": 30}
        self.assertEqual(now + 7200, int(service._token_expiration(payload).timestamp()))
        self.assertIsNone(service._proactive_refresh_reason(payload))
        payload["access_token"] = "opaque"
        self.assertEqual("scheduled", service._proactive_refresh_reason(payload))
        self.assertAlmostEqual(now + 30, service._token_expiration(payload).timestamp(), delta=3)
        self.assertAlmostEqual(now + 8 * 86400, service._token_expiration({}).timestamp(), delta=3)

    def test_rejected_or_incomplete_refresh_cannot_replace_credentials_or_echo_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            service = self._build_service(root)
            path = root / "data/oauth/codex/account.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"type": "codex", "access_token": "old", "refresh_token": "private-value"}
            path.write_text(json.dumps(payload), encoding="utf-8")
            for value, status in [
                ({"error": {"code": "invalid_grant", "message": "private-value"}}, 400),
                ({"refresh_token": "incomplete"}, 200),
            ]:
                with (
                    self.subTest(status=status),
                    patch.object(
                        service,
                        "_request_with_proxy_warning_retry",
                        return_value=FakeResponse(value, status_code=status, text="private-value"),
                    ),
                ):
                    with self.assertRaises(ValueError) as error:
                        service.refresh_auth_candidate("account.json", failed_access_token="old")
                    self.assertNotIn("private-value", str(error.exception))
                    self.assertEqual(payload, json.loads(path.read_text(encoding="utf-8")))

    def test_complete_login_exchanges_code_and_writes_codex_auth_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self._build_service(Path(tmp_dir))
            session = service.start_login()
            callback_url = f"{CODEX_REDIRECT_URI}?code=demo-code&state={session['state']}"
            captured: dict[str, Any] = {}

            def fake_post(url, data=None, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                captured["url"] = url
                captured["data"] = dict(data or {})
                captured["headers"] = dict(headers or {})
                captured["timeout"] = timeout
                captured["proxies"] = proxies
                captured["verify"] = verify
                return FakeResponse(
                    {
                        "access_token": "access-demo",
                        "refresh_token": "refresh-demo",
                        "id_token": build_id_token(),
                        "expires_in": 3600,
                    }
                )

            with patch_requests_session(post=fake_post):
                result = service.complete_login(callback_url)

            auth_file = Path(result["auth_file"]["path"])
            payload = json.loads(auth_file.read_text(encoding="utf-8"))

        self.assertEqual("authorization_code", captured["data"]["grant_type"])
        self.assertEqual({"http": None, "https": None, "all": None}, captured["proxies"])
        self.assertFalse(captured["verify"])
        self.assertEqual("demo-code", captured["data"]["code"])
        self.assertEqual(CODEX_REDIRECT_URI, captured["data"]["redirect_uri"])
        self.assertTrue(captured["data"]["code_verifier"])
        self.assertEqual("codex", payload["type"])
        self.assertEqual("access-demo", payload["access_token"])
        self.assertEqual("refresh-demo", payload["refresh_token"])
        self.assertEqual("account-123", payload["account_id"])
        self.assertEqual("codex@example.com", payload["email"])
        self.assertEqual("plus", payload["plan_type"])
        self.assertEqual("codex-codex@example.com-plus.json", auth_file.name)

    def test_complete_login_overwrites_same_codex_auth_file_like_cpa(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self._build_service(Path(tmp_dir))
            session = service.start_login()
            callback_url = f"{CODEX_REDIRECT_URI}?code=demo-code&state={session['state']}"

            token_index = 0

            def fake_post(url, data=None, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                nonlocal token_index
                del url, data, headers, timeout, proxies, verify, kwargs
                token_index += 1
                return FakeResponse(
                    {
                        "access_token": f"access-{token_index}",
                        "refresh_token": f"refresh-{token_index}",
                        "id_token": build_id_token(email="codex+same@example.com"),
                        "expires_in": 3600,
                    }
                )

            with patch_requests_session(post=fake_post):
                first = service.complete_login(callback_url)
                service.record_auth_file_failure(
                    first["auth_file"]["name"],
                    "invalid or expired token",
                    status_code=401,
                    error_type="authentication_error",
                )
                second_session = service.start_login()
                second_callback_url = f"{CODEX_REDIRECT_URI}?code=demo-code-2&state={second_session['state']}"
                second = service.complete_login(second_callback_url)

            first_file = Path(first["auth_file"]["path"])
            second_file = Path(second["auth_file"]["path"])
            payload = json.loads(second_file.read_text(encoding="utf-8"))
            auth_entry = service.list_auth_files()["files"][0]

        self.assertEqual("codex-codex+same@example.com-plus.json", first_file.name)
        self.assertEqual(first_file, second_file)
        self.assertEqual("access-2", payload["access_token"])
        self.assertEqual("refresh-2", payload["refresh_token"])
        self.assertEqual("available", auth_entry["availability_status"])
        self.assertEqual("", auth_entry["usage_status_message"])

    def test_codex_team_auth_file_name_uses_eight_char_account_hash_like_cpa(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self._build_service(Path(tmp_dir))
            session = service.start_login()
            callback_url = f"{CODEX_REDIRECT_URI}?code=demo-code&state={session['state']}"
            account_id = "team-account-123"
            expected_hash = hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:8]

            def fake_post(url, data=None, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                del url, data, headers, timeout, proxies, verify, kwargs
                return FakeResponse(
                    {
                        "access_token": "access-demo",
                        "refresh_token": "refresh-demo",
                        "id_token": build_id_token(
                            email="codex.team@example.com",
                            account_id=account_id,
                            plan_type="Team",
                        ),
                        "expires_in": 3600,
                    }
                )

            with patch_requests_session(post=fake_post):
                result = service.complete_login(callback_url)

        self.assertEqual(
            f"codex-{expected_hash}-codex.team@example.com-team.json",
            result["auth_file"]["name"],
        )

    def test_list_auth_files_reports_expired_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "expired": "2000-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)

            with patch.object(service, "_request_auth_file_quota") as quota_request:
                result = service.list_auth_files()

        self.assertEqual(1, result["total"])
        quota_request.assert_not_called()
        self.assertEqual("expired", result["files"][0]["status"])
        self.assertEqual("auth_check_required", result["files"][0]["availability_status"])
        self.assertEqual(
            "待验证：access_token 已过期且缺少 refresh_token，会先用当前 access_token 请求一次",
            result["files"][0]["availability_status_message"],
        )

    def test_list_auth_files_sorts_by_name_and_delete_removes_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            for name in ("codex-b.json", "codex-a.json"):
                (auth_dir / name).write_text(
                    json.dumps(
                        {
                            "type": "codex",
                            "email": f"{name}@example.com",
                            "access_token": "access-demo",
                            "expired": "2999-01-01T00:00:00Z",
                        }
                    ),
                    encoding="utf-8",
                )
            service = self._build_service(root)
            service.record_auth_file_failure("codex-a.json", "bad token", status_code=401)
            deleted_dir = auth_dir / "deleted"
            deleted_dir.mkdir()
            (deleted_dir / "20260605123045_codex-a.json").write_text("{}", encoding="utf-8")

            before_delete = service.list_auth_files()
            with patch(
                "src.services.oauth_auth_file_archive.now_local_datetime",
                return_value=datetime(2026, 6, 5, 12, 30, 45),
            ):
                delete_result = service.delete_auth_file("codex-a.json")
            after_delete = service.list_auth_files()
            archived_file = Path(delete_result["archived_path"])
            original_exists = (root / "data" / "oauth" / "codex" / "codex-a.json").exists()
            archived_exists = archived_file.exists()

        self.assertEqual(["codex-a.json", "codex-b.json"], [item["name"] for item in before_delete["files"]])
        self.assertEqual("codex-a.json", delete_result["deleted"])
        self.assertEqual("20260605123045_codex-a-1.json", delete_result["archived"])
        self.assertEqual(["codex-b.json"], [item["name"] for item in after_delete["files"]])
        self.assertFalse(original_exists)
        self.assertTrue(archived_exists)

    def test_list_auth_files_sorts_by_quota_enabled_plan_then_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            auth_files = (
                ("codex-z-available-pro.json", "pro"),
                ("codex-a-available-pro.json", "PRO"),
                ("codex-available-prolite.json", "Pro Lite"),
                ("codex-available-plus.json", "plus"),
                ("codex-available-free.json", "free"),
                ("codex-available-disabled-pro.json", "pro"),
                ("codex-a-exhausted-pro.json", "pro"),
                ("codex-z-unknown-pro.json", "pro"),
                ("codex-exhausted-disabled-free.json", "free"),
            )
            for name, plan_type in auth_files:
                (auth_dir / name).write_text(
                    json.dumps(
                        {
                            "type": "codex",
                            "email": f"{name}@example.com",
                            "access_token": "access-demo",
                            "plan_type": plan_type,
                            "expired": "2999-01-01T00:00:00Z",
                        }
                    ),
                    encoding="utf-8",
                )
            available_quota = {
                "windows": [
                    {
                        "label": "Codex 7 天",
                        "used_percent": 50,
                        "remaining_percent": 50,
                    }
                ]
            }
            exhausted_quota = {
                "windows": [
                    {
                        "label": "Codex 7 天",
                        "used_percent": 100,
                        "remaining_percent": 0,
                    }
                ]
            }
            state_file = auth_dir / ".state" / "auth_files.json"
            state_file.parent.mkdir(parents=True)
            state_file.write_text(
                json.dumps(
                    {
                        "files": {
                            name: {
                                "quota": available_quota,
                                "disabled": name == "codex-available-disabled-pro.json",
                            }
                            for name, _ in auth_files
                            if "available" in name
                        }
                        | {
                            "codex-a-exhausted-pro.json": {"quota": exhausted_quota},
                            "codex-exhausted-disabled-free.json": {
                                "quota": exhausted_quota,
                                "disabled": True,
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)

            result = service.list_auth_files()

        self.assertEqual(
            [
                "codex-a-available-pro.json",
                "codex-z-available-pro.json",
                "codex-available-prolite.json",
                "codex-available-plus.json",
                "codex-available-free.json",
                "codex-available-disabled-pro.json",
                "codex-a-exhausted-pro.json",
                "codex-z-unknown-pro.json",
                "codex-exhausted-disabled-free.json",
            ],
            [item["name"] for item in result["files"]],
        )

    def test_export_auth_files_builds_zip_with_selected_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            for name in ("codex-a.json", "codex-b.json"):
                (auth_dir / name).write_text(
                    json.dumps(
                        {
                            "type": "codex",
                            "email": f"{name}@example.com",
                            "access_token": f"access-{name}",
                            "expired": "2999-01-01T00:00:00Z",
                        }
                    ),
                    encoding="utf-8",
                )
            service = self._build_service(root)

            result = service.export_auth_files(["codex-b.json", "codex-a.json", "codex-b.json"])

        self.assertRegex(result.filename, r"^codex-oauth-auth-files-\d{14}\.zip$")
        self.assertEqual(2, result.count)
        self.assertEqual(("codex-b.json", "codex-a.json"), result.names)
        with ZipFile(BytesIO(result.content)) as archive:
            self.assertEqual(["codex-b.json", "codex-a.json"], archive.namelist())
            payload = json.loads(archive.read("codex-b.json").decode("utf-8"))
        self.assertEqual("access-codex-b.json", payload["access_token"])

    def test_import_auth_files_accepts_valid_json_and_flat_zip_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            service = self._build_service(root)
            direct_payload = {
                "type": "codex",
                "email": "direct@example.com",
                "access_token": "access-direct",
                "expired": "2999-01-01T00:00:00Z",
            }
            zipped_payload = {
                "type": "codex",
                "email": "zip@example.com",
                "access_token": "access-zip",
                "expired": "2999-01-01T00:00:00Z",
            }
            zip_output = BytesIO()
            with ZipFile(zip_output, "w") as archive:
                archive.writestr("codex-zip.json", json.dumps(zipped_payload))
                archive.writestr("codex-invalid.json", json.dumps({"type": "codex", "email": "bad@example.com"}))
                archive.writestr("nested/codex-nested.json", json.dumps(zipped_payload))

            result = service.import_auth_files(
                [
                    ("codex-direct.json", json.dumps(direct_payload).encode("utf-8")),
                    ("bundle.zip", zip_output.getvalue()),
                    ("codex-bad.json", b"{not-json"),
                    ("note.txt", b"ignored"),
                ]
            )
            listed = service.list_auth_files()
            imported_direct_payload = json.loads(
                (root / "data" / "oauth" / "codex" / "codex-direct.json").read_text(encoding="utf-8")
            )

        self.assertEqual(2, result.imported)
        self.assertEqual(4, result.failed)
        self.assertEqual(("codex-direct.json", "codex-zip.json"), result.imported_files)
        self.assertEqual(["codex-direct.json", "codex-zip.json"], [item["name"] for item in listed["files"]])
        self.assertEqual("access-direct", imported_direct_payload["access_token"])

    def test_get_auth_file_quota_uses_current_token_without_refreshing_expired_auth_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "account_id": "account-123",
                        "access_token": "access-demo",
                        "refresh_token": "refresh-demo",
                        "expired": "2000-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            captured: dict[str, Any] = {}

            def fake_get(url, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                captured["url"] = url
                captured["headers"] = dict(headers or {})
                captured["timeout"] = timeout
                captured["proxies"] = proxies
                captured["verify"] = verify
                return FakeResponse(
                    {
                        "plan_type": "plus",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 25,
                                "reset_after_seconds": 3600,
                            }
                        },
                    }
                )

            with patch_requests_session(get=fake_get):
                result = service.get_auth_file_quota("codex-demo.json")
            auth_files = service.list_auth_files()["files"]
            quota_refreshed_at = service.get_auth_file_quota_refreshed_at("codex-demo.json")

        self.assertEqual("Bearer access-demo", captured["headers"]["Authorization"])
        self.assertEqual(CODEX_USAGE_URL, captured["url"])
        self.assertEqual("account-123", captured["headers"]["Chatgpt-Account-Id"])
        self.assertEqual(CODEX_QUOTA_USER_AGENT, captured["headers"]["User-Agent"])
        self.assertEqual(20, captured["timeout"])
        self.assertEqual({"http": None, "https": None, "all": None}, captured["proxies"])
        self.assertFalse(captured["verify"])
        self.assertEqual("plus", result["plan_type"])
        self.assertFalse(result["refreshed"])
        self.assertEqual(75.0, result["windows"][0]["remaining_percent"])
        self.assertTrue(result["windows"][0]["reset_at"])
        self.assertNotIn("reset_cards", result)
        self.assertEqual(75.0, auth_files[0]["quota"]["windows"][0]["remaining_percent"])
        self.assertEqual("", auth_files[0]["quota_error"])
        self.assertTrue(auth_files[0]["quota_refreshed_at"])
        self.assertEqual(auth_files[0]["quota_refreshed_at"], quota_refreshed_at)

    def test_get_auth_file_reset_cards_uses_detail_endpoint_and_filters_unavailable_cards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "account_id": "account-123",
                        "access_token": "access-demo",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            captured: dict[str, Any] = {}

            def fake_get(url, headers=None, **kwargs):
                captured["url"] = url
                captured["headers"] = dict(headers or {})
                return FakeResponse(
                    {
                        "credits": [
                            {
                                "id": "credit-never-expires",
                                "reset_type": "codex_rate_limits",
                                "status": "available",
                                "granted_at": "2026-09-01T00:00:00Z",
                                "expires_at": None,
                            },
                            {
                                "id": "credit-current",
                                "reset_type": "codex_rate_limits",
                                "status": "available",
                                "granted_at": "2026-09-02T00:00:00Z",
                                "expires_at": "2999-09-30T12:00:00Z",
                                "title": "Full reset (Weekly + 5 hr)",
                                "description": "Ready to redeem",
                            },
                            {
                                "id": "credit-expired",
                                "reset_type": "codex_rate_limits",
                                "status": "available",
                                "granted_at": "1999-01-01T00:00:00Z",
                                "expires_at": "2000-01-01T00:00:00Z",
                            },
                            {
                                "id": "credit-unsupported",
                                "reset_type": "codex_rate_limits",
                                "is_supported_by_plan": False,
                                "status": "available",
                                "granted_at": "2026-09-01T00:00:00Z",
                                "expires_at": "2999-10-01T00:00:00Z",
                            },
                            {
                                "id": "credit-redeemed",
                                "reset_type": "codex_rate_limits",
                                "status": "redeemed",
                                "granted_at": "2026-09-01T00:00:00Z",
                                "expires_at": "2999-10-01T00:00:00Z",
                            },
                        ],
                        "available_count": 4,
                        "total_earned_count": 5,
                    }
                )

            with patch_requests_session(get=fake_get):
                result = service.get_auth_file_reset_cards("codex-demo.json")
            auth_file = service.list_auth_files()["files"][0]
            reloaded_service = self._build_service(root)
            with patch_requests_session(
                get=lambda url, **kwargs: (_ for _ in ()).throw(AssertionError(f"Unexpected request: {url}"))
            ):
                reloaded_auth_file = reloaded_service.list_auth_files()["files"][0]

        self.assertEqual(CODEX_RESET_CREDITS_URL, captured["url"])
        self.assertEqual("Bearer access-demo", captured["headers"]["Authorization"])
        self.assertEqual("account-123", captured["headers"]["Chatgpt-Account-Id"])
        self.assertEqual(4, result["available_count"])
        self.assertEqual(2, result["listed_count"])
        self.assertEqual(
            ["credit-current", "credit-never-expires"],
            [card["id"] for card in result["reset_cards"]],
        )
        self.assertEqual("Full reset (Weekly + 5 hr)", result["reset_cards"][0]["title"])
        self.assertEqual("2999-09-30T12:00:00Z", result["reset_cards"][0]["expires_at"])
        self.assertEqual("", result["reset_cards"][1]["expires_at"])
        self.assertIsNone(auth_file["quota"])
        self.assertEqual(result["reset_cards"], auth_file["reset_cards"])
        self.assertTrue(auth_file["reset_cards_refreshed_at"])
        self.assertEqual(result["reset_cards"], reloaded_auth_file["reset_cards"])
        self.assertEqual(auth_file["reset_cards_refreshed_at"], reloaded_auth_file["reset_cards_refreshed_at"])

    def test_consume_auth_file_reset_card_forwards_selected_id_and_refreshes_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "account_id": "account-123",
                        "access_token": "access-demo",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            captured: dict[str, Any] = {}
            get_urls: list[str] = []

            def fake_post(url, headers=None, json=None, **kwargs):
                captured["post_url"] = url
                captured["post_headers"] = dict(headers or {})
                captured["post_json"] = dict(json or {})
                return FakeResponse({"code": "reset", "windows_reset": 2})

            def fake_get(url, **kwargs):
                get_urls.append(url)
                return FakeResponse(
                    {
                        "plan_type": "plus",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 0,
                                "reset_after_seconds": 3600,
                            }
                        },
                    }
                    if url == CODEX_USAGE_URL
                    else {"credits": [], "available_count": 0}
                )

            with patch_requests_session(get=fake_get, post=fake_post):
                result = service.consume_auth_file_reset_card(
                    "codex-demo.json",
                    "credit-123",
                    "redeem-456",
                )

        self.assertEqual(CODEX_RESET_CREDIT_CONSUME_URL, captured["post_url"])
        self.assertEqual("Bearer access-demo", captured["post_headers"]["Authorization"])
        self.assertEqual("account-123", captured["post_headers"]["Chatgpt-Account-Id"])
        self.assertEqual(
            {"redeem_request_id": "redeem-456", "credit_id": "credit-123"},
            captured["post_json"],
        )
        self.assertEqual([CODEX_USAGE_URL, CODEX_RESET_CREDITS_URL], get_urls)
        self.assertEqual("reset", result["outcome"])
        self.assertEqual(2, result["windows_reset"])
        self.assertEqual(100.0, result["quota"]["windows"][0]["remaining_percent"])
        self.assertEqual("", result["quota_error"])
        self.assertEqual([], result["reset_cards"])
        self.assertEqual("", result["reset_cards_error"])

    def test_consume_no_credit_removes_card_from_persisted_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                    }
                ),
                encoding="utf-8",
            )
            state_file = auth_dir / ".state" / "auth_files.json"
            state_file.parent.mkdir(parents=True)
            state_file.write_text(
                json.dumps(
                    {
                        "files": {
                            "codex-demo.json": {
                                "reset_cards": [
                                    {"id": "credit-123", "title": "Full reset", "expires_at": "2999-01-01T00:00:00Z"},
                                    {"id": "credit-456", "title": "Full reset", "expires_at": "2999-01-02T00:00:00Z"},
                                ],
                                "reset_cards_refreshed_at": "2026-09-06T00:00:00Z",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)

            with patch_requests_session(post=lambda url, **kwargs: FakeResponse({"code": "no_credit"})):
                result = service.consume_auth_file_reset_card("codex-demo.json", "credit-123")
            reloaded_cards = service.list_auth_files()["files"][0]["reset_cards"]

        self.assertEqual("no_credit", result["outcome"])
        self.assertEqual(["credit-456"], [card["id"] for card in result["reset_cards"]])
        self.assertEqual(["credit-456"], [card["id"] for card in reloaded_cards])

    def test_consume_reset_card_rejects_auth_failed_snapshot_before_upstream_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                    }
                ),
                encoding="utf-8",
            )
            state_file = auth_dir / ".state" / "auth_files.json"
            state_file.parent.mkdir(parents=True)
            state_file.write_text(
                json.dumps(
                    {
                        "files": {
                            "codex-demo.json": {
                                "usage_status": "error",
                                "usage_status_code": 401,
                                "usage_error_type": "authentication_error",
                                "reset_cards": [{"id": "credit-123"}],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)

            with (
                self.assertRaises(CodexOAuthAuthenticationError),
                patch_requests_session(
                    post=lambda url, **kwargs: (_ for _ in ()).throw(AssertionError(f"Unexpected request: {url}"))
                ),
            ):
                service.consume_auth_file_reset_card("codex-demo.json", "credit-123")

    def test_get_auth_file_quota_prefers_id_token_account_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "account_id": "account-stale",
                        "id_token": build_id_token(account_id="account-current"),
                        "access_token": "access-demo",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            service.add_model("gpt-5.4")
            captured: dict[str, Any] = {}

            def fake_get(url, headers=None, **kwargs):
                del url, kwargs
                captured["headers"] = dict(headers or {})
                return FakeResponse(
                    {
                        "plan_type": "plus",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 25,
                                "reset_after_seconds": 3600,
                            }
                        },
                    }
                )

            with patch_requests_session(get=fake_get):
                service.get_auth_file_quota("codex-demo.json")
            auth_file = service.list_auth_files()["files"][0]
            candidate = service.iter_auth_candidates_for_model("gpt-5.4")[0]

        self.assertEqual("account-current", captured["headers"]["Chatgpt-Account-Id"])
        self.assertEqual("account-current", auth_file["account_id"])
        self.assertEqual("account-current", candidate.account_id)

    def test_build_quota_windows_uses_reported_duration_for_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self._build_service(Path(tmp_dir))

            windows = service._build_quota_windows(
                {
                    "rate_limit": {
                        "primary_window": {
                            "used_percent": 3,
                            "limit_window_seconds": 604800,
                            "reset_after_seconds": 599454,
                        },
                        "secondary_window": {
                            "used_percent": 25,
                            "limit_window_seconds": 18000,
                            "reset_after_seconds": 3600,
                        },
                    }
                }
            )

        self.assertEqual(["Codex 7 天", "Codex 5 小时"], [window["label"] for window in windows])

    def test_codex_usage_tracking_prefers_longest_quota_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self._build_service(Path(tmp_dir))

            windows = service._build_quota_windows(
                {
                    "rate_limit": {
                        "primary_window": {
                            "used_percent": 5,
                            "limit_window_seconds": 18000,
                            "reset_after_seconds": 3600,
                        },
                        "secondary_window": {
                            "used_percent": 12,
                            "limit_window_seconds": 30 * 24 * 60 * 60,
                            "reset_after_seconds": 10 * 24 * 60 * 60,
                        },
                    }
                }
            )
            window = service._find_codex_usage_window({"windows": windows})

        self.assertIsNotNone(window)
        assert window is not None
        self.assertEqual("Codex 30 天", window["label"])

    def test_build_quota_windows_preserves_zero_used_percent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self._build_service(Path(tmp_dir))

            windows = service._build_quota_windows(
                {
                    "rate_limit": {
                        "primary_window": {
                            "used_percent": 0,
                            "limit_window_seconds": 604800,
                            "reset_after_seconds": 602871,
                        }
                    }
                }
            )

        self.assertEqual(0.0, windows[0]["used_percent"])
        self.assertEqual(100.0, windows[0]["remaining_percent"])

    def test_get_auth_file_quota_retries_after_proxy_warning_in_same_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            confirmation_url = (
                "http://114.114.114.114:9421/proxycontrolwarn/"
                "httpwarning_3355.html?ori_url=aHR0cHM6Ly9jaGF0Z3B0LmNvbS8="
            )
            warning_html = """
                <input id="sessionid" value="session-123" />
                <input id="pid" value="3355" />
                <input id="uid" value="0" />
            """
            sessions: list[Any] = []

            class StatefulProxyWarningSession(FakeRequestsSession):
                def __init__(self) -> None:
                    super().__init__()
                    self.confirmed = False
                    self.get_calls: list[tuple[str, dict[str, Any]]] = []

                def get(self, url: str, **kwargs: Any) -> FakeResponse:
                    self.get_calls.append((url, dict(kwargs)))
                    if url == CODEX_USAGE_URL:
                        if not self.confirmed:
                            return FakeResponse(
                                {},
                                status_code=302,
                                headers={"Location": confirmation_url},
                            )
                        return FakeResponse(
                            {
                                "rate_limit": {
                                    "primary_window": {
                                        "used_percent": 25,
                                        "reset_after_seconds": 3600,
                                    }
                                }
                            }
                        )
                    if url == confirmation_url:
                        return FakeResponse({}, text=warning_html)
                    if url.startswith("http://114.114.114.114:9421/proxycontrolwarn/check?"):
                        self.confirmed = True
                        return FakeResponse({}, text="ok")
                    raise AssertionError(f"Unexpected GET request: {url}")

            def build_session() -> StatefulProxyWarningSession:
                session = StatefulProxyWarningSession()
                sessions.append(session)
                return session

            with patch("src.services.codex_oauth_service.requests.Session", side_effect=build_session):
                result = service.get_auth_file_quota("codex-demo.json")

        self.assertEqual(75.0, result["windows"][0]["remaining_percent"])
        self.assertEqual(1, len(sessions))
        self.assertTrue(sessions[0].closed)
        self.assertEqual(CODEX_USAGE_URL, sessions[0].get_calls[0][0])
        self.assertEqual(confirmation_url, sessions[0].get_calls[1][0])
        self.assertTrue(sessions[0].get_calls[2][0].startswith("http://114.114.114.114:9421/proxycontrolwarn/check?"))
        self.assertEqual(CODEX_USAGE_URL, sessions[0].get_calls[3][0])

    def test_get_auth_file_quota_persists_error_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)

            def fake_get(url, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                del url, headers, timeout, proxies, verify, kwargs
                return FakeResponse(
                    {"error": {"message": "quota failed"}},
                    status_code=429,
                    text="quota failed",
                )

            with patch_requests_session(get=fake_get):
                with self.assertRaisesRegex(ValueError, "quota failed"):
                    service.get_auth_file_quota("codex-demo.json")
            auth_files = service.list_auth_files()["files"]

        self.assertEqual("codex-demo.json", auth_files[0]["name"])
        self.assertIn("quota failed", auth_files[0]["quota_error"])
        self.assertTrue(auth_files[0]["quota_refreshed_at"])

    def test_get_auth_file_quota_syncs_memory_cooldown_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "plan_type": "plus",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            usage_values = [100, 25]
            recovered_plan_types: list[str] = []
            service.set_quota_recovered_callback(recovered_plan_types.append)

            def fake_get(url, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                del url, headers, timeout, proxies, verify, kwargs
                return FakeResponse(
                    {
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": usage_values.pop(0),
                                "reset_after_seconds": 3600,
                            }
                        }
                    }
                )

            with patch_requests_session(get=fake_get):
                exhausted_quota = service.get_auth_file_quota("codex-demo.json")
                self.assertIn("codex-demo.json", service._quota_cooldowns)
                self.assertGreater(service._quota_cooldowns["codex-demo.json"] - time.time(), 3500)
                available_quota = service.get_auth_file_quota("codex-demo.json")

        self.assertEqual(0.0, exhausted_quota["windows"][0]["remaining_percent"])
        self.assertEqual(75.0, available_quota["windows"][0]["remaining_percent"])
        self.assertNotIn("codex-demo.json", service._quota_cooldowns)
        self.assertEqual(["plus"], recovered_plan_types)

    def test_quota_recovery_callback_skips_a_newer_cooldown(self):
        with tempfile.TemporaryDirectory() as directory:
            service = self._build_service(Path(directory))
            recovered = []
            service.set_quota_recovered_callback(recovered.append)
            service.mark_auth_file_quota_exhausted("example.json", retry_after_seconds=120)
            service._notify_quota_recovered("example.json", {"plan_type": "plus"})
            self.assertEqual([], recovered)

    def test_manual_quota_refresh_does_not_notify_recovery_while_weekly_window_is_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "plan_type": "plus",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            recovered_plan_types: list[str] = []
            service.set_quota_recovered_callback(recovered_plan_types.append)
            service.mark_auth_file_quota_exhausted("codex-demo.json", retry_after_seconds=3600)

            def fake_get(url, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                del url, headers, timeout, proxies, verify, kwargs
                return FakeResponse(
                    {
                        "plan_type": "plus",
                        "rate_limit": {
                            "primary_window": {"used_percent": 25, "reset_after_seconds": 3600},
                            "secondary_window": {"used_percent": 100, "reset_after_seconds": 7200},
                        },
                    }
                )

            with patch_requests_session(get=fake_get):
                quota = service.get_auth_file_quota("codex-demo.json")

        self.assertEqual(75.0, quota["windows"][0]["remaining_percent"])
        self.assertEqual(0.0, quota["windows"][1]["remaining_percent"])
        self.assertEqual([], recovered_plan_types)
        self.assertIn("codex-demo.json", service._quota_cooldowns)

    def test_background_quota_refresh_notifies_recovery_when_all_codex_windows_have_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "plan_type": "plus",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            recovered_plan_types: list[str] = []
            service.set_quota_recovered_callback(recovered_plan_types.append)
            service.mark_auth_file_quota_exhausted("codex-demo.json", retry_after_seconds=3600)

            def fake_get(url, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                del headers, timeout, proxies, verify, kwargs
                if url == CODEX_USAGE_URL:
                    return FakeResponse(
                        {
                            "plan_type": "plus",
                            "rate_limit": {
                                "primary_window": {"used_percent": 25, "reset_after_seconds": 3600},
                                "secondary_window": {"used_percent": 50, "reset_after_seconds": 7200},
                            },
                        }
                    )
                if url == CODEX_RESET_CREDITS_URL:
                    return FakeResponse({"credits": []})
                raise AssertionError(f"Unexpected GET request: {url}")

            with patch_requests_session(get=fake_get):
                result = service.refresh_all_auth_file_quota_snapshots(file_delay_seconds=0)

        self.assertEqual(["codex-demo.json"], result["refreshed"])
        self.assertEqual(["plus"], recovered_plan_types)

    def test_quota_retry_after_waits_for_all_exhausted_codex_windows(self) -> None:
        now = datetime.now(timezone.utc)
        retry_after = CodexOAuthService._quota_retry_after_seconds(
            {
                "windows": [
                    {
                        "label": "Codex 5 小时",
                        "remaining_percent": 0,
                        "reset_at": (now + timedelta(seconds=180)).isoformat(),
                    },
                    {
                        "label": "Codex 7 天",
                        "used_percent": 100,
                        "reset_at": (now + timedelta(hours=2)).isoformat(),
                    },
                    {
                        "label": "Code Review 5 小时",
                        "used_percent": 100,
                        "reset_at": (now + timedelta(seconds=30)).isoformat(),
                    },
                ]
            }
        )

        assert retry_after is not None
        self.assertGreater(retry_after, 7_190)
        self.assertLessEqual(retry_after, 7_200)

    def test_quota_refresh_does_not_replace_existing_cooldown_when_reset_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self._build_service(Path(tmp_dir))
            service._quota_cooldowns["codex-demo.json"] = time.time() + 3600

            service._sync_quota_cooldown_from_quota(
                "codex-demo.json",
                {
                    "windows": [
                        {
                            "label": "Codex 5 小时",
                            "remaining_percent": 0,
                        }
                    ]
                },
            )

        self.assertGreater(service._quota_cooldowns["codex-demo.json"] - time.time(), 3500)

    def test_record_success_refreshes_stale_quota_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            state_file = auth_dir / ".state" / "auth_files.json"
            state_file.parent.mkdir(parents=True)
            state_file.write_text(
                json.dumps(
                    {
                        "files": {
                            "codex-demo.json": {
                                "quota": {
                                    "status": "ok",
                                    "refreshed_at": "2000-01-01T00:00:00Z",
                                    "windows": [
                                        {
                                            "label": "Codex 5 小时",
                                            "used_percent": 100.0,
                                            "remaining_percent": 0.0,
                                            "reset_at": "2000-01-01T00:00:00Z",
                                        }
                                    ],
                                },
                                "quota_error": "",
                                "quota_refreshed_at": "2000-01-01T00:00:00Z",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            before = service.list_auth_files()["files"][0]
            calls: list[str] = []

            def fake_get(url, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                del headers, timeout, proxies, verify, kwargs
                calls.append(url)
                return FakeResponse(
                    {
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 25,
                                "reset_after_seconds": 3600,
                            }
                        }
                    }
                )

            with patch_requests_session(get=fake_get):
                service.record_auth_file_success("codex-demo.json")
            after = service.list_auth_files()["files"][0]

        self.assertEqual("available", before["availability_status"])
        self.assertEqual([CODEX_USAGE_URL], calls)
        self.assertEqual(75.0, after["quota"]["windows"][0]["remaining_percent"])
        self.assertEqual("", after["quota_error"])
        self.assertEqual("available", after["availability_status"])

    def test_record_success_keeps_fresh_quota_snapshot_without_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            state_file = auth_dir / ".state" / "auth_files.json"
            state_file.parent.mkdir(parents=True)
            state_file.write_text(
                json.dumps(
                    {
                        "files": {
                            "codex-demo.json": {
                                "quota": {
                                    "status": "ok",
                                    "refreshed_at": "2999-01-01T00:00:00Z",
                                    "windows": [
                                        {
                                            "label": "Codex 5 小时",
                                            "used_percent": 25.0,
                                            "remaining_percent": 75.0,
                                            "reset_at": "2999-01-01T00:00:00Z",
                                        }
                                    ],
                                },
                                "quota_error": "",
                                "quota_refreshed_at": "2999-01-01T00:00:00Z",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)

            def fake_get(url, **kwargs):
                del url, kwargs
                raise AssertionError("Quota refresh should not run")

            with patch_requests_session(get=fake_get):
                service.record_auth_file_success("codex-demo.json")
            after = service.list_auth_files()["files"][0]

        self.assertEqual(75.0, after["quota"]["windows"][0]["remaining_percent"])
        self.assertEqual("available", after["availability_status"])

    def test_get_auth_file_quota_skips_duplicate_refresh_for_same_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            request_started = threading.Event()
            release_request = threading.Event()
            errors: list[BaseException] = []
            first_result: dict[str, Any] = {}
            call_count = 0

            def fake_get(url, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                nonlocal call_count
                del url, headers, timeout, proxies, verify, kwargs
                call_count += 1
                request_started.set()
                release_request.wait(2)
                return FakeResponse(
                    {
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 25,
                                "reset_after_seconds": 3600,
                            }
                        }
                    }
                )

            def run_first_refresh() -> None:
                try:
                    first_result.update(service.get_auth_file_quota("codex-demo.json"))
                except BaseException as exc:
                    errors.append(exc)

            with patch_requests_session(get=fake_get):
                worker = threading.Thread(target=run_first_refresh)
                worker.start()
                try:
                    self.assertTrue(request_started.wait(1))
                    duplicate_result = service.get_auth_file_quota("codex-demo.json")
                finally:
                    release_request.set()
                    worker.join(2)

        self.assertFalse(worker.is_alive())
        self.assertEqual([], errors)
        self.assertEqual(1, call_count)
        self.assertTrue(duplicate_result["skipped"])
        self.assertEqual("quota_refresh_in_progress", duplicate_result["reason"])
        self.assertEqual(75.0, first_result["windows"][0]["remaining_percent"])

    def test_expired_auth_file_without_refresh_token_is_still_a_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "expired": "2000-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            service.add_model("gpt-5.4")

            with patch.object(service, "get_auth_file_quota") as quota_mock:
                candidates = service.iter_auth_candidates_for_model("gpt-5.4")
                quota_mock.assert_not_called()
            auth_file = service.list_auth_files()["files"][0]

        self.assertEqual(["codex-demo.json"], [candidate.name for candidate in candidates])
        self.assertEqual("auth_check_required", auth_file["availability_status"])
        self.assertEqual(
            "待验证：access_token 已过期且缺少 refresh_token，会先用当前 access_token 请求一次",
            auth_file["availability_status_message"],
        )
        self.assertEqual("", auth_file["usage_error_type"])
        self.assertEqual("", auth_file["usage_status_message"])

    def test_auth_file_usage_status_is_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)

            service.record_auth_file_failure(
                "codex-demo.json",
                "login expired",
                status_code=401,
                error_type="invalid_grant",
            )
            failed_entry = service.list_auth_files()["files"][0]
            service.record_auth_file_success("codex-demo.json")
            next_service = self._build_service(root)
            success_entry = next_service.list_auth_files()["files"][0]

        self.assertEqual("error", failed_entry["usage_status"])
        self.assertEqual("login expired", failed_entry["usage_status_message"])
        self.assertEqual(401, failed_entry["usage_status_code"])
        self.assertEqual("invalid_grant", failed_entry["usage_error_type"])
        self.assertEqual("auth_failed", failed_entry["availability_status"])
        self.assertEqual("success", success_entry["usage_status"])
        self.assertEqual("success", success_entry["usage_status_message"])
        self.assertEqual("available", success_entry["availability_status"])

    def test_expired_auth_file_refresh_failure_records_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "refresh_token": "refresh-demo",
                        "plan_type": "pro",
                        "expired": "2000-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            service.add_model("gpt-5.4")

            def fake_post(url, data=None, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                del url, data, headers, timeout, proxies, verify, kwargs
                return FakeResponse(
                    {"error": "invalid_grant"},
                    status_code=400,
                    text="invalid_grant",
                )

            with patch_requests_session(post=fake_post):
                candidates = service.iter_auth_candidates_for_model("gpt-5.4")
            auth_file = service.list_auth_files()["files"][0]

        self.assertEqual([], candidates)
        self.assertEqual("error", auth_file["usage_status"])
        self.assertIn("invalid_grant", auth_file["usage_status_message"])
        self.assertEqual("token_refresh_failed", auth_file["usage_error_type"])
        self.assertEqual("auth_failed", auth_file["availability_status"])
        self.assertEqual(
            "认证失败：access_token 过期后使用 refresh_token 刷新失败，请重新登录",
            auth_file["availability_status_message"],
        )

    def test_quota_refresh_does_not_refresh_token_after_authentication_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            auth_file = auth_dir / "codex-demo.json"
            auth_file.write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "account_id": "account-123",
                        "access_token": "old-access",
                        "refresh_token": "refresh-demo",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            service.add_model("gpt-5.4")
            service.record_auth_file_failure(
                "codex-demo.json",
                "invalid or expired token",
                status_code=401,
                error_type="authentication_error",
            )
            before = service.list_auth_files()["files"][0]
            skipped_candidates = service.iter_auth_candidates_for_model("gpt-5.4")
            captured_authorizations: list[str] = []

            def fake_get(url, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                del url, timeout, proxies, verify, kwargs
                captured_authorizations.append(str((headers or {}).get("Authorization") or ""))
                return FakeResponse(
                    {"error": {"message": "invalid or expired token"}},
                    status_code=401,
                    text="invalid or expired token",
                )

            def fake_post(url, data=None, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                del url, data, headers, timeout, proxies, verify, kwargs
                raise AssertionError("Quota refresh must not refresh OAuth tokens")

            with patch_requests_session(get=fake_get, post=fake_post):
                with self.assertRaisesRegex(ValueError, "invalid or expired token"):
                    service.get_auth_file_quota("codex-demo.json")
            after = service.list_auth_files()["files"][0]
            next_payload = json.loads(auth_file.read_text(encoding="utf-8"))

        self.assertEqual("auth_failed", before["availability_status"])
        self.assertEqual([], skipped_candidates)
        self.assertEqual(["Bearer old-access"], captured_authorizations)
        self.assertEqual("old-access", next_payload["access_token"])
        self.assertEqual("refresh-demo", next_payload["refresh_token"])
        self.assertEqual("account-123", after["account_id"])
        self.assertEqual("auth_failed", after["availability_status"])
        self.assertIn("invalid or expired token", after["usage_status_message"])
        self.assertEqual("authentication_error", after["usage_error_type"])

    def test_quota_request_uses_oauth_network_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(
                root,
                FakeConfigManager(
                    oauth_proxy="http://127.0.0.1:7890",
                    oauth_verify_ssl=True,
                ),
            )
            captured: dict[str, Any] = {}

            def fake_get(url, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                captured["proxies"] = proxies
                captured["verify"] = verify
                del url, headers, timeout, kwargs
                return FakeResponse({})

            with patch_requests_session(get=fake_get):
                service.get_auth_file_quota("codex-demo.json")

        self.assertEqual(
            {
                "http": "http://127.0.0.1:7890",
                "https": "http://127.0.0.1:7890",
                "all": None,
            },
            captured["proxies"],
        )
        self.assertTrue(captured["verify"])

    def test_quota_request_prefers_auth_file_proxy_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "expired": "2999-01-01T00:00:00Z",
                        "proxy_url": "http://127.0.0.1:7891",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(
                root,
                FakeConfigManager(
                    oauth_proxy="http://127.0.0.1:7890",
                    oauth_verify_ssl=True,
                ),
            )
            captured: dict[str, Any] = {}

            def fake_get(url, headers=None, timeout=None, proxies=None, verify=None, **kwargs):
                captured["proxies"] = proxies
                captured["verify"] = verify
                del url, headers, timeout, kwargs
                return FakeResponse({})

            with patch_requests_session(get=fake_get):
                service.get_auth_file_quota("codex-demo.json")

        self.assertEqual(
            {
                "http": "http://127.0.0.1:7891",
                "https": "http://127.0.0.1:7891",
                "all": None,
            },
            captured["proxies"],
        )
        self.assertTrue(captured["verify"])

    def test_list_models_uses_default_manual_codex_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self._build_service(Path(tmp_dir))

            result = service.list_models()

        model_ids = [model["id"] for model in result["models"]]
        self.assertEqual(list(DEFAULT_CODEX_MODEL_IDS), model_ids)
        self.assertIn("gpt-6.3-astra", model_ids)
        self.assertNotIn("gpt-6.2-astra", model_ids)
        self.assertIn("gpt-6.2-sol", model_ids)
        self.assertIn("gpt-6.1-sol", model_ids)
        self.assertNotIn("gpt-5.6-sol", model_ids)
        self.assertNotIn("gpt-6.1-terra", model_ids)
        self.assertIn("gpt-6-luna", model_ids)
        self.assertNotIn("gpt-6-sol", model_ids)
        self.assertNotIn("gpt-5.5", model_ids)
        self.assertNotIn("gpt-5.3-codex", model_ids)
        self.assertEqual(list(DEFAULT_CODEX_MODEL_IDS), result["built_in_models"])
        self.assertNotIn("source", result)
        self.assertNotIn("updated_at", result)
        self.assertNotIn("tiers", result)
        self.assertEqual(list(CODEX_MODEL_REFERENCE_URLS), result["reference_urls"])
        self.assertEqual((), service.list_model_names())

    def test_add_and_delete_models_persists_manual_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            service = self._build_service(root)

            added = service.add_model("gpt-custom")
            models_file = root / "data" / "oauth" / "codex" / "models.json"
            added_payload = json.loads(models_file.read_text(encoding="utf-8"))
            deleted = service.delete_model("gpt-custom")
            deleted_payload = json.loads(models_file.read_text(encoding="utf-8"))
            with self.assertRaisesRegex(ValueError, "Auth file not found"):
                service.export_auth_files(["models.json"])
            with self.assertRaisesRegex(ValueError, "Auth file not found"):
                service.delete_auth_file("models.json")

        self.assertIn("gpt-custom", [model["id"] for model in added["models"]])
        self.assertEqual(list(DEFAULT_CODEX_MODEL_IDS), [model["id"] for model in deleted["models"]])
        self.assertEqual([*DEFAULT_CODEX_MODEL_IDS, "gpt-custom"], added_payload)
        self.assertEqual(list(DEFAULT_CODEX_MODEL_IDS), deleted_payload)

    def test_restore_builtin_models_readds_defaults_without_removing_custom_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self._build_service(Path(tmp_dir))

            service.add_model("gpt-custom")
            service.delete_model(DEFAULT_CODEX_MODEL_IDS[0])
            restored = service.restore_builtin_models()

        model_ids = [model["id"] for model in restored["models"]]
        self.assertIn("gpt-custom", model_ids)
        self.assertTrue(set(DEFAULT_CODEX_MODEL_IDS).issubset(set(model_ids)))

    def test_saved_catalog_restores_new_models_and_preserves_custom_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            models_file = root / "data" / "oauth" / "codex" / "models.json"
            models_file.parent.mkdir(parents=True)
            saved_ids = ["gpt-6-astra", "gpt-custom"]
            models_file.write_text(json.dumps(saved_ids), encoding="utf-8", newline="\n")
            service = self._build_service(root)

            initial = service.list_models()
            self.assertEqual(saved_ids, [model["id"] for model in initial["models"]])
            restored = service.restore_builtin_models()
            restored_ids = [model["id"] for model in restored["models"]]

            self.assertEqual(saved_ids, restored_ids[:2])
            self.assertIn("gpt-6.3-astra", restored_ids)
            self.assertNotIn("gpt-6.2-astra", restored_ids)
            self.assertIn("gpt-6.2-sol", restored_ids)
            self.assertEqual(len(restored_ids), len(set(restored_ids)))
            self.assertEqual(restored_ids, json.loads(models_file.read_text(encoding="utf-8")))

    def test_codex_image_models_manage_default_and_reserved_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            service = self._build_service(root)

            initial = service.list_image_models()
            self.assertIn("gpt-image-2.6-sunburst", initial["built_in_models"])
            self.assertIn("gpt-image-2.6-flare", initial["built_in_models"])
            service.add_image_model("gpt-image-custom")
            service.set_default_image_model("gpt-image-custom")
            service.delete_image_model(DEFAULT_CODEX_IMAGE_MODEL_ID)
            restored = service.restore_builtin_image_models()
            image_models_file = root / "data" / "oauth" / "codex" / "image_models.json"
            image_settings_file = root / "data" / "oauth" / "codex" / "image_settings.json"
            with self.assertRaisesRegex(ValueError, "Auth file not found"):
                service.export_auth_files(["image_models.json"])
            with self.assertRaisesRegex(ValueError, "Auth file not found"):
                service.delete_auth_file("image_settings.json")
            image_models_file_exists = image_models_file.exists()
            image_settings_file_exists = image_settings_file.exists()

        initial_model_ids = [model["id"] for model in initial["models"]]
        restored_model_ids = [model["id"] for model in restored["models"]]
        self.assertEqual(list(DEFAULT_CODEX_IMAGE_MODEL_IDS), initial_model_ids)
        self.assertNotIn("gpt-image-1.5", initial_model_ids)
        self.assertNotIn("gpt-image-1", initial_model_ids)
        self.assertEqual(DEFAULT_CODEX_IMAGE_MODEL_ID, initial["default_model"])
        self.assertIn("gpt-image-custom", restored_model_ids)
        self.assertTrue(set(DEFAULT_CODEX_IMAGE_MODEL_IDS).issubset(set(restored_model_ids)))
        self.assertEqual("gpt-image-custom", restored["default_model"])
        self.assertTrue(image_models_file_exists)
        self.assertTrue(image_settings_file_exists)

    def test_iter_auth_candidates_does_not_precheck_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            first = auth_dir / "codex-first.json"
            second = auth_dir / "codex-second.json"
            first.write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "first@example.com",
                        "access_token": "access-first",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            second.write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "second@example.com",
                        "access_token": "access-second",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            os.utime(second, (1000, 1000))
            os.utime(first, (2000, 2000))
            service = self._build_service(root)
            service.add_model("gpt-5.4")

            with patch.object(service, "get_auth_file_quota") as quota_mock:
                candidates = service.iter_auth_candidates_for_model("gpt-5.4")
                quota_mock.assert_not_called()

        self.assertEqual(
            ["codex-first.json", "codex-second.json"],
            [candidate.name for candidate in candidates],
        )

    def test_iter_auth_candidates_prioritizes_last_success_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            first = auth_dir / "codex-first.json"
            second = auth_dir / "codex-second.json"
            first.write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "first@example.com",
                        "access_token": "access-first",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            second.write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "second@example.com",
                        "access_token": "access-second",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            os.utime(second, (1000, 1000))
            os.utime(first, (2000, 2000))
            service = self._build_service(root)
            service.add_model("gpt-5.4")
            service.record_auth_file_success("codex-second.json")

            next_service = self._build_service(root)
            candidates = next_service.iter_auth_candidates_for_model("gpt-5.4")
            next_service.mark_auth_file_quota_exhausted("codex-second.json", retry_after_seconds=60)
            cooling_candidates = next_service.iter_auth_candidates_for_model("gpt-5.4")

        self.assertEqual(
            ["codex-second.json", "codex-first.json"],
            [candidate.name for candidate in candidates],
        )
        self.assertEqual(["codex-first.json"], [candidate.name for candidate in cooling_candidates])

    def test_iter_auth_candidates_skips_quota_cooling_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            first = auth_dir / "codex-first.json"
            second = auth_dir / "codex-second.json"
            first.write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "first@example.com",
                        "access_token": "access-first",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            second.write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "second@example.com",
                        "access_token": "access-second",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            os.utime(second, (1000, 1000))
            os.utime(first, (2000, 2000))
            service = self._build_service(root)
            service.add_model("gpt-5.4")
            service.mark_auth_file_quota_exhausted("codex-first.json", retry_after_seconds=60)

            with patch.object(service, "get_auth_file_quota") as quota_mock:
                candidates = service.iter_auth_candidates_for_model("gpt-5.4")
                quota_mock.assert_not_called()

        self.assertEqual(["codex-second.json"], [candidate.name for candidate in candidates])

    def test_quota_cooldown_persists_across_restart_and_expires_automatically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            service.add_model("gpt-5.4")
            with patch("src.services.codex_oauth_service.time.time", return_value=1_000.0):
                service.mark_auth_file_quota_exhausted("codex-demo.json", retry_after_seconds=60)

            next_service = self._build_service(root)
            with patch("src.services.codex_oauth_service.time.time", return_value=1_030.0):
                cooling_candidates = next_service.iter_auth_candidates_for_model("gpt-5.4")
                retry_after = next_service.get_quota_retry_after_seconds()
                cooling_entry = next_service.list_auth_files()["files"][0]
            with patch("src.services.codex_oauth_service.time.time", return_value=1_061.0):
                recovered_candidates = next_service.iter_auth_candidates_for_model("gpt-5.4")
                recovered_retry_after = next_service.get_quota_retry_after_seconds()
                recovered_entry = next_service.list_auth_files()["files"][0]

            state = json.loads((auth_dir / ".state" / "auth_files.json").read_text(encoding="utf-8"))

        self.assertEqual([], cooling_candidates)
        self.assertEqual(30, retry_after)
        self.assertEqual("quota_cooldown", cooling_entry["availability_status"])
        self.assertEqual(["codex-demo.json"], [candidate.name for candidate in recovered_candidates])
        self.assertIsNone(recovered_retry_after)
        self.assertEqual("available", recovered_entry["availability_status"])
        self.assertIsNone(state["files"]["codex-demo.json"]["quota_cooldown_until"])

    def test_persisted_exhausted_quota_snapshot_controls_candidates_until_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            service.add_model("gpt-5.4")
            state_file = auth_dir / ".state" / "auth_files.json"
            state_file.parent.mkdir(parents=True, exist_ok=True)
            future_reset = datetime.now(timezone.utc) + timedelta(minutes=5)
            state_file.write_text(
                json.dumps(
                    {
                        "files": {
                            "codex-demo.json": {
                                "quota": {
                                    "windows": [
                                        {
                                            "label": "Codex 5 小时",
                                            "remaining_percent": 0,
                                            "reset_at": future_reset.isoformat(),
                                        }
                                    ]
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            cooling_service = self._build_service(root)
            cooling_candidates = cooling_service.iter_auth_candidates_for_model("gpt-5.4")
            cooling_entry = cooling_service.list_auth_files()["files"][0]

            state = json.loads(state_file.read_text(encoding="utf-8"))
            state["files"]["codex-demo.json"]["quota"]["windows"][0]["reset_at"] = "2000-01-01T00:00:00Z"
            state_file.write_text(json.dumps(state), encoding="utf-8")
            recovered_service = self._build_service(root)
            recovered_candidates = recovered_service.iter_auth_candidates_for_model("gpt-5.4")
            recovered_entry = recovered_service.list_auth_files()["files"][0]

        self.assertEqual([], cooling_candidates)
        self.assertEqual("quota_cooldown", cooling_entry["availability_status"])
        self.assertEqual(["codex-demo.json"], [candidate.name for candidate in recovered_candidates])
        self.assertEqual("available", recovered_entry["availability_status"])

    def test_reset_auth_file_quota_state_restores_quota_cooling_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            first = auth_dir / "codex-first.json"
            second = auth_dir / "codex-second.json"
            first.write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "first@example.com",
                        "access_token": "access-first",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            second.write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "second@example.com",
                        "access_token": "access-second",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            os.utime(second, (1000, 1000))
            os.utime(first, (2000, 2000))
            state_file = auth_dir / ".state" / "auth_files.json"
            state_file.parent.mkdir(parents=True)
            state_file.write_text(
                json.dumps(
                    {
                        "files": {
                            "codex-first.json": {
                                "quota": {
                                    "status": "ok",
                                    "refreshed_at": "2026-07-09T00:00:00Z",
                                    "windows": [
                                        {
                                            "label": "Codex 5 小时",
                                            "used_percent": 100.0,
                                            "remaining_percent": 0.0,
                                            "reset_at": "2026-07-09T01:00:00Z",
                                        }
                                    ],
                                },
                                "quota_error": "usage_limit_reached",
                                "quota_refreshed_at": "2026-07-09T00:00:00Z",
                                "usage_status": "error",
                                "usage_status_message": "usage_limit_reached",
                                "usage_status_code": 429,
                                "usage_error_type": "usage_limit_reached",
                                "usage_retry_after_seconds": 60,
                                "usage_status_updated_at": "2026-07-09T00:00:00Z",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            service.add_model("gpt-5.4")
            service.mark_auth_file_quota_exhausted("codex-first.json", retry_after_seconds=60)

            before_candidates = service.iter_auth_candidates_for_model("gpt-5.4")
            before_entry = next(
                item for item in service.list_auth_files()["files"] if item["name"] == "codex-first.json"
            )
            result = service.reset_auth_file_quota_state("codex-first.json")
            after_candidates = service.iter_auth_candidates_for_model("gpt-5.4")
            after_state = json.loads(state_file.read_text(encoding="utf-8"))
            after_file_state = after_state["files"]["codex-first.json"]

        self.assertEqual(["codex-second.json"], [candidate.name for candidate in before_candidates])
        self.assertEqual("quota_cooldown", before_entry["availability_status"])
        self.assertEqual("ok", result["status"])
        self.assertEqual("codex-first.json", result["name"])
        self.assertNotIn("codex-first.json", service._quota_cooldowns)
        self.assertEqual(
            ["codex-first.json", "codex-second.json"],
            [candidate.name for candidate in after_candidates],
        )
        self.assertIsNone(result["auth_file"]["quota"])
        self.assertEqual("", result["auth_file"]["quota_error"])
        self.assertEqual("", result["auth_file"]["quota_refreshed_at"])
        self.assertEqual("unknown", result["auth_file"]["usage_status"])
        self.assertEqual("", result["auth_file"]["usage_error_type"])
        self.assertEqual("available", result["auth_file"]["availability_status"])
        self.assertNotIn("quota", after_file_state)
        self.assertNotIn("quota_error", after_file_state)
        self.assertNotIn("quota_refreshed_at", after_file_state)
        self.assertEqual("unknown", after_file_state["usage_status"])
        self.assertIsNone(after_file_state["usage_status_code"])
        self.assertEqual("", after_file_state["usage_error_type"])

    def test_reset_auth_file_quota_state_keeps_auth_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            (auth_dir / "codex-demo.json").write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            service.add_model("gpt-5.4")
            service.record_auth_file_failure(
                "codex-demo.json",
                "invalid or expired token",
                status_code=401,
                error_type="authentication_error",
            )
            service.mark_auth_file_quota_exhausted("codex-demo.json", retry_after_seconds=60)

            result = service.reset_auth_file_quota_state("codex-demo.json")
            candidates = service.iter_auth_candidates_for_model("gpt-5.4")
            auth_file = service.list_auth_files()["files"][0]

        self.assertEqual("ok", result["status"])
        self.assertNotIn("codex-demo.json", service._quota_cooldowns)
        self.assertEqual([], candidates)
        self.assertEqual("auth_failed", auth_file["availability_status"])
        self.assertEqual("error", auth_file["usage_status"])
        self.assertEqual("invalid or expired token", auth_file["usage_status_message"])
        self.assertEqual(401, auth_file["usage_status_code"])
        self.assertEqual("authentication_error", auth_file["usage_error_type"])

    def test_auth_file_enabled_state_persists_and_controls_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            auth_dir = root / "data" / "oauth" / "codex"
            auth_dir.mkdir(parents=True)
            auth_file = auth_dir / "codex-demo.json"
            auth_file.write_text(
                json.dumps(
                    {
                        "type": "codex",
                        "email": "codex@example.com",
                        "access_token": "access-demo",
                        "plan_type": "pro",
                        "expired": "2999-01-01T00:00:00Z",
                    }
                ),
                encoding="utf-8",
            )
            service = self._build_service(root)
            service.add_model("gpt-5.4")

            initial_entry = service.list_auth_files()["files"][0]
            disabled_result = service.set_auth_file_enabled("codex-demo.json", False)
            import_result = service.import_auth_files(
                [
                    (
                        "codex-demo.json",
                        json.dumps(
                            {
                                "type": "codex",
                                "email": "codex@example.com",
                                "access_token": "access-updated",
                                "plan_type": "pro",
                                "expired": "2999-01-01T00:00:00Z",
                            }
                        ).encode("utf-8"),
                    )
                ]
            )
            state_payload = json.loads((auth_dir / ".state" / "auth_files.json").read_text(encoding="utf-8"))
            next_service = self._build_service(root)
            disabled_entry = next_service.list_auth_files()["files"][0]
            disabled_candidates = next_service.iter_auth_candidates_for_model("gpt-5.4")
            enabled_result = next_service.set_auth_file_enabled("codex-demo.json", True)
            enabled_candidates = next_service.iter_auth_candidates_for_model("gpt-5.4")

        self.assertTrue(initial_entry["enabled"])
        self.assertFalse(initial_entry["disabled"])
        self.assertFalse(disabled_result["enabled"])
        self.assertTrue(disabled_result["disabled"])
        self.assertEqual(1, import_result.imported)
        self.assertTrue(state_payload["files"]["codex-demo.json"]["disabled"])
        self.assertFalse(disabled_entry["enabled"])
        self.assertTrue(disabled_entry["disabled"])
        self.assertEqual("disabled", disabled_entry["availability_status"])
        self.assertEqual("已禁用：不会参与请求调度", disabled_entry["availability_status_message"])
        self.assertEqual([], disabled_candidates)
        self.assertTrue(enabled_result["enabled"])
        self.assertFalse(enabled_result["disabled"])
        self.assertEqual(["codex-demo.json"], [candidate.name for candidate in enabled_candidates])
        self.assertEqual(["access-updated"], [candidate.access_token for candidate in enabled_candidates])


if __name__ == "__main__":
    unittest.main()
