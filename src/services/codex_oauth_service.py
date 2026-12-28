#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Codex OAuth 登录与认证文件管理。"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, urlencode, urlparse
from weakref import WeakValueDictionary

import requests
from gevent import Timeout
from gevent.lock import RLock
from gevent.pool import Group

from ..application.app_context import AppContext
from ..config.openai_model_catalog import (
    CODEX_MODEL_REFERENCE_URLS,
    DEFAULT_CODEX_IMAGE_MODEL_ID,
    DEFAULT_CODEX_IMAGE_MODEL_IDS,
    DEFAULT_CODEX_MODEL_IDS,
)
from ..utils.app_version import get_app_version
from ..utils.blocking_io import blocking_io, run_blocking
from ..utils.concurrency import CooperativeLock
from ..utils.local_time import format_local_datetime
from ..utils.net import (
    PROXY_MODE_CUSTOM,
    apply_requests_proxy_settings,
    build_requests_proxy_settings,
    build_requests_request_proxies,
)
from ..utils.proxy_warning import ProxyWarningRequired, request_with_proxy_warning_retry
from .oauth_auth_file_archive import (
    OAuthAuthFileExport,
    OAuthAuthFileImportResult,
    build_auth_files_zip,
    expand_auth_file_import_sources,
    move_auth_file_to_deleted,
)
from .oauth_file_io import oauth_file_operation, write_json_file

if TYPE_CHECKING:
    from ..repositories import LogRepository

CODEX_AUTH_URL = "https://auth.openai.com/oauth/authorize"
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_REDIRECT_URI = "http://127.0.0.1:1455/auth/callback"
CODEX_SCOPE = "openid profile email offline_access"
CODEX_ORIGINATOR = "codex_cli_rs"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_RESET_CREDITS_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
CODEX_RESET_CREDIT_CONSUME_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits/consume"
CODEX_USER_AGENT = f"llm-proxy/{get_app_version()}"
CODEX_QUOTA_USER_AGENT = CODEX_USER_AGENT
CODEX_ACCESS_TOKEN_REFRESH_WINDOW = timedelta(minutes=5)
CODEX_SCHEDULED_REFRESH_INTERVAL = timedelta(days=8)
CODEX_QUOTA_AUTO_REFRESH_INTERVAL_SECONDS = 60 * 60
CODEX_QUOTA_AUTO_REFRESH_FILE_DELAY_SECONDS = 10
CODEX_USAGE_RESET_DROP_PERCENT = 1.0
CODEX_USAGE_ACTIVE_REFRESH_INTERVAL_SECONDS = 10 * 60
CODEX_USAGE_ACTIVE_REFRESH_DELAY_SECONDS = 60
CODEX_AUTH_FILE_PLAN_SORT_ORDER = {
    "pro": 0,
    "prolite": 1,
    "plus": 2,
    "free": 3,
}
OAUTH_SESSION_TTL_SECONDS = 10 * 60
AUTH_FAILURE_ERROR_TYPES = {
    "authentication_error",
    "invalid_api_key",
    "invalid_grant",
    "refresh_token_reused",
    "token_refresh_failed",
}


@dataclass(frozen=True)
class CodexAuthCandidate:
    """可用于一次 Codex 请求的认证文件快照。"""

    name: str
    path: Path
    access_token: str
    account_id: str
    email: str
    plan_type: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class _CodexOAuthSession:
    """Codex OAuth 临时会话。"""

    state: str
    code_verifier: str
    code_challenge: str
    expires_at: float


class CodexOAuthAuthenticationError(ValueError):
    """表示 Codex OAuth 认证文件当前无法访问上游控制接口。"""


class CodexOAuthService:
    """处理 Codex OAuth 授权、认证文件生成与配额查询。"""

    def __init__(self, ctx: AppContext, log_repository: LogRepository | None = None):
        self._logger = ctx.logger
        self._config_manager = ctx.config_manager
        self._auth_dir = ctx.root_path / "data" / "oauth" / "codex"
        self._deleted_dir = self._auth_dir / "deleted"
        self._models_file = self._auth_dir / "models.json"
        self._image_models_file = self._auth_dir / "image_models.json"
        self._image_settings_file = self._auth_dir / "image_settings.json"
        self._state_file = self._auth_dir / ".state" / "auth_files.json"
        self._file_lock = RLock()
        self._sessions: dict[str, _CodexOAuthSession] = {}
        self._quota_cooldowns: dict[str, float] = {}
        self._quota_versions: dict[str, int] = {}
        # 等待同账号的网络操作必须让出 Hub，不能依赖宿主是否替换 threading。
        self._quota_refresh_locks: WeakValueDictionary[str, CooperativeLock] = WeakValueDictionary()
        self._token_refresh_locks: WeakValueDictionary[str, CooperativeLock] = WeakValueDictionary()
        self._quota_auto_refresh_worker: Any | None = None
        self._delayed_refreshes = Group()
        self._quota_recovered_callback: Callable[[str], Any] | None = None
        self._log_repository = log_repository
        self._active_auth_file_name: str | None = None
        self._candidate_state_lock = RLock()
        self._candidate_prepare_locks: WeakValueDictionary[str, CooperativeLock] = WeakValueDictionary()
        self._usage_refresh_next_at: dict[str, float] = {}

    def set_quota_recovered_callback(self, callback: Callable[[str], Any] | None) -> None:
        """设置额度确认恢复后的通知回调，参数为恢复账号的套餐类型。"""
        self._quota_recovered_callback = callback

    def start_login(self) -> dict[str, Any]:
        """生成新的 Codex OAuth 授权链接。"""
        self._purge_expired_sessions()
        state = secrets.token_urlsafe(24)
        code_verifier = self._generate_code_verifier()
        code_challenge = self._generate_code_challenge(code_verifier)
        expires_at = time.time() + OAUTH_SESSION_TTL_SECONDS
        self._sessions[state] = _CodexOAuthSession(
            state=state,
            code_verifier=code_verifier,
            code_challenge=code_challenge,
            expires_at=expires_at,
        )

        params = {
            "client_id": CODEX_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": CODEX_REDIRECT_URI,
            "scope": CODEX_SCOPE,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "originator": CODEX_ORIGINATOR,
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow": "true",
        }
        authorization_url = f"{CODEX_AUTH_URL}?{urlencode(params)}"
        return {
            "authorization_url": authorization_url,
            "auth_url": authorization_url,
            "state": state,
            "redirect_uri": CODEX_REDIRECT_URI,
            "expires_at": self._format_timestamp(expires_at),
        }

    def complete_login(self, callback_url: str) -> dict[str, Any]:
        """根据回调 URL 换取 token 并写入认证文件。"""
        parsed_callback = self._parse_callback_url(callback_url)
        state = parsed_callback["state"]
        code = parsed_callback["code"]
        error = parsed_callback["error"]
        if error:
            raise ValueError(f"Codex OAuth failed: {error}")
        if not state:
            raise ValueError("Callback URL missing state")
        if not code:
            raise ValueError("Callback URL missing code")

        self._purge_expired_sessions()
        session = self._sessions.get(state)
        if session is None:
            raise ValueError("OAuth state is unknown or expired")

        token_data = self._exchange_code_for_tokens(code, session.code_verifier)
        claims = self._parse_jwt_claims(str(token_data.get("id_token") or ""))
        auth_info = claims.get("https://api.openai.com/auth")
        if not isinstance(auth_info, dict):
            auth_info = {}

        email = str(claims.get("email") or "").strip()
        if not email:
            raise ValueError("Codex token storage missing account information")
        account_id = str(auth_info.get("chatgpt_account_id") or "").strip()
        plan_type = str(auth_info.get("chatgpt_plan_type") or "").strip()
        expires_at = self._token_expiration(token_data)
        auth_payload = {
            "type": "codex",
            "id_token": token_data.get("id_token") or "",
            "access_token": token_data.get("access_token") or "",
            "refresh_token": token_data.get("refresh_token") or "",
            "account_id": account_id,
            "email": email,
            "plan_type": plan_type,
            "expired": self._format_datetime(expires_at),
            "last_refresh": self._format_datetime(datetime.now(timezone.utc)),
        }
        auth_file = self._write_auth_file(auth_payload, state)
        self._reset_auth_file_runtime_state(auth_file.name)
        self._sessions.pop(state, None)
        self._logger.info("Codex OAuth auth file generated: file=%s email=%s", auth_file.name, email or "<empty>")
        return {
            "status": "ok",
            "auth_file": self._build_auth_file_entry(auth_file),
        }

    def list_auth_files(self) -> dict[str, Any]:
        """列出本地 Codex OAuth 认证文件。"""
        files: list[dict[str, Any]] = []
        state = self._load_auth_file_state()
        for path in self._iter_auth_file_paths():
            entry = self._build_auth_file_entry(path, state)
            if entry:
                files.append(entry)
        files.sort(key=self._auth_file_display_sort_key)
        return {
            "files": files,
            "total": len(files),
            "auth_dir": str(self._auth_dir),
        }

    @classmethod
    def _auth_file_display_sort_key(cls, item: dict[str, Any]) -> tuple[int, int, int, str, str]:
        """按额度、启用状态、套餐和认证文件名生成管理页排序键。"""
        quota = item.get("quota")
        has_available_quota = isinstance(quota, dict) and cls._has_available_codex_quota(quota)
        enabled = item.get("enabled") is True
        plan_type = re.sub(r"[^a-z0-9]+", "", str(item.get("plan_type") or "").strip().lower())
        name = str(item.get("name") or "")
        return (
            0 if has_available_quota else 1,
            0 if enabled else 1,
            CODEX_AUTH_FILE_PLAN_SORT_ORDER.get(plan_type, len(CODEX_AUTH_FILE_PLAN_SORT_ORDER)),
            name.casefold(),
            name,
        )

    def start_quota_auto_refresh_worker(
        self,
        *,
        interval_seconds: float = CODEX_QUOTA_AUTO_REFRESH_INTERVAL_SECONDS,
        file_delay_seconds: float = CODEX_QUOTA_AUTO_REFRESH_FILE_DELAY_SECONDS,
    ) -> None:
        """启动 Codex 认证文件配额后台刷新任务。"""
        if self._quota_auto_refresh_worker is not None and not getattr(
            self._quota_auto_refresh_worker,
            "dead",
            True,
        ):
            return
        try:
            from gevent import spawn
        except Exception as exc:
            self._logger.warning("Codex quota auto refresh worker not started: error=%s", exc)
            return

        self._quota_auto_refresh_worker = spawn(
            self._run_quota_auto_refresh_loop,
            interval_seconds,
            file_delay_seconds,
        )
        self._logger.info(
            "Codex quota auto refresh worker started: interval_seconds=%s file_delay_seconds=%s",
            interval_seconds,
            file_delay_seconds,
        )

    def close(self) -> None:
        """在应用关闭日志和仓储前，停止定时轮询和延迟用量刷新。"""
        worker, self._quota_auto_refresh_worker = self._quota_auto_refresh_worker, None
        if worker is not None:
            worker.kill()
        self._delayed_refreshes.kill()

    def refresh_all_auth_file_quota_snapshots(
        self,
        *,
        file_delay_seconds: float = CODEX_QUOTA_AUTO_REFRESH_FILE_DELAY_SECONDS,
        sleep_func: Callable[[float], None] | None = None,
    ) -> dict[str, Any]:
        """刷新全部可查询认证文件的配额快照。"""
        auth_file_names, skipped = self._list_quota_auto_refresh_auth_file_names()
        return self._refresh_auth_file_quota_snapshots(
            auth_file_names,
            skipped=skipped,
            file_delay_seconds=file_delay_seconds,
            sleep_func=sleep_func,
        )

    def refresh_due_auth_file_quota_snapshots(
        self,
        *,
        file_delay_seconds: float = CODEX_QUOTA_AUTO_REFRESH_FILE_DELAY_SECONDS,
        sleep_func: Callable[[float], None] | None = None,
    ) -> dict[str, Any]:
        """刷新已经到达额度窗口重置时间的认证文件。"""
        auth_file_names, skipped = self._list_quota_auto_refresh_auth_file_names()
        due_auth_file_names = [name for name in auth_file_names if self._is_auth_file_quota_snapshot_refresh_due(name)]
        return self._refresh_auth_file_quota_snapshots(
            due_auth_file_names,
            skipped=skipped,
            file_delay_seconds=file_delay_seconds,
            sleep_func=sleep_func,
        )

    def _refresh_auth_file_quota_snapshots(
        self,
        auth_file_names: list[str],
        *,
        skipped: list[dict[str, str]],
        file_delay_seconds: float,
        sleep_func: Callable[[float], None] | None,
    ) -> dict[str, Any]:
        """按给定认证文件列表刷新配额快照。"""
        refreshed: list[str] = []
        failed: list[dict[str, str]] = []
        delay_seconds = max(float(file_delay_seconds), 0.0)

        for index, name in enumerate(auth_file_names):
            if index > 0 and delay_seconds > 0 and sleep_func is not None:
                sleep_func(delay_seconds)
            try:
                self.get_auth_file_quota(name)
                try:
                    self.get_auth_file_reset_cards(name)
                except Exception as exc:
                    # 配额快照已经成功，重置卡失败时保留上一份卡片快照。
                    self._logger.warning("Codex reset card auto refresh failed: file=%s error=%s", name, exc)
                refreshed.append(name)
            except Exception as exc:
                failed.append({"name": name, "error": str(exc)})
                self._logger.warning("Codex quota auto refresh failed: file=%s error=%s", name, exc)

        return {
            "status": "ok",
            "total": len(auth_file_names) + len(skipped),
            "refreshed": refreshed,
            "failed": failed,
            "skipped": skipped,
        }

    def set_auth_file_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        """设置 Codex OAuth 认证文件是否参与请求调度。"""
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        auth_file = self._resolve_auth_file(name)
        self._set_auth_file_enabled_state(auth_file.name, enabled)
        self._logger.info(
            "Codex OAuth auth file enabled state updated: file=%s enabled=%s",
            auth_file.name,
            enabled,
        )
        return {
            "status": "ok",
            "name": auth_file.name,
            "enabled": enabled,
            "disabled": not enabled,
            "auth_file": self._build_auth_file_entry(auth_file),
        }

    @oauth_file_operation
    def _set_auth_file_enabled_state(self, name: str, enabled: bool) -> None:
        """完整写回启用状态，管理操作保留文件写入失败异常。"""
        state = self._load_auth_file_state()
        current = state["files"].get(name)
        current = dict(current) if isinstance(current, dict) else {}
        current["disabled"] = not enabled
        state["files"][name] = current
        self._write_auth_file_state(state)

    def delete_auth_file(self, name: str) -> dict[str, Any]:
        """把指定 Codex OAuth 认证文件移动到删除归档目录。"""
        auth_file = self._resolve_auth_file(name)
        deleted_name = auth_file.name
        archived_file = move_auth_file_to_deleted(auth_file, self._deleted_dir)
        self._quota_cooldowns.pop(deleted_name, None)
        self._delete_auth_file_state_entry(deleted_name)
        self._clear_last_success_auth_file(deleted_name)
        self._logger.info(
            "Codex OAuth auth file moved to deleted directory: file=%s archived_file=%s",
            deleted_name,
            archived_file.name,
        )
        return {
            "status": "ok",
            "deleted": deleted_name,
            "archived": archived_file.name,
            "archived_path": str(archived_file),
        }

    def export_auth_files(self, names: Any) -> OAuthAuthFileExport:
        """导出选中的 Codex OAuth 认证文件 ZIP。"""
        auth_files = self._resolve_auth_files(names)
        result = build_auth_files_zip(auth_files, "codex")
        self._logger.info("Codex OAuth auth files exported: count=%s", result.count)
        return result

    def import_auth_files(self, sources: list[tuple[str, bytes]]) -> OAuthAuthFileImportResult:
        """导入 Codex OAuth 认证文件，支持 JSON 和导出结构一致的 ZIP。"""
        items, failures = expand_auth_file_import_sources(sources)
        imported_names: list[str] = []
        for item in items:
            try:
                import_name = self._normalize_import_auth_file_name(item.name)
                payload = self._read_import_auth_payload(item.content)
                self._validate_import_auth_payload(payload)
                auth_file = self._auth_dir / import_name
                self._write_json_file(auth_file, payload)
                self._quota_cooldowns.pop(import_name, None)
                self._reset_auth_file_runtime_state(import_name)
                self._clear_last_success_auth_file(import_name)
                imported_names.append(import_name)
            except ValueError as exc:
                failures.append({"name": item.name, "source": item.source, "reason": str(exc)})
            except Exception as exc:
                self._logger.warning("Codex OAuth auth file import failed: file=%s error=%s", item.name, exc)
                failures.append({"name": item.name, "source": item.source, "reason": str(exc)})
        result = OAuthAuthFileImportResult(
            imported=len(imported_names),
            failed=len(failures),
            total=len(imported_names) + len(failures),
            imported_files=tuple(imported_names),
            failed_files=tuple(failures),
        )
        self._logger.info(
            "Codex OAuth auth files imported: imported=%s failed=%s",
            result.imported,
            result.failed,
        )
        return result

    def list_models(self) -> dict[str, Any]:
        """返回当前 Codex OAuth 可用模型目录。"""
        model_ids = self._load_model_ids()
        models = self._build_model_entries(model_ids, DEFAULT_CODEX_MODEL_IDS)
        return {
            "status": "ok",
            "provider": "codex",
            "models": models,
            "total": len(models),
            "built_in_models": list(DEFAULT_CODEX_MODEL_IDS),
            "reference_urls": list(CODEX_MODEL_REFERENCE_URLS),
        }

    @oauth_file_operation
    def add_model(self, model_id: str) -> dict[str, Any]:
        """添加一个本地 Codex 模型 ID。"""
        normalized_model_id = self._normalize_model_id(model_id)
        model_ids = list(self._load_model_ids())
        if normalized_model_id in model_ids:
            return self.list_models()
        model_ids.append(normalized_model_id)
        self._write_model_ids(model_ids)
        return self.list_models()

    @oauth_file_operation
    def delete_model(self, model_id: str) -> dict[str, Any]:
        """删除一个本地 Codex 模型 ID。"""
        normalized_model_id = self._normalize_model_id(model_id)
        model_ids = [
            current_model_id for current_model_id in self._load_model_ids() if current_model_id != normalized_model_id
        ]
        self._write_model_ids(model_ids)
        return self.list_models()

    @oauth_file_operation
    def restore_builtin_models(self) -> dict[str, Any]:
        """把内置 Codex 模型 ID 重新加入本地目录。"""
        model_ids = self._merge_model_ids(self._load_model_ids(), DEFAULT_CODEX_MODEL_IDS)
        self._write_model_ids(model_ids)
        return self.list_models()

    def list_image_models(self) -> dict[str, Any]:
        """返回当前 Codex OAuth 图片模型目录和默认模型。"""
        model_ids = self._load_image_model_ids()
        models = self._build_model_entries(model_ids, DEFAULT_CODEX_IMAGE_MODEL_IDS)
        return {
            "status": "ok",
            "provider": "codex",
            "models": models,
            "total": len(models),
            "default_model": self.get_default_image_model(),
            "built_in_models": list(DEFAULT_CODEX_IMAGE_MODEL_IDS),
            "reference_urls": list(CODEX_MODEL_REFERENCE_URLS),
        }

    @oauth_file_operation
    def add_image_model(self, model_id: str) -> dict[str, Any]:
        """添加一个本地 Codex 图片模型 ID。"""
        normalized_model_id = self._normalize_model_id(model_id)
        model_ids = list(self._load_image_model_ids())
        if normalized_model_id not in model_ids:
            model_ids.append(normalized_model_id)
            self._write_image_model_ids(model_ids)
        if not self.get_default_image_model():
            self.set_default_image_model(normalized_model_id)
        return self.list_image_models()

    @oauth_file_operation
    def delete_image_model(self, model_id: str) -> dict[str, Any]:
        """删除一个本地 Codex 图片模型 ID。"""
        normalized_model_id = self._normalize_model_id(model_id)
        model_ids = [
            current_model_id
            for current_model_id in self._load_image_model_ids()
            if current_model_id != normalized_model_id
        ]
        self._write_image_model_ids(model_ids)
        self._ensure_default_image_model(model_ids)
        return self.list_image_models()

    @oauth_file_operation
    def restore_builtin_image_models(self) -> dict[str, Any]:
        """把内置 Codex 图片模型 ID 重新加入本地目录。"""
        model_ids = self._merge_model_ids(self._load_image_model_ids(), DEFAULT_CODEX_IMAGE_MODEL_IDS)
        self._write_image_model_ids(model_ids)
        self._ensure_default_image_model(model_ids)
        return self.list_image_models()

    @oauth_file_operation
    def set_default_image_model(self, model_id: str) -> dict[str, Any]:
        """设置 Codex 图片生成默认模型。"""
        normalized_model_id = self._normalize_model_id(model_id)
        if normalized_model_id not in set(self._load_image_model_ids()):
            raise ValueError("Image model ID is not in the Codex image model catalog")
        self._write_image_settings({"default_model": normalized_model_id})
        return self.list_image_models()

    def list_model_names(self) -> tuple[str, ...]:
        """返回当前认证文件实际可用的 Codex 模型名。"""
        if not self._iter_auth_file_paths():
            return ()
        return tuple(sorted(dict.fromkeys(self._load_model_ids())))

    def list_image_model_names(self) -> tuple[str, ...]:
        """返回当前认证文件实际可用的 Codex 图片模型名。"""
        if not self._iter_auth_file_paths():
            return ()
        return tuple(sorted(dict.fromkeys(self._load_image_model_ids())))

    def has_model(self, model_name: str) -> bool:
        """判断模型名是否属于当前 Codex OAuth 可代理模型。"""
        normalized_model = str(model_name or "").strip()
        return bool(normalized_model) and normalized_model in set(self.list_model_names())

    def has_image_model(self, model_name: str) -> bool:
        """判断模型名是否属于当前 Codex OAuth 图片模型目录。"""
        normalized_model = str(model_name or "").strip()
        return bool(normalized_model) and normalized_model in set(self._load_image_model_ids())

    def get_default_image_model(self) -> str:
        """返回 Codex 图片生成默认模型。"""
        model_ids = self._load_image_model_ids()
        if not model_ids:
            return ""
        settings = self._load_image_settings()
        configured_default = str(settings.get("default_model") or settings.get("default_image_model") or "").strip()
        if configured_default in set(model_ids):
            return configured_default
        if DEFAULT_CODEX_IMAGE_MODEL_ID in set(model_ids):
            return DEFAULT_CODEX_IMAGE_MODEL_ID
        return model_ids[0]

    def iter_image_auth_candidates(self) -> list[CodexAuthCandidate]:
        """独立 Images 端点复用账号调度，不依赖文本模型目录。"""
        return self._available_auth_candidates(images_only=True)

    def iter_auth_candidates_for_model(self, model_name: str) -> list[CodexAuthCandidate]:
        """按填满一个账号再使用下一个账号的策略返回认证候选。"""
        normalized_model = str(model_name or "").strip()
        if not normalized_model:
            return []

        if normalized_model not in set(self._load_model_ids()):
            return []

        return self._available_auth_candidates()

    def _available_auth_candidates(self, *, images_only: bool = False) -> list[CodexAuthCandidate]:
        candidates: list[CodexAuthCandidate] = []
        self._purge_quota_cooldowns()
        state = self._load_auth_file_state()
        state_files = state.get("files")
        for path in self._iter_auth_file_paths():
            file_state = {}
            if isinstance(state_files, dict) and isinstance(state_files.get(path.name), dict):
                file_state = state_files[path.name]
            if not self._is_auth_file_enabled(file_state):
                continue
            if self._is_auth_failure_state(file_state):
                continue
            self._sync_quota_cooldown_from_state(path.name, file_state)
            if self._is_quota_cooling_down(path.name):
                continue
            candidate = self._build_auth_candidate(path, images_only=images_only)
            if candidate is None or (images_only and candidate.plan_type == "free"):
                continue
            candidates.append(candidate)
        return self._prioritize_last_success_candidate(candidates, state)

    def prepare_auth_candidate_for_use(self, candidate: CodexAuthCandidate) -> CodexAuthCandidate | None:
        """仅对实际使用的候选提前续期，并在进入粘滞使用段时建立统计基线。"""
        if candidate.payload.get("refresh_token") and self._proactive_refresh_reason(candidate.payload):
            try:
                payload = self._refresh_auth_file(candidate.path)
                candidate = self._candidate_from_payload(candidate.path, payload)
            except (ValueError, OSError, requests.RequestException) as exc:
                # 提前刷新失败时，尚未过期的凭据仍可完成请求。
                self._logger.warning(
                    "Codex proactive token refresh failed: file=%s error=%s", candidate.name, type(exc).__name__
                )
                if self._is_auth_payload_expired(candidate.payload):
                    return None
        if self._log_repository is None:
            return candidate
        with self._candidate_state_lock:
            if self._active_auth_file_name == candidate.name:
                return None if self._is_quota_cooling_down(candidate.name) else candidate
            prepare_lock = self._candidate_prepare_locks.setdefault(candidate.name, CooperativeLock())

        # 单账号等待不持有共享状态锁；配额刷新可以独立标记额度耗尽。
        with prepare_lock:
            with self._candidate_state_lock:
                if self._active_auth_file_name == candidate.name:
                    return None if self._is_quota_cooling_down(candidate.name) else candidate
                self._usage_refresh_next_at.pop(candidate.name, None)

            quota: dict[str, Any] | None = None
            accounting_start_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            try:
                quota = self._get_auth_file_quota(
                    candidate.name,
                    record_auth_failure=False,
                    wait_for_refresh=True,
                )
            except Exception as exc:
                self._logger.warning(
                    "Codex quota refresh before first auth file use failed: file=%s error=%s",
                    candidate.name,
                    exc,
                )
            if quota is not None:
                self._ensure_auth_file_usage_tracking(
                    candidate.name,
                    self._get_candidate_usage_account_id(candidate),
                    quota,
                    accounting_start_at=accounting_start_at,
                )
            with self._candidate_state_lock:
                if self._is_quota_cooling_down(candidate.name) or (
                    quota is not None and self._has_exhausted_codex_quota(quota)
                ):
                    return None
                self._active_auth_file_name = candidate.name
                return candidate

    def mark_auth_file_quota_exhausted(
        self,
        name: str,
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        """把认证文件标记为临时配额耗尽，后续请求优先尝试其他账号。"""
        normalized_name = Path(str(name or "").strip()).name
        if not normalized_name:
            return
        with self._candidate_state_lock:
            if self._active_auth_file_name == normalized_name:
                self._active_auth_file_name = None
            self._usage_refresh_next_at.pop(normalized_name, None)
            cooldown_seconds = retry_after_seconds if retry_after_seconds is not None else 60.0
            cooldown_until = max(
                self._quota_cooldowns.get(normalized_name, 0.0), time.time() + max(float(cooldown_seconds), 1.0)
            )
            self._quota_cooldowns[normalized_name] = cooldown_until
            self._quota_versions[normalized_name] = self._quota_versions.get(normalized_name, 0) + 1
        self._update_auth_file_state(
            normalized_name,
            {"quota_cooldown_until": self._format_timestamp(cooldown_until)},
        )

    def get_quota_retry_after_seconds(self) -> int | None:
        """返回全部额度禁用账号中最早的自动恢复等待秒数。"""
        self._restore_quota_cooldowns_from_state()
        self._purge_quota_cooldowns()
        if not self._quota_cooldowns:
            return None
        now = time.time()
        retry_after = min(self._quota_cooldowns.values()) - now
        return max(math.ceil(retry_after), 1)

    def reset_auth_file_quota_state(self, name: str) -> dict[str, Any]:
        """清除认证文件的本地配额快照和额度冷却状态。"""
        auth_file = self._resolve_auth_file(name)
        state = self._reset_auth_file_quota_snapshot(auth_file.name)
        with self._candidate_state_lock:
            self._quota_cooldowns.pop(auth_file.name, None)
            self._quota_versions[auth_file.name] = self._quota_versions.get(auth_file.name, 0) + 1
        return {
            "status": "ok",
            "name": auth_file.name,
            "reset_at": self._now_iso(),
            "auth_file": self._build_auth_file_entry(auth_file, state),
        }

    @oauth_file_operation
    def _reset_auth_file_quota_snapshot(self, name: str) -> dict[str, Any]:
        """在一个文件事务中清除指定账号的配额快照。"""
        state = self._load_auth_file_state()
        files = state.setdefault("files", {})
        if not isinstance(files, dict):
            files = {}
            state["files"] = files
        file_state = files.get(name)
        if not isinstance(file_state, dict):
            file_state = {}
        for field in ("quota", "quota_error", "quota_refreshed_at", "quota_cooldown_until"):
            file_state.pop(field, None)
        if self._is_quota_failure_state(file_state):
            file_state.update(
                {
                    "usage_status": "unknown",
                    "usage_status_message": "",
                    "usage_status_code": None,
                    "usage_error_type": "",
                    "usage_retry_after_seconds": None,
                    "usage_status_updated_at": self._now_iso(),
                }
            )
        if file_state:
            files[name] = file_state
        else:
            files.pop(name, None)
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Codex quota state reset write failed: file=%s error=%s", name, exc)
        return state

    def record_auth_file_success(self, name: str) -> None:
        """记录认证文件最近一次 Codex 模型代理成功，并按需更新过期配额快照。"""
        normalized_name = self._normalize_auth_file_name(name)
        if not normalized_name:
            return
        self._update_auth_file_state(
            normalized_name,
            {
                "usage_status": "success",
                "usage_status_message": "success",
                "usage_status_code": 200,
                "usage_error_type": "",
                "usage_retry_after_seconds": None,
                "usage_status_updated_at": self._now_iso(),
            },
        )
        self._remember_last_success_auth_file(normalized_name)
        self._refresh_auth_file_quota_snapshot_if_due(normalized_name)
        self._schedule_active_auth_file_usage_refresh(normalized_name)

    def _schedule_active_auth_file_usage_refresh(self, name: str) -> None:
        """活跃认证文件产生成功请求后，限频刷新配额用量终点。"""
        if self._log_repository is None:
            return
        with self._candidate_state_lock:
            if self._active_auth_file_name != name:
                return
            now = time.monotonic()
            if now < self._usage_refresh_next_at.get(name, 0.0):
                return
            self._usage_refresh_next_at[name] = now + CODEX_USAGE_ACTIVE_REFRESH_INTERVAL_SECONDS
        try:
            from gevent import spawn_later

            task = spawn_later(
                CODEX_USAGE_ACTIVE_REFRESH_DELAY_SECONDS,
                self.refresh_auth_file_quota_snapshot,
                name,
            )
            self._delayed_refreshes.add(task)
        except Exception as exc:
            with self._candidate_state_lock:
                self._usage_refresh_next_at.pop(name, None)
            self._logger.warning("Codex active auth usage refresh not scheduled: file=%s error=%s", name, exc)

    def record_auth_file_failure(
        self,
        name: str,
        message: str,
        *,
        status_code: int | None = None,
        error_type: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        """记录认证文件最近一次 Codex 模型代理失败。"""
        normalized_name = self._normalize_auth_file_name(name)
        if not normalized_name:
            return
        self._update_auth_file_state(
            normalized_name,
            {
                "usage_status": "error",
                "usage_status_message": self._truncate_state_text(message),
                "usage_status_code": status_code,
                "usage_error_type": str(error_type or "").strip(),
                "usage_retry_after_seconds": retry_after_seconds,
                "usage_status_updated_at": self._now_iso(),
            },
        )

    def refresh_auth_candidate(self, name: str, *, failed_access_token: str | None = None) -> CodexAuthCandidate:
        """刷新指定认证文件，或复用其他请求已更新的 access token。"""
        auth_file = self._resolve_auth_file(name)
        if failed_access_token is None:
            payload = self._read_auth_file(auth_file)
            failed_access_token = str(payload.get("access_token") or "")
        refreshed_payload = self._refresh_auth_file(
            auth_file,
            failed_access_token=failed_access_token,
        )
        return self._candidate_from_payload(auth_file, refreshed_payload)

    def get_auth_file_quota(self, name: str) -> dict[str, Any]:
        """查询指定认证文件的 Codex 使用配额。"""
        return self._get_auth_file_quota(name, record_auth_failure=True)

    def get_auth_file_reset_cards(self, name: str) -> dict[str, Any]:
        """查询指定认证文件当前可选择的额度重置卡明细。"""
        auth_file = self._resolve_auth_file(name)
        payload = self._read_auth_file(auth_file)
        state = self._load_auth_file_state()
        state_files = state.get("files")
        file_state = state_files.get(auth_file.name) if isinstance(state_files, dict) else None
        if not str(payload.get("access_token") or "").strip() or (
            isinstance(file_state, dict) and self._is_auth_failure_state(file_state)
        ):
            raise CodexOAuthAuthenticationError("Codex auth file authentication failed; reset cards unavailable")
        response = self._request_auth_file_reset_cards(payload)
        if response.status_code >= 400:
            if self._is_auth_error_response(response):
                self.record_auth_file_failure(
                    auth_file.name,
                    self._response_error_text(response),
                    status_code=response.status_code,
                    error_type="authentication_error",
                )
                raise CodexOAuthAuthenticationError(
                    f"Codex auth file authentication failed; reset cards unavailable: {self._response_error_text(response)}"
                )
            raise ValueError(f"Codex reset-credit request returned {response.status_code}: {response.text}")

        reset_credit_payload = response.json()
        if not isinstance(reset_credit_payload, dict):
            raise ValueError("Codex reset-credit response must be a JSON object")

        reset_cards = self._build_rate_limit_reset_cards(reset_credit_payload)
        available_count = self._parse_non_negative_int(
            reset_credit_payload.get("available_count") or reset_credit_payload.get("availableCount")
        )
        refreshed_at = self._now_iso()
        self._store_auth_file_reset_cards(
            auth_file.name,
            reset_cards,
            refreshed_at=refreshed_at,
        )
        self._clear_auth_file_auth_failure(auth_file.name)
        return {
            "status": "ok",
            "name": auth_file.name,
            "refreshed_at": refreshed_at,
            "available_count": available_count,
            "listed_count": len(reset_cards),
            "reset_cards": reset_cards,
        }

    def consume_auth_file_reset_card(
        self,
        name: str,
        credit_id: str,
        redeem_request_id: str = "",
    ) -> dict[str, Any]:
        """消费指定额度重置卡，并在成功后刷新该认证文件的额度快照。"""
        auth_file = self._resolve_auth_file(name)
        normalized_credit_id = str(credit_id or "").strip()
        if not normalized_credit_id:
            raise ValueError("Reset credit id must not be empty")
        if len(normalized_credit_id) > 1000:
            raise ValueError("Reset credit id is too long")

        normalized_request_id = str(redeem_request_id or "").strip() or secrets.token_urlsafe(24)
        if len(normalized_request_id) > 200:
            raise ValueError("Reset credit request id is too long")

        payload = self._read_auth_file(auth_file)
        state = self._load_auth_file_state()
        state_files = state.get("files")
        file_state = state_files.get(auth_file.name) if isinstance(state_files, dict) else None
        if not str(payload.get("access_token") or "").strip() or (
            isinstance(file_state, dict) and self._is_auth_failure_state(file_state)
        ):
            raise CodexOAuthAuthenticationError("Codex auth file authentication failed; reset card unavailable")
        response = self._request_consume_auth_file_reset_card(
            payload,
            credit_id=normalized_credit_id,
            redeem_request_id=normalized_request_id,
        )
        if response.status_code >= 400:
            if self._is_auth_error_response(response):
                self.record_auth_file_failure(
                    auth_file.name,
                    self._response_error_text(response),
                    status_code=response.status_code,
                    error_type="authentication_error",
                )
                raise CodexOAuthAuthenticationError(
                    f"Codex auth file authentication failed; reset card unavailable: {self._response_error_text(response)}"
                )
            raise ValueError(f"Codex reset-credit consume returned {response.status_code}: {response.text}")

        consume_payload = response.json()
        if not isinstance(consume_payload, dict):
            raise ValueError("Codex reset-credit consume response must be a JSON object")
        outcome = self._normalize_text(consume_payload.get("code") or consume_payload.get("outcome")).lower()
        if outcome not in {"reset", "nothing_to_reset", "no_credit", "already_redeemed"}:
            raise ValueError("Codex reset-credit consume response contains an unknown outcome")

        result: dict[str, Any] = {
            "status": "ok",
            "name": auth_file.name,
            "credit_id": normalized_credit_id,
            "redeem_request_id": normalized_request_id,
            "outcome": outcome,
            "windows_reset": self._parse_non_negative_int(
                consume_payload.get("windows_reset") or consume_payload.get("windowsReset")
            ),
            "quota": None,
            "quota_error": "",
            "reset_cards": None,
            "reset_cards_refreshed_at": "",
            "reset_cards_error": "",
        }
        if outcome not in {"reset", "already_redeemed"}:
            if outcome == "no_credit":
                result["reset_cards"] = self._remove_auth_file_reset_card_from_snapshot(
                    auth_file.name,
                    normalized_credit_id,
                )
            return result

        self.reset_auth_file_quota_state(auth_file.name)
        try:
            result["quota"] = self._get_auth_file_quota(auth_file.name, record_auth_failure=True)
        except Exception as exc:
            result["quota_error"] = str(exc)
        try:
            reset_cards_result = self.get_auth_file_reset_cards(auth_file.name)
            result["reset_cards"] = reset_cards_result.get("reset_cards", [])
            result["reset_cards_refreshed_at"] = str(reset_cards_result.get("refreshed_at") or "")
        except Exception as exc:
            result["reset_cards"] = self._remove_auth_file_reset_card_from_snapshot(
                auth_file.name,
                normalized_credit_id,
            )
            result["reset_cards_error"] = str(exc)
        return result

    def refresh_auth_file_quota_snapshot(self, name: str) -> dict[str, Any] | None:
        """刷新认证文件配额快照，供数据面额度错误后更新前端展示。"""
        normalized_name = self._normalize_auth_file_name(name)
        if not normalized_name:
            return None
        try:
            return self._get_auth_file_quota(normalized_name, record_auth_failure=False)
        except Exception as exc:
            self._logger.warning("Codex quota snapshot refresh failed: file=%s error=%s", normalized_name, exc)
            return None

    def _get_auth_file_quota(
        self,
        name: str,
        *,
        record_auth_failure: bool,
        wait_for_refresh: bool = False,
    ) -> dict[str, Any]:
        """查询认证文件配额，并按调用场景决定是否写入认证失败状态。"""
        auth_file = self._resolve_auth_file(name)
        quota_lock = self._get_quota_refresh_lock(auth_file.name)
        if not quota_lock.acquire(blocking=wait_for_refresh):
            return self._build_skipped_quota_refresh_result(auth_file.name)
        try:
            quota_version = self._quota_versions.get(auth_file.name, 0)
            payload = self._read_auth_file(auth_file)
            response = self._request_auth_file_quota(payload)
            if response.status_code >= 400:
                if record_auth_failure and self._is_auth_error_response(response):
                    self.record_auth_file_failure(
                        auth_file.name,
                        self._response_error_text(response),
                        status_code=response.status_code,
                        error_type="authentication_error",
                    )
                    raise CodexOAuthAuthenticationError(
                        f"Codex auth file authentication failed; quota unavailable: {self._response_error_text(response)}"
                    )
                raise ValueError(f"Codex quota request returned {response.status_code}: {response.text}")
            usage_payload = response.json()
            if not isinstance(usage_payload, dict):
                raise ValueError("Codex quota response must be a JSON object")

            result = {
                "status": "ok",
                "refreshed": False,
                "refreshed_at": self._now_iso(),
                "plan_type": self._normalize_text(
                    usage_payload.get("plan_type")
                    or usage_payload.get("planType")
                    or payload.get("plan_type")
                    or self._extract_plan_type_from_payload(payload)
                ),
                "windows": self._build_quota_windows(usage_payload),
                "raw": usage_payload,
            }
            self._store_auth_file_quota(auth_file.name, result)
            quota_recovered = self._sync_quota_cooldown_from_quota(
                auth_file.name, result, expected_version=quota_version
            )
            self._clear_auth_file_auth_failure(auth_file.name)
        except Exception as exc:
            self._store_auth_file_quota_error(auth_file.name, str(exc))
            raise
        finally:
            quota_lock.release()
        if quota_recovered:
            self._notify_quota_recovered(auth_file.name, result)
        return self._attach_auth_file_usage(result, auth_file.name)

    def _refresh_auth_file_quota_snapshot_if_due(self, name: str) -> None:
        """在本地配额窗口已到重置时间时，最佳努力刷新前端展示快照。"""
        if not self._is_auth_file_quota_snapshot_refresh_due(name):
            return
        self.refresh_auth_file_quota_snapshot(name)

    def _run_quota_auto_refresh_loop(
        self,
        interval_seconds: float,
        file_delay_seconds: float,
    ) -> None:
        """按固定间隔与额度窗口重置时间刷新 Codex 认证文件配额。"""
        from gevent import sleep

        normalized_interval_seconds = max(float(interval_seconds), 1.0)
        normalized_file_delay_seconds = max(float(file_delay_seconds), 0.0)
        next_periodic_refresh_at = time.monotonic() + normalized_interval_seconds
        while True:
            periodic_delay_seconds = max(next_periodic_refresh_at - time.monotonic(), 0.0)
            reset_delay_seconds = self._seconds_until_next_quota_snapshot_refresh(periodic_delay_seconds)
            sleep(max(min(periodic_delay_seconds, reset_delay_seconds), 1.0))
            try:
                now = time.monotonic()
                if now >= next_periodic_refresh_at:
                    trigger = "interval"
                    result = self.refresh_all_auth_file_quota_snapshots(
                        file_delay_seconds=normalized_file_delay_seconds,
                        sleep_func=sleep,
                    )
                    next_periodic_refresh_at = time.monotonic() + normalized_interval_seconds
                else:
                    trigger = "quota_reset"
                    result = self.refresh_due_auth_file_quota_snapshots(
                        file_delay_seconds=normalized_file_delay_seconds,
                        sleep_func=sleep,
                    )
                self._logger.info(
                    "Codex quota auto refresh finished: trigger=%s refreshed=%s failed=%s skipped=%s",
                    trigger,
                    len(result["refreshed"]),
                    len(result["failed"]),
                    len(result["skipped"]),
                )
            except Exception as exc:
                self._logger.warning("Codex quota auto refresh loop failed: error=%s", exc)

    def _list_quota_auto_refresh_auth_file_names(self) -> tuple[list[str], list[dict[str, str]]]:
        """列出后台配额刷新可查询的认证文件名。"""
        auth_file_names: list[str] = []
        skipped: list[dict[str, str]] = []
        state = self._load_auth_file_state()
        state_files = state.get("files")
        for path in self._iter_auth_file_paths():
            try:
                payload = self._read_auth_file(path)
            except Exception as exc:
                skipped.append({"name": path.name, "reason": f"invalid_auth_file: {exc}"})
                continue

            file_state = {}
            if isinstance(state_files, dict) and isinstance(state_files.get(path.name), dict):
                file_state = state_files[path.name]

            skip_reason = self._quota_auto_refresh_skip_reason(payload, file_state)
            if skip_reason:
                skipped.append({"name": path.name, "reason": skip_reason})
                continue
            auth_file_names.append(path.name)
        return auth_file_names, skipped

    def _quota_auto_refresh_skip_reason(self, payload: dict[str, Any], file_state: dict[str, Any]) -> str:
        """返回后台配额刷新跳过原因；空字符串表示可以查询。"""
        auth_type = str(payload.get("type") or "codex").strip()
        if auth_type and auth_type != "codex":
            return "invalid_auth_type"
        if not str(payload.get("access_token") or "").strip():
            return "missing_access_token"
        if self._is_auth_failure_state(file_state):
            return "auth_failed"
        return ""

    def _get_quota_refresh_lock(self, name: str) -> CooperativeLock:
        """返回单个认证文件的配额刷新锁。"""
        with self._candidate_state_lock:
            return self._quota_refresh_locks.setdefault(name, CooperativeLock())

    def _build_skipped_quota_refresh_result(self, name: str) -> dict[str, Any]:
        """构造重复配额刷新被跳过时的兼容响应。"""
        state = self._load_auth_file_state()
        files = state.get("files")
        file_state = files.get(name) if isinstance(files, dict) else None
        if not isinstance(file_state, dict):
            file_state = {}
        raw_quota = file_state.get("quota")
        quota = cast(dict[str, Any], raw_quota) if isinstance(raw_quota, dict) else {}
        result: dict[str, Any] = dict(quota)
        result.update(
            {
                "status": "ok",
                "skipped": True,
                "reason": "quota_refresh_in_progress",
                "message": "Quota refresh already in progress",
                "refreshed_at": result.get("refreshed_at") or str(file_state.get("quota_refreshed_at") or ""),
            }
        )
        result.setdefault("windows", [])
        return result

    def _request_auth_file_quota(self, payload: dict[str, Any]) -> requests.Response:
        return self._request_with_proxy_warning_retry(
            "GET",
            CODEX_USAGE_URL,
            headers=self._build_codex_account_headers(payload),
            timeout=20,
            proxy_url_override=str(payload.get("proxy_url") or "").strip() or None,
        )

    def _request_auth_file_reset_cards(self, payload: dict[str, Any]) -> requests.Response:
        """读取账号的额度重置卡明细。"""
        return self._request_with_proxy_warning_retry(
            "GET",
            CODEX_RESET_CREDITS_URL,
            headers=self._build_codex_account_headers(payload),
            timeout=20,
            proxy_url_override=str(payload.get("proxy_url") or "").strip() or None,
        )

    def _request_consume_auth_file_reset_card(
        self,
        payload: dict[str, Any],
        *,
        credit_id: str,
        redeem_request_id: str,
    ) -> requests.Response:
        """消费账号的一张额度重置卡。"""
        return self._request_with_proxy_warning_retry(
            "POST",
            CODEX_RESET_CREDIT_CONSUME_URL,
            headers=self._build_codex_account_headers(payload),
            json={
                "redeem_request_id": redeem_request_id,
                "credit_id": credit_id,
            },
            timeout=20,
            proxy_url_override=str(payload.get("proxy_url") or "").strip() or None,
        )

    def _build_codex_account_headers(self, payload: dict[str, Any]) -> dict[str, str]:
        """构造 Codex 账号控制接口共用的认证请求头。"""
        access_token = str(payload.get("access_token") or "").strip()
        if not access_token:
            raise ValueError("Auth file does not contain access_token")
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "User-Agent": CODEX_QUOTA_USER_AGENT,
            "Originator": CODEX_ORIGINATOR,
        }
        account_id = self._resolve_chatgpt_account_id(payload)
        if account_id:
            headers["Chatgpt-Account-Id"] = account_id
        return headers

    @oauth_file_operation
    def _iter_auth_file_paths(self) -> list[Path]:
        if not self._auth_dir.exists():
            return []
        reserved_names = self._reserved_auth_config_file_names()
        paths = [path for path in self._auth_dir.glob("*.json") if path.name not in reserved_names and path.is_file()]
        return sorted(paths, key=lambda item: item.stat().st_mtime, reverse=True)

    @oauth_file_operation
    def _load_model_ids(self) -> list[str]:
        if not self._models_file.exists():
            return list(DEFAULT_CODEX_MODEL_IDS)
        try:
            with self._models_file.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except Exception as exc:
            self._logger.warning("Codex models file ignored: error=%s", exc)
            return list(DEFAULT_CODEX_MODEL_IDS)
        return self._normalize_model_ids(payload)

    @oauth_file_operation
    def _write_model_ids(self, model_ids: list[str]) -> None:
        self._write_json_file(self._models_file, self._normalize_model_ids(model_ids))

    @staticmethod
    def _build_model_entries(
        model_ids: list[str],
        built_in_model_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        built_in_set = set(built_in_model_ids)
        entries: list[dict[str, Any]] = []
        for model_id in model_ids:
            entry: dict[str, Any] = {"id": model_id}
            if model_id in built_in_set:
                entry["built_in"] = True
            entries.append(entry)
        return entries

    @oauth_file_operation
    def _load_image_model_ids(self) -> list[str]:
        if not self._image_models_file.exists():
            return list(DEFAULT_CODEX_IMAGE_MODEL_IDS)
        try:
            with self._image_models_file.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except Exception as exc:
            self._logger.warning("Codex image models file ignored: error=%s", exc)
            return list(DEFAULT_CODEX_IMAGE_MODEL_IDS)
        return self._normalize_model_ids(payload)

    @oauth_file_operation
    def _write_image_model_ids(self, model_ids: list[str]) -> None:
        self._write_json_file(self._image_models_file, self._normalize_model_ids(model_ids))

    @oauth_file_operation
    def _load_image_settings(self) -> dict[str, Any]:
        if not self._image_settings_file.exists():
            return {}
        try:
            payload = self._read_auth_file(self._image_settings_file)
        except Exception as exc:
            self._logger.warning("Codex image settings file ignored: error=%s", exc)
            return {}
        return payload

    @oauth_file_operation
    def _write_image_settings(self, payload: dict[str, Any]) -> None:
        self._write_json_file(self._image_settings_file, dict(payload))

    @oauth_file_operation
    def _ensure_default_image_model(self, model_ids: list[str]) -> None:
        settings = self._load_image_settings()
        configured_default = str(settings.get("default_model") or settings.get("default_image_model") or "").strip()
        if configured_default and configured_default in set(model_ids):
            return
        next_default = ""
        if DEFAULT_CODEX_IMAGE_MODEL_ID in set(model_ids):
            next_default = DEFAULT_CODEX_IMAGE_MODEL_ID
        elif model_ids:
            next_default = model_ids[0]
        self._write_image_settings({"default_model": next_default})

    @classmethod
    def _merge_model_ids(cls, model_ids: list[str], built_in_model_ids: tuple[str, ...]) -> list[str]:
        merged = cls._normalize_model_ids(model_ids)
        seen_ids = set(merged)
        for model_id in built_in_model_ids:
            normalized_model_id = cls._normalize_model_id(model_id)
            if normalized_model_id in seen_ids:
                continue
            seen_ids.add(normalized_model_id)
            merged.append(normalized_model_id)
        return merged

    def _reserved_auth_config_file_names(self) -> set[str]:
        return {
            self._models_file.name,
            self._image_models_file.name,
            self._image_settings_file.name,
        }

    @oauth_file_operation
    def _load_auth_file_state(self) -> dict[str, Any]:
        if not self._state_file.exists():
            return {"files": {}}
        try:
            payload = self._read_auth_file(self._state_file)
        except Exception as exc:
            self._logger.warning("Codex auth file state ignored: error=%s", exc)
            return {"files": {}}
        files = payload.get("files")
        if not isinstance(files, dict):
            payload["files"] = {}
        return payload

    @oauth_file_operation
    def _write_auth_file_state(self, payload: dict[str, Any]) -> None:
        next_payload = dict(payload)
        next_payload["updated_at"] = self._now_iso()
        self._write_json_file(self._state_file, next_payload)

    @oauth_file_operation
    def _update_auth_file_state(self, name: str, patch: dict[str, Any]) -> None:
        state = self._load_auth_file_state()
        files = state.setdefault("files", {})
        if not isinstance(files, dict):
            files = {}
            state["files"] = files
        current = files.get(name)
        if not isinstance(current, dict):
            current = {}
        current.update(patch)
        files[name] = current
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Codex auth file state write failed: file=%s error=%s", name, exc)

    @oauth_file_operation
    def _remember_last_success_auth_file(self, name: str) -> None:
        """记录最近一次真实请求成功的认证文件，用于后续候选优先级。"""
        state = self._load_auth_file_state()
        state["last_success_auth_file"] = name
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Codex last success auth file write failed: file=%s error=%s", name, exc)

    @oauth_file_operation
    def _clear_last_success_auth_file(self, name: str) -> None:
        """删除认证文件时清理最近成功指针。"""
        state = self._load_auth_file_state()
        if self._get_last_success_auth_file(state) != name:
            return
        state.pop("last_success_auth_file", None)
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Codex last success auth file clear failed: file=%s error=%s", name, exc)

    @staticmethod
    def _get_last_success_auth_file(state: dict[str, Any]) -> str:
        value = str(state.get("last_success_auth_file") or "").strip()
        if not value or Path(value).name != value:
            return ""
        return value

    def _prioritize_last_success_candidate(
        self,
        candidates: list[CodexAuthCandidate],
        state: dict[str, Any],
    ) -> list[CodexAuthCandidate]:
        """把最近成功的认证文件放到候选列表首位，其余顺序保持不变。"""
        last_success_name = self._get_last_success_auth_file(state)
        if not last_success_name:
            return candidates
        return sorted(candidates, key=lambda candidate: 0 if candidate.name == last_success_name else 1)

    def _store_auth_file_quota(self, name: str, quota: dict[str, Any]) -> None:
        refreshed_at = str(quota.get("refreshed_at") or self._now_iso())
        self._update_auth_file_state(
            name,
            {
                "quota": quota,
                "quota_error": "",
                "quota_refreshed_at": refreshed_at,
            },
        )
        self._update_auth_file_usage_tracking(name, quota)

    @oauth_file_operation
    def _ensure_auth_file_usage_tracking(
        self,
        name: str,
        account_id: str,
        quota: dict[str, Any],
        *,
        accounting_start_at: datetime | None = None,
    ) -> None:
        """在认证文件第一次真实参与调度时建立最长配额窗口统计基线。"""
        window = self._find_codex_usage_window(quota)
        if window is None:
            return
        state = self._load_auth_file_state()
        files = state.setdefault("files", {})
        if not isinstance(files, dict):
            files = {}
            state["files"] = files
        file_state = files.get(name)
        if not isinstance(file_state, dict):
            file_state = {}
            files[name] = file_state
        tracking = file_state.get("usage_tracking")
        if isinstance(tracking, dict) and tracking.get("account_id") == account_id:
            return

        observed_at = self._parse_epoch_or_datetime(quota.get("refreshed_at")) or datetime.now(timezone.utc)
        baseline_start_at = accounting_start_at or observed_at - timedelta(seconds=1)
        file_state["usage_tracking"] = {
            "account_id": account_id,
            "current": self._build_usage_window_state(
                window,
                baseline_used_percent=self._parse_float(window.get("used_percent")),
                accounting_start_at=baseline_start_at,
                observed_at=observed_at,
            ),
            "previous": None,
        }
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Codex auth usage baseline write failed: file=%s error=%s", name, exc)

    @oauth_file_operation
    def _update_auth_file_usage_tracking(self, name: str, quota: dict[str, Any]) -> None:
        """使用最新额度快照更新统计窗口，并识别提前或按期重置。"""
        window = self._find_codex_usage_window(quota)
        if window is None:
            return
        state = self._load_auth_file_state()
        files = state.get("files")
        file_state = files.get(name) if isinstance(files, dict) else None
        if not isinstance(file_state, dict):
            return
        tracking = file_state.get("usage_tracking")
        if not isinstance(tracking, dict):
            return
        current = tracking.get("current")
        if not isinstance(current, dict):
            return

        observed_at = self._parse_epoch_or_datetime(quota.get("refreshed_at")) or datetime.now(timezone.utc)
        latest_used_percent = self._parse_float(current.get("latest_used_percent"))
        current_used_percent = self._parse_float(window.get("used_percent"))
        previous_reset_at = self._parse_epoch_or_datetime(current.get("reset_at"))
        current_reset_at = self._parse_epoch_or_datetime(window.get("reset_at"))
        reset_at_moved = bool(
            previous_reset_at is not None
            and current_reset_at is not None
            and current_reset_at > previous_reset_at + timedelta(seconds=60)
        )
        usage_dropped = bool(
            latest_used_percent is not None
            and current_used_percent is not None
            and latest_used_percent - current_used_percent >= CODEX_USAGE_RESET_DROP_PERCENT
        )
        window_pending = bool(
            latest_used_percent == 0.0
            and self._parse_float(current.get("baseline_used_percent")) == 0.0
            and previous_reset_at is not None
            and observed_at < previous_reset_at
        )
        if (reset_at_moved and not window_pending) or usage_dropped:
            new_window_start = self._resolve_usage_window_start(window, observed_at)
            previous_observed_at = self._parse_epoch_or_datetime(current.get("observed_at"))
            if previous_observed_at is not None and new_window_start <= previous_observed_at:
                new_window_start = observed_at
            previous = dict(current)
            previous["end_at"] = self._format_datetime(new_window_start)
            tracking["previous"] = previous
            tracking["current"] = self._build_usage_window_state(
                window,
                baseline_used_percent=0.0,
                accounting_start_at=new_window_start,
                observed_at=observed_at,
            )
        else:
            # 零用量窗口在首次请求前可能持续后移，保留上期与已记录的首批请求。
            if reset_at_moved and window_pending:
                current["window_start_at"] = self._format_datetime(
                    self._resolve_usage_window_start(window, observed_at)
                )
            current["latest_used_percent"] = current_used_percent
            current["observed_at"] = self._format_datetime(observed_at)
            if current_reset_at is not None:
                current["reset_at"] = self._format_datetime(current_reset_at)
            window_seconds = self._parse_float(window.get("limit_window_seconds"))
            if window_seconds is not None:
                current["limit_window_seconds"] = int(round(window_seconds))
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Codex auth usage window write failed: file=%s error=%s", name, exc)

    def _attach_auth_file_usage(
        self,
        payload: dict[str, Any],
        name: str,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """把当前与上一配额窗口的本地请求聚合附加到返回对象。"""
        result = dict(payload)
        result["current_usage"] = {
            "request_count": 0,
            "total_tokens": 0,
            "usage_status": "known",
            "estimated_cost_usd": 0.0,
            "estimated_full_cost_usd": None,
            "consumed_percent": None,
            "limit_window_seconds": None,
        }
        result["previous_usage"] = None
        if self._log_repository is None:
            return result
        auth_file_state = state if state is not None else self._load_auth_file_state()
        files = auth_file_state.get("files")
        file_state = files.get(name) if isinstance(files, dict) else None
        tracking = file_state.get("usage_tracking") if isinstance(file_state, dict) else None
        if not isinstance(tracking, dict):
            return result
        account_id = str(tracking.get("account_id") or "").strip()
        current = tracking.get("current")
        if not account_id or not isinstance(current, dict):
            return result
        try:
            current_usage = self._query_auth_file_usage(name, account_id, current)
            result["current_usage"] = current_usage

            previous = tracking.get("previous")
            if isinstance(previous, dict):
                previous_usage = self._query_auth_file_usage(name, account_id, previous)
                if previous_usage["request_count"] > 0 or previous_usage["total_tokens"] > 0:
                    result["previous_usage"] = previous_usage
        except Exception as exc:
            self._logger.warning("Codex auth usage aggregation failed: file=%s error=%s", name, exc)
        return result

    def _query_auth_file_usage(
        self,
        name: str,
        account_id: str,
        window_state: dict[str, Any],
    ) -> dict[str, Any]:
        start_time = self._format_usage_query_time(window_state.get("accounting_start_at"))
        if not start_time:
            usage = {
                "request_count": 0,
                "total_tokens": 0,
                "usage_status": "unknown",
                "estimated_cost_usd": None,
                "cost_status": "unknown",
            }
        else:
            end_time = self._format_usage_query_time(window_state.get("end_at"))
            usage = self._log_repository.get_auth_file_usage(name, account_id, start_time, end_time)

        baseline_used = self._parse_float(window_state.get("baseline_used_percent"))
        latest_used = self._parse_float(window_state.get("latest_used_percent"))
        consumed_percent = None
        if baseline_used is not None and latest_used is not None:
            consumed_percent = max(latest_used - baseline_used, 0.0)
        usage["consumed_percent"] = consumed_percent
        window_seconds = self._parse_float(window_state.get("limit_window_seconds"))
        usage["limit_window_seconds"] = (
            int(round(window_seconds)) if window_seconds is not None and window_seconds > 0 else None
        )
        accumulated_cost = usage.get("estimated_cost_usd")
        usage["estimated_full_cost_usd"] = (
            float(accumulated_cost) * 100.0 / consumed_percent
            if accumulated_cost is not None and consumed_percent is not None and consumed_percent > 0
            else None
        )
        return usage

    @classmethod
    def _find_codex_usage_window(cls, quota: dict[str, Any]) -> dict[str, Any] | None:
        windows = quota.get("windows")
        if not isinstance(windows, list):
            return None
        codex_windows = [
            window
            for window in windows
            if isinstance(window, dict) and str(window.get("label") or "").strip().lower().startswith("codex")
        ]
        if not codex_windows:
            return None
        return max(
            codex_windows,
            key=lambda window: cls._parse_float(window.get("limit_window_seconds")) or 0.0,
        )

    @classmethod
    def _build_usage_window_state(
        cls,
        window: dict[str, Any],
        *,
        baseline_used_percent: float | None,
        accounting_start_at: datetime,
        observed_at: datetime,
    ) -> dict[str, Any]:
        reset_at = cls._parse_epoch_or_datetime(window.get("reset_at"))
        window_seconds = cls._parse_float(window.get("limit_window_seconds"))
        window_start_at = cls._resolve_usage_window_start(window, observed_at)
        return {
            "window_start_at": cls._format_datetime(window_start_at),
            "accounting_start_at": cls._format_datetime(accounting_start_at),
            "reset_at": cls._format_datetime(reset_at) if reset_at is not None else "",
            "limit_window_seconds": int(round(window_seconds)) if window_seconds is not None else None,
            "baseline_used_percent": baseline_used_percent,
            "latest_used_percent": cls._parse_float(window.get("used_percent")),
            "observed_at": cls._format_datetime(observed_at),
        }

    @classmethod
    def _resolve_usage_window_start(cls, window: dict[str, Any], fallback: datetime) -> datetime:
        reset_at = cls._parse_epoch_or_datetime(window.get("reset_at"))
        window_seconds = cls._parse_float(window.get("limit_window_seconds"))
        if reset_at is not None and window_seconds is not None and window_seconds > 0:
            return reset_at - timedelta(seconds=window_seconds)
        return fallback

    @classmethod
    def _format_usage_query_time(cls, value: Any) -> str:
        parsed = cls._parse_epoch_or_datetime(value)
        if parsed is None:
            return ""
        return format_local_datetime(parsed.astimezone().replace(tzinfo=None))

    @staticmethod
    def _get_candidate_usage_account_id(candidate: CodexAuthCandidate) -> str:
        account_id = str(candidate.account_id or "").strip()
        if account_id:
            return account_id
        email = str(candidate.email or "").strip().lower()
        if email:
            return f"email:{email}"
        return f"file:{candidate.name}"

    def _store_auth_file_reset_cards(
        self,
        name: str,
        reset_cards: list[dict[str, Any]],
        *,
        refreshed_at: str | None = None,
    ) -> None:
        """保存最近一次成功获取的重置卡快照。"""
        self._update_auth_file_state(
            name,
            {
                "reset_cards": reset_cards,
                "reset_cards_refreshed_at": refreshed_at or self._now_iso(),
            },
        )

    @oauth_file_operation
    def _remove_auth_file_reset_card_from_snapshot(self, name: str, credit_id: str) -> list[dict[str, Any]]:
        """从本地重置卡快照中移除已经不可用的卡片。"""
        state = self._load_auth_file_state()
        files = state.get("files")
        file_state = files.get(name) if isinstance(files, dict) else None
        if not isinstance(file_state, dict):
            return []
        cards = file_state.get("reset_cards")
        if not isinstance(cards, list):
            return []
        next_cards = [card for card in cards if not isinstance(card, dict) or str(card.get("id") or "") != credit_id]
        if len(next_cards) == len(cards):
            return [card for card in cards if isinstance(card, dict)]
        file_state["reset_cards"] = next_cards
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Codex reset card snapshot update failed: file=%s error=%s", name, exc)
        return [card for card in next_cards if isinstance(card, dict)]

    def _store_auth_file_quota_error(self, name: str, message: str) -> None:
        refreshed_at = self._now_iso()
        self._update_auth_file_state(
            name,
            {
                "quota_error": self._truncate_state_text(message),
                "quota_refreshed_at": refreshed_at,
            },
        )

    def _is_auth_file_quota_snapshot_refresh_due(self, name: str) -> bool:
        """判断认证文件的本地配额快照是否已经到达刷新时间。"""
        state = self._load_auth_file_state()
        files = state.get("files")
        file_state = files.get(name) if isinstance(files, dict) else None
        if not isinstance(file_state, dict):
            return False
        quota = file_state.get("quota")
        if not isinstance(quota, dict):
            return False
        return self._is_quota_snapshot_refresh_due(
            quota,
            refreshed_at=file_state.get("quota_refreshed_at"),
        )

    def _is_quota_snapshot_refresh_due(self, quota: dict[str, Any], *, refreshed_at: Any = None) -> bool:
        """根据配额窗口 reset_at 判断前端展示快照是否过期。"""
        now = datetime.now(timezone.utc)
        snapshot_refreshed_at = self._parse_epoch_or_datetime(refreshed_at or quota.get("refreshed_at"))
        for reset_at in self._get_quota_snapshot_reset_times(quota):
            if reset_at <= now and (snapshot_refreshed_at is None or snapshot_refreshed_at <= reset_at):
                return True
        return False

    def _seconds_until_next_quota_snapshot_refresh(self, max_delay_seconds: float) -> float:
        """返回下一额度窗口重置与固定刷新周期之间的较短等待时间。"""
        normalized_max_delay = max(float(max_delay_seconds), 0.0)
        auth_file_names, _ = self._list_quota_auto_refresh_auth_file_names()
        state = self._load_auth_file_state()
        state_files = state.get("files")
        if not isinstance(state_files, dict):
            return normalized_max_delay

        now = datetime.now(timezone.utc)
        next_delay_seconds = normalized_max_delay
        for name in auth_file_names:
            file_state = state_files.get(name)
            if not isinstance(file_state, dict):
                continue
            quota = file_state.get("quota")
            if not isinstance(quota, dict):
                continue
            snapshot_refreshed_at = self._parse_epoch_or_datetime(
                file_state.get("quota_refreshed_at") or quota.get("refreshed_at")
            )
            for reset_at in self._get_quota_snapshot_reset_times(quota):
                if snapshot_refreshed_at is not None and snapshot_refreshed_at > reset_at:
                    continue
                next_delay_seconds = min(next_delay_seconds, max((reset_at - now).total_seconds(), 0.0))
        return next_delay_seconds

    def _get_quota_snapshot_reset_times(self, quota: dict[str, Any]) -> list[datetime]:
        """读取 Codex 配额窗口的重置时间。"""
        windows = quota.get("windows")
        if not isinstance(windows, list):
            return []

        quota_windows = [window for window in windows if isinstance(window, dict)]
        codex_windows = [
            window for window in quota_windows if str(window.get("label") or "").strip().lower().startswith("codex")
        ]
        target_windows = codex_windows or quota_windows
        reset_times: list[datetime] = []
        for window in target_windows:
            reset_at = self._parse_epoch_or_datetime(window.get("reset_at") or window.get("resetAt"))
            if reset_at is not None:
                reset_times.append(reset_at)
        return reset_times

    def get_auth_file_quota_refreshed_at(self, name: str) -> str:
        """读取认证文件最近一次配额刷新时间。"""
        auth_file = self._resolve_auth_file(name)
        state = self._load_auth_file_state()
        files = state.get("files")
        if not isinstance(files, dict):
            return ""
        file_state = files.get(auth_file.name)
        if not isinstance(file_state, dict):
            return ""
        return str(file_state.get("quota_refreshed_at") or "")

    @oauth_file_operation
    def _delete_auth_file_state_entry(self, name: str) -> None:
        state = self._load_auth_file_state()
        files = state.get("files")
        if not isinstance(files, dict) or name not in files:
            return
        files.pop(name, None)
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Codex auth file state delete failed: file=%s error=%s", name, exc)

    @oauth_file_operation
    def _reset_auth_file_runtime_state(self, name: str) -> None:
        """清理认证运行状态，同时保留人工禁用设置和用量窗口。"""
        state = self._load_auth_file_state()
        files = state.get("files")
        if not isinstance(files, dict):
            return
        current = files.get(name)
        if not isinstance(current, dict):
            return
        preserved: dict[str, Any] = {}
        if not self._is_auth_file_enabled(current):
            preserved["disabled"] = True
        usage_tracking = current.get("usage_tracking")
        if isinstance(usage_tracking, dict):
            preserved["usage_tracking"] = usage_tracking
        if preserved:
            files[name] = preserved
        else:
            files.pop(name, None)
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Codex auth file runtime state reset failed: file=%s error=%s", name, exc)

    def _sync_quota_cooldown_from_quota(
        self, name: str, quota: dict[str, Any], *, expected_version: int | None = None
    ) -> bool:
        """根据最新配额刷新结果同步持久化额度禁用状态。"""
        normalized_name = self._normalize_auth_file_name(name)
        if not normalized_name:
            return False
        if expected_version is not None and self._quota_versions.get(normalized_name, 0) != expected_version:
            return False
        quota_available = self._has_available_codex_quota(quota)
        if not quota_available:
            retry_after_seconds = self._quota_retry_after_seconds(quota)
            if retry_after_seconds is None:
                self._restore_quota_cooldowns_from_state()
                if self._is_quota_cooling_down(normalized_name):
                    return False
            if self._has_exhausted_codex_quota(quota):
                if expected_version is not None and self._quota_versions.get(normalized_name, 0) != expected_version:
                    return False
                self.mark_auth_file_quota_exhausted(
                    normalized_name,
                    retry_after_seconds=retry_after_seconds,
                )
            return False
        self._quota_cooldowns.pop(normalized_name, None)
        version = self._quota_versions.get(normalized_name, 0) + 1
        self._quota_versions[normalized_name] = version
        self._update_auth_file_state(normalized_name, {"quota_cooldown_until": None})
        return self._quota_versions.get(normalized_name) == version

    def _notify_quota_recovered(self, name: str, quota: dict[str, Any]) -> None:
        """通知已启用账号的全部 Codex 额度窗口确认恢复。"""
        callback = self._quota_recovered_callback
        if callback is None:
            return
        state = self._load_auth_file_state()
        state_files = state.get("files")
        file_state = state_files.get(name) if isinstance(state_files, dict) else None
        if isinstance(file_state, dict) and not self._is_auth_file_enabled(file_state):
            return
        if self._is_quota_cooling_down(name):
            return
        try:
            callback(self._normalize_codex_plan_type(quota.get("plan_type")))
        except Exception as exc:
            self._logger.warning("Codex quota recovery callback failed: file=%s error=%s", name, exc)

    def _restore_quota_cooldowns_from_state(self) -> None:
        """从认证文件状态恢复尚未到期的额度禁用。"""
        state = self._load_auth_file_state()
        state_files = state.get("files")
        if not isinstance(state_files, dict):
            return
        for path in self._iter_auth_file_paths():
            file_state = state_files.get(path.name)
            if not isinstance(file_state, dict):
                continue
            if not self._is_auth_file_enabled(file_state) or self._is_auth_failure_state(file_state):
                self._quota_cooldowns.pop(path.name, None)
                continue
            self._sync_quota_cooldown_from_state(path.name, file_state)

    def _sync_quota_cooldown_from_state(self, name: str, file_state: dict[str, Any]) -> None:
        """把持久化截止时间或有效配额快照同步到内存。"""
        now = time.time()
        cooldown_until = self._parse_epoch_or_datetime(file_state.get("quota_cooldown_until"))
        cooldown_timestamp = cooldown_until.timestamp() if cooldown_until is not None else 0.0

        quota = file_state.get("quota")
        if isinstance(quota, dict):
            retry_after_seconds = self._quota_retry_after_seconds(quota)
            if retry_after_seconds is not None:
                cooldown_timestamp = max(cooldown_timestamp, now + retry_after_seconds)
            elif self._is_quota_exhausted(quota):
                cooldown_timestamp = max(cooldown_timestamp, now + 60.0)

        if cooldown_timestamp <= now:
            if self._quota_cooldowns.get(name, 0.0) > now:
                return
            self._quota_cooldowns.pop(name, None)
            if file_state.get("quota_cooldown_until") not in (None, ""):
                self._update_auth_file_state(name, {"quota_cooldown_until": None})
            return
        current_cooldown = self._quota_cooldowns.get(name, 0.0)
        self._quota_cooldowns[name] = max(current_cooldown, cooldown_timestamp)

    @oauth_file_operation
    def _clear_auth_file_auth_failure(self, name: str) -> None:
        state = self._load_auth_file_state()
        files = state.get("files")
        if not isinstance(files, dict):
            return
        file_state = files.get(name)
        if not isinstance(file_state, dict) or not self._is_auth_failure_state(file_state):
            return
        file_state.update(
            {
                "usage_status": "unknown",
                "usage_status_message": "",
                "usage_status_code": None,
                "usage_error_type": "",
                "usage_retry_after_seconds": None,
                "usage_status_updated_at": self._now_iso(),
            }
        )
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Codex auth file state clear failed: file=%s error=%s", name, exc)

    @staticmethod
    def _is_auth_file_enabled(file_state: dict[str, Any]) -> bool:
        """读取认证文件启用状态，缺省值保持启用。"""
        return file_state.get("disabled") is not True

    @classmethod
    def _is_auth_failure_state(cls, file_state: dict[str, Any]) -> bool:
        status_code = file_state.get("usage_status_code")
        if status_code is not None:
            try:
                if int(status_code) == 401:
                    return True
            except (TypeError, ValueError):
                pass

        error_type = str(file_state.get("usage_error_type") or "").strip().lower()
        if error_type in AUTH_FAILURE_ERROR_TYPES:
            return True

        message = str(file_state.get("usage_status_message") or "").strip().lower()
        return cls._is_auth_error_text(message)

    @staticmethod
    def _is_quota_failure_state(file_state: dict[str, Any]) -> bool:
        error_type = str(file_state.get("usage_error_type") or "").strip().lower()
        return error_type in {"usage_limit_reached", "codex_quota_exhausted"}

    @classmethod
    def _is_auth_error_response(cls, response: requests.Response) -> bool:
        if response.status_code == 401:
            return True
        return cls._is_auth_error_text(str(getattr(response, "text", "") or ""))

    @staticmethod
    def _response_error_text(response: requests.Response) -> str:
        text = str(getattr(response, "text", "") or "").strip()
        try:
            payload = response.json()
        except Exception:
            return text or f"HTTP {response.status_code}"
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or error.get("type") or "").strip()
                if message:
                    return message
            if isinstance(error, str) and error.strip():
                return error.strip()
            detail = str(payload.get("detail") or payload.get("message") or "").strip()
            if detail:
                return detail
        return text or f"HTTP {response.status_code}"

    @staticmethod
    def _is_auth_error_text(value: str) -> bool:
        text = value.lower()
        return (
            "invalid or expired token" in text
            or "invalid_api_key" in text
            or "invalid_grant" in text
            or "refresh_token_reused" in text
        )

    @staticmethod
    def _normalize_model_id(value: Any) -> str:
        model_id = str(value or "").strip()
        if not model_id:
            raise ValueError("Model ID is required")
        if any(ch.isspace() for ch in model_id):
            raise ValueError("Model ID must not contain whitespace")
        return model_id

    @classmethod
    def _normalize_model_ids(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []

        normalized: list[str] = []
        seen_ids: set[str] = set()
        for item in value:
            if not isinstance(item, str):
                continue
            try:
                model_id = cls._normalize_model_id(item)
            except ValueError:
                continue
            if not model_id or model_id in seen_ids:
                continue
            seen_ids.add(model_id)
            normalized.append(model_id)
        return normalized

    def _build_auth_candidate(self, path: Path, *, images_only: bool = False) -> CodexAuthCandidate | None:
        try:
            payload = self._read_auth_file(path)
        except Exception as exc:
            self._logger.warning("Codex auth file ignored: file=%s error=%s", path.name, exc)
            return None

        if images_only and self._normalize_codex_plan_type(payload.get("plan_type")) == "free":
            return None
        if self._is_auth_payload_expired(payload):
            refresh_token = str(payload.get("refresh_token") or "").strip()
            if refresh_token:
                try:
                    payload = self._refresh_auth_file(path)
                except Exception as exc:
                    self._logger.warning("Codex auth file refresh failed: file=%s error=%s", path.name, exc)
                    self.record_auth_file_failure(
                        path.name,
                        f"Token refresh failed: {exc}",
                        status_code=401,
                        error_type="token_refresh_failed",
                    )
                    return None

        if not str(payload.get("access_token") or "").strip():
            self.record_auth_file_failure(
                path.name,
                "Auth file does not contain access_token",
                status_code=401,
                error_type="missing_access_token",
            )
            return None

        return self._candidate_from_payload(path, payload)

    def _candidate_from_payload(self, path: Path, payload: dict[str, Any]) -> CodexAuthCandidate:
        access_token = str(payload.get("access_token") or "").strip()
        if not access_token:
            raise ValueError("Token refresh response missing access_token")
        return CodexAuthCandidate(
            name=path.name,
            path=path,
            access_token=access_token,
            account_id=self._resolve_chatgpt_account_id(payload),
            email=str(payload.get("email") or "").strip(),
            plan_type=self._normalize_codex_plan_type(payload.get("plan_type")),
            payload=payload,
        )

    @staticmethod
    def _normalize_codex_plan_type(value: Any) -> str:
        plan_type = str(value or "").strip().lower()
        return plan_type or "unknown"

    @classmethod
    def _is_quota_exhausted(cls, quota: dict[str, Any]) -> bool:
        windows = quota.get("windows")
        if not isinstance(windows, list):
            return False

        codex_windows = [
            window
            for window in windows
            if isinstance(window, dict) and str(window.get("label") or "").strip().lower().startswith("codex")
        ]
        if not codex_windows:
            return False

        now = datetime.now(timezone.utc)
        for window in codex_windows:
            remaining_percent = cls._parse_float(window.get("remaining_percent"))
            used_percent = cls._parse_float(window.get("used_percent"))
            is_exhausted = (remaining_percent is not None and remaining_percent <= 0) or (
                used_percent is not None and used_percent >= 100
            )
            if not is_exhausted:
                continue
            reset_at = cls._parse_epoch_or_datetime(window.get("reset_at") or window.get("resetAt"))
            if reset_at is None or reset_at > now:
                return True
        return False

    @classmethod
    def _has_available_codex_quota(cls, quota: dict[str, Any]) -> bool:
        """判断最新快照中的全部 Codex 额度窗口是否都有剩余额度。"""
        windows = quota.get("windows")
        if not isinstance(windows, list):
            return False
        codex_windows = [
            window
            for window in windows
            if isinstance(window, dict) and str(window.get("label") or "").strip().lower().startswith("codex")
        ]
        if not codex_windows:
            return False
        for window in codex_windows:
            remaining_percent = cls._parse_float(window.get("remaining_percent"))
            used_percent = cls._parse_float(window.get("used_percent"))
            if remaining_percent is not None:
                if remaining_percent <= 0:
                    return False
                continue
            if used_percent is None or used_percent >= 100:
                return False
        return True

    @classmethod
    def _has_exhausted_codex_quota(cls, quota: dict[str, Any]) -> bool:
        """判断最新快照中是否存在明确耗尽的 Codex 额度窗口。"""
        windows = quota.get("windows")
        if not isinstance(windows, list):
            return False
        for window in windows:
            if not isinstance(window, dict) or not str(window.get("label") or "").strip().lower().startswith("codex"):
                continue
            remaining_percent = cls._parse_float(window.get("remaining_percent"))
            used_percent = cls._parse_float(window.get("used_percent"))
            if (remaining_percent is not None and remaining_percent <= 0) or (
                used_percent is not None and used_percent >= 100
            ):
                return True
        return False

    @staticmethod
    def _quota_retry_after_seconds(quota: dict[str, Any]) -> float | None:
        """返回全部已耗尽 Codex 窗口恢复所需的等待时间。"""
        windows = quota.get("windows")
        if not isinstance(windows, list):
            return None
        codex_windows = [
            window
            for window in windows
            if isinstance(window, dict) and str(window.get("label") or "").strip().lower().startswith("codex")
        ]
        if not codex_windows:
            return None

        now = datetime.now(timezone.utc)
        retry_after_values: list[float] = []
        for window in codex_windows:
            remaining_percent = CodexOAuthService._parse_float(window.get("remaining_percent"))
            used_percent = CodexOAuthService._parse_float(window.get("used_percent"))
            is_exhausted = (remaining_percent is not None and remaining_percent <= 0) or (
                used_percent is not None and used_percent >= 100
            )
            if not is_exhausted:
                continue
            reset_at = CodexOAuthService._parse_epoch_or_datetime(window.get("reset_at") or window.get("resetAt"))
            if reset_at is None or reset_at <= now:
                continue
            retry_after_values.append((reset_at - now).total_seconds())
        return max(retry_after_values) if retry_after_values else None

    def _purge_quota_cooldowns(self) -> None:
        now = time.time()
        expired_names = [name for name, expires_at in self._quota_cooldowns.items() if expires_at <= now]
        for name in expired_names:
            self._quota_cooldowns.pop(name, None)

    def _is_quota_cooling_down(self, name: str) -> bool:
        expires_at = self._quota_cooldowns.get(name)
        return expires_at is not None and expires_at > time.time()

    def _exchange_code_for_tokens(self, code: str, code_verifier: str) -> dict[str, Any]:
        data = {
            "grant_type": "authorization_code",
            "client_id": CODEX_CLIENT_ID,
            "code": code,
            "redirect_uri": CODEX_REDIRECT_URI,
            "code_verifier": code_verifier,
        }
        response = self._request_with_proxy_warning_retry(
            "POST",
            CODEX_TOKEN_URL,
            data=data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            timeout=30,
        )
        if response.status_code != 200:
            raise self._token_endpoint_error("exchange", response)
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Token response must be a JSON object")
        if not payload.get("access_token"):
            raise ValueError("Token response missing access_token")
        return payload

    def _get_token_refresh_lock(self, name: str) -> CooperativeLock:
        """返回单个认证文件的 token 刷新锁。"""
        with self._candidate_state_lock:
            return self._token_refresh_locks.setdefault(name, CooperativeLock())

    def _refresh_auth_file(
        self,
        auth_file: Path,
        *,
        failed_access_token: str | None = None,
    ) -> dict[str, Any]:
        """串行刷新同一账号，锁内读取最新凭据并复用已更新的有效 token。"""
        with self._get_token_refresh_lock(auth_file.name):
            current_payload = self._read_auth_file(auth_file)
            access_token = str(current_payload.get("access_token") or "").strip()
            if failed_access_token is not None:
                if (
                    access_token
                    and access_token != failed_access_token
                    and not self._is_auth_payload_expired(current_payload)
                ):
                    return current_payload
                reason = "unauthorized_recovery"
            else:
                reason = self._proactive_refresh_reason(current_payload)
                if access_token and reason is None:
                    return current_payload
            return self._request_auth_file_token_refresh(
                auth_file, current_payload, reason=reason or "proactive_expiry"
            )

    @staticmethod
    def _token_endpoint_error(operation: str, response: requests.Response) -> ValueError:
        """仅记录已知错误码，避免认证端点将凭据回显到界面、状态文件或日志。"""
        message = f"Token {operation} failed with status {response.status_code}"
        try:
            payload = response.json()
        except ValueError:
            return ValueError(message)
        error = payload.get("error") if isinstance(payload, dict) else None
        code = error.get("code") if isinstance(error, dict) else error
        if isinstance(code, str) and code in {
            "invalid_grant",
            "invalid_client",
            "invalid_request",
            "refresh_token_expired",
            "refresh_token_reused",
            "refresh_token_invalidated",
            "access_denied",
        }:
            message += f": {code}"
        return ValueError(message)

    def _request_auth_file_token_refresh(
        self, auth_file: Path, payload: dict[str, Any], *, reason: str
    ) -> dict[str, Any]:
        """使用锁内读取的 refresh token 交换并保存新的认证凭据。"""
        refresh_token = str(payload.get("refresh_token") or "").strip()
        if not refresh_token:
            raise ValueError("Auth file does not contain refresh_token")
        response = self._request_with_proxy_warning_retry(
            "POST",
            CODEX_TOKEN_URL,
            json={
                "client_id": CODEX_CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "refresh_reason": reason,
            },
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=45,
        )
        if response.status_code != 200:
            raise self._token_endpoint_error("refresh", response)
        token_data = response.json()
        if not isinstance(token_data, dict):
            raise ValueError("Refresh response must be a JSON object")
        if not isinstance(token_data.get("access_token"), str) or not token_data["access_token"].strip():
            raise ValueError("Token refresh response missing access_token")

        next_payload = dict(payload)
        next_payload["access_token"] = token_data["access_token"]
        next_payload["refresh_token"] = token_data.get("refresh_token") or refresh_token
        next_payload["id_token"] = token_data.get("id_token") or payload.get("id_token") or ""
        claims = self._parse_jwt_claims(str(next_payload.get("id_token") or ""))
        auth_info = claims.get("https://api.openai.com/auth")
        if not isinstance(auth_info, dict):
            auth_info = {}
        next_payload["account_id"] = auth_info.get("chatgpt_account_id") or payload.get("account_id") or ""
        next_payload["email"] = claims.get("email") or payload.get("email") or ""
        next_payload["plan_type"] = auth_info.get("chatgpt_plan_type") or payload.get("plan_type") or ""
        next_payload["expired"] = self._format_datetime(self._token_expiration(token_data))
        next_payload["last_refresh"] = self._format_datetime(datetime.now(timezone.utc))
        self._write_json_file(auth_file, next_payload)
        self._clear_auth_file_auth_failure(auth_file.name)
        return next_payload

    @oauth_file_operation
    def _write_auth_file(self, payload: dict[str, Any], state: str) -> Path:
        file_name = self._build_credential_file_name(payload, state)
        auth_file = self._auth_dir / file_name
        self._write_json_file(auth_file, payload)
        return auth_file

    @staticmethod
    def _write_json_file(path: Path, payload: Any) -> None:
        write_json_file(path, payload)

    def _request_with_proxy_warning_retry(
        self,
        method: str,
        url: str,
        *,
        proxy_url_override: str | None = None,
        **kwargs: Any,
    ) -> requests.Response:
        session = requests.Session()
        request_options = self._build_request_options(
            session=session,
            proxy_url_override=proxy_url_override,
        )
        normalized_method = str(method or "").strip().upper()

        def send_request() -> requests.Response:
            if normalized_method == "GET":
                return session.get(
                    url,
                    allow_redirects=False,
                    **kwargs,
                    **request_options,
                )
            if normalized_method == "POST":
                return session.post(
                    url,
                    allow_redirects=False,
                    **kwargs,
                    **request_options,
                )
            raise ValueError(f"Unsupported OAuth request method: {method}")

        try:
            deadline = 45 if url == CODEX_TOKEN_URL and kwargs.get("json") else 30
            with Timeout(deadline, requests.exceptions.Timeout("OAuth request deadline exceeded")):
                return request_with_proxy_warning_retry(
                    send_request,
                    request_options=request_options,
                    confirm_session=session,
                    logger=self._logger,
                    log_context=f"oauth_url={url}",
                )
        except ProxyWarningRequired as exc:
            raise ValueError(str(exc)) from exc
        finally:
            session.close()

    def _build_request_options(
        self,
        *,
        session: requests.Session | None = None,
        proxy_url_override: str | None = None,
    ) -> dict[str, Any]:
        if proxy_url_override:
            proxy_settings = build_requests_proxy_settings(
                PROXY_MODE_CUSTOM,
                proxy_url_override,
                proxy_url_error_message="OAuth auth file proxy_url must be a valid absolute URL",
            )
        elif self._config_manager is None:
            if session is not None:
                session.trust_env = False
            return {
                "proxies": {"http": None, "https": None, "all": None},
                "verify": False,
            }
        else:
            proxy_settings = build_requests_proxy_settings(
                self._get_oauth_proxy_mode(),
                self._config_manager.get_oauth_proxy(),
                proxy_mode_error_message="OAuth proxy_mode must be one of: direct, system, custom",
                proxy_url_error_message="OAuth proxy must be a valid absolute URL",
            )
        if session is not None:
            apply_requests_proxy_settings(session, proxy_settings)
        return {
            "proxies": build_requests_request_proxies(proxy_settings),
            "verify": self._config_manager.is_oauth_verify_ssl_enabled() if self._config_manager is not None else False,
        }

    def _get_oauth_proxy_mode(self) -> str | None:
        getter = getattr(self._config_manager, "get_oauth_proxy_mode", None)
        if callable(getter):
            value = getter()
            if isinstance(value, str):
                return value
        return None

    def _build_auth_file_entry(
        self,
        path: Path,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._purge_quota_cooldowns()
        payload = self._read_auth_file(path)
        token_status = "expired" if self._is_auth_payload_expired(payload) else "active"
        auth_file_state = state if state is not None else self._load_auth_file_state()
        state_files = auth_file_state.get("files")
        file_state = {}
        if isinstance(state_files, dict) and isinstance(state_files.get(path.name), dict):
            file_state = state_files[path.name]
        quota = file_state.get("quota") if isinstance(file_state.get("quota"), dict) else None
        enabled = self._is_auth_file_enabled(file_state)
        if enabled:
            self._sync_quota_cooldown_from_state(path.name, file_state)
        availability = self._build_auth_file_availability(path.name, payload, file_state, quota)
        file_stat = run_blocking(path.stat)
        entry = {
            "name": path.name,
            "path": str(path),
            "type": payload.get("type") or "codex",
            "email": payload.get("email") or "",
            "account_id": self._resolve_chatgpt_account_id(payload),
            "plan_type": payload.get("plan_type") or self._extract_plan_type_from_payload(payload),
            "status": token_status,
            "status_message": "Token expired" if token_status == "expired" else "Ready",
            "token_status": token_status,
            "token_status_message": "Token expired" if token_status == "expired" else "Ready",
            "enabled": enabled,
            "disabled": not enabled,
            "availability_status": availability["status"],
            "availability_status_message": availability["message"],
            "availability_retry_at": availability["retry_at"],
            "usage_status": str(file_state.get("usage_status") or "unknown"),
            "usage_status_message": str(file_state.get("usage_status_message") or ""),
            "usage_status_code": file_state.get("usage_status_code"),
            "usage_error_type": str(file_state.get("usage_error_type") or ""),
            "usage_status_updated_at": str(file_state.get("usage_status_updated_at") or ""),
            "quota": quota,
            "quota_error": str(file_state.get("quota_error") or ""),
            "quota_refreshed_at": str(file_state.get("quota_refreshed_at") or ""),
            "reset_cards": file_state.get("reset_cards") if isinstance(file_state.get("reset_cards"), list) else [],
            "reset_cards_refreshed_at": str(file_state.get("reset_cards_refreshed_at") or ""),
            "expired": payload.get("expired") or "",
            "last_refresh": payload.get("last_refresh") or "",
            "size": file_stat.st_size,
            "modified": int(file_stat.st_mtime),
        }
        return self._attach_auth_file_usage(entry, path.name, auth_file_state)

    def _build_auth_file_availability(
        self,
        name: str,
        payload: dict[str, Any],
        file_state: dict[str, Any],
        quota: dict[str, Any] | None,
    ) -> dict[str, str]:
        if not self._is_auth_file_enabled(file_state):
            return self._availability("disabled", "已禁用：不会参与请求调度")

        access_token = str(payload.get("access_token") or "").strip()
        refresh_token = str(payload.get("refresh_token") or "").strip()
        usage_error_type = str(file_state.get("usage_error_type") or "").strip()
        if usage_error_type == "token_refresh_failed":
            return self._availability(
                "auth_failed", "认证失败：access_token 过期后使用 refresh_token 刷新失败，请重新登录"
            )

        if not access_token:
            return self._availability("auth_failed", "认证失败：认证文件缺少 access_token，请重新登录")

        if self._is_auth_failure_state(file_state):
            reason = self._build_availability_failure_reason(file_state)
            message = "认证失败：上游返回认证错误，请重新登录"
            if reason:
                message = f"认证失败：上游返回 {reason}，请重新登录"
            return self._availability("auth_failed", message)

        quota_retry_at = self._quota_cooldowns.get(name)
        if quota_retry_at is not None and quota_retry_at > time.time():
            reason = self._build_availability_failure_reason(file_state)
            message = "配额冷却中：上游返回配额耗尽，暂时跳过此认证文件"
            if reason:
                message = f"配额冷却中：上游返回 {reason}，暂时跳过此认证文件"
            return self._availability("quota_cooldown", message, quota_retry_at)

        if (
            quota is not None
            and self._is_quota_exhausted(quota)
            and file_state.get("quota_cooldown_until") in (None, "")
        ):
            return self._availability("quota_exhausted", "配额已耗尽：最近一次配额刷新显示 Codex 窗口无剩余额度")

        if self._is_auth_payload_expired(payload):
            if refresh_token:
                return self._availability(
                    "refresh_required", "待刷新：access_token 已过期，请求前会使用 refresh_token 自动刷新"
                )
            return self._availability(
                "auth_check_required",
                "待验证：access_token 已过期且缺少 refresh_token，会先用当前 access_token 请求一次",
            )

        usage_status = str(file_state.get("usage_status") or "").strip()
        if usage_status == "success":
            return self._availability("available", "可用：最近一次请求成功")
        return self._availability("available", "可用：未命中过滤或冷却条件")

    def _build_availability_failure_reason(self, file_state: dict[str, Any]) -> str:
        message = str(file_state.get("usage_status_message") or "").strip()
        if message and message != "success":
            return self._truncate_state_text(message)
        error_type = str(file_state.get("usage_error_type") or "").strip()
        if error_type:
            return self._truncate_state_text(error_type)
        return ""

    def _availability(
        self,
        status: str,
        message: str,
        retry_at: float | None = None,
    ) -> dict[str, str]:
        return {
            "status": status,
            "message": message,
            "retry_at": self._format_timestamp(retry_at) if retry_at is not None else "",
        }

    @staticmethod
    @blocking_io
    def _read_auth_file(path: Path) -> dict[str, Any]:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            raise ValueError("Auth file must contain a JSON object")
        return payload

    @oauth_file_operation
    def _resolve_auth_file(self, name: str) -> Path:
        cleaned_name = Path(str(name or "").strip()).name
        if not cleaned_name or cleaned_name != str(name or "").strip():
            raise ValueError("Invalid auth file name")
        if cleaned_name in self._reserved_auth_config_file_names():
            raise ValueError("Auth file not found")
        auth_file = self._auth_dir / cleaned_name
        if not auth_file.exists() or not auth_file.is_file():
            raise ValueError("Auth file not found")
        return auth_file

    def _resolve_auth_files(self, names: Any) -> list[Path]:
        """解析认证文件名列表，并按输入顺序去重。"""
        if not isinstance(names, (list, tuple)):
            raise ValueError("Auth file names must be a list")
        auth_files: list[Path] = []
        seen_names: set[str] = set()
        for name in names:
            auth_file = self._resolve_auth_file(str(name or ""))
            if auth_file.name in seen_names:
                continue
            seen_names.add(auth_file.name)
            auth_files.append(auth_file)
        if not auth_files:
            raise ValueError("Please select at least one auth file")
        return auth_files

    def _normalize_import_auth_file_name(self, name: str) -> str:
        """校验导入目标文件名。"""
        cleaned_name = Path(str(name or "").strip()).name
        if not cleaned_name or cleaned_name != str(name or "").strip():
            raise ValueError("Invalid auth file name")
        if not cleaned_name.lower().endswith(".json") or cleaned_name in self._reserved_auth_config_file_names():
            raise ValueError("Invalid auth file name")
        return cleaned_name

    def _read_import_auth_payload(self, content: bytes) -> dict[str, Any]:
        """从导入内容读取认证 JSON。"""
        try:
            payload = json.loads(content.decode("utf-8-sig"))
        except UnicodeDecodeError as exc:
            raise ValueError("Auth file must be UTF-8 JSON") from exc
        except json.JSONDecodeError as exc:
            raise ValueError("Auth file must contain valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("Auth file must contain a JSON object")
        return payload

    def _validate_import_auth_payload(self, payload: dict[str, Any]) -> None:
        """校验 Codex OAuth 认证文件内容。"""
        if str(payload.get("type") or "").strip() != "codex":
            raise ValueError("Auth file type must be codex")
        self._require_import_text_field(payload, "access_token")
        self._require_import_text_field(payload, "email")
        expired = self._require_import_text_field(payload, "expired")
        if self._parse_datetime(expired) is None:
            raise ValueError("Auth file expired must be an ISO datetime")

    @staticmethod
    def _require_import_text_field(payload: dict[str, Any], field: str) -> str:
        """读取导入 JSON 中必需的非空字符串字段。"""
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Auth file missing required field: {field}")
        return value.strip()

    def _build_credential_file_name(self, payload: dict[str, Any], state: str) -> str:
        del state
        email = str(payload.get("email") or "").strip()
        if not email:
            raise ValueError("Codex token storage missing account information")
        account_id = str(payload.get("account_id") or "").strip()
        plan_type = self._normalize_plan_type_for_filename(str(payload.get("plan_type") or ""))
        account_hash = hashlib.sha256(account_id.encode("utf-8")).hexdigest()[:8] if account_id else ""
        if not plan_type:
            return f"codex-{email}.json"
        if plan_type == "team":
            return f"codex-{account_hash}-{email}-{plan_type}.json"
        return f"codex-{email}-{plan_type}.json"

    @staticmethod
    def _normalize_plan_type_for_filename(plan_type: str) -> str:
        parts = [
            part.strip().lower() for part in re.split(r"[^A-Za-z0-9]+", str(plan_type or "").strip()) if part.strip()
        ]
        return "-".join(parts)

    @staticmethod
    def _generate_code_verifier() -> str:
        return base64.urlsafe_b64encode(secrets.token_bytes(96)).decode("ascii").rstrip("=")

    @staticmethod
    def _generate_code_challenge(code_verifier: str) -> str:
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")

    @staticmethod
    def _format_timestamp(value: float) -> str:
        return CodexOAuthService._format_datetime(datetime.fromtimestamp(value, tz=timezone.utc))

    @staticmethod
    def _format_datetime(value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _now_iso() -> str:
        return CodexOAuthService._format_datetime(datetime.now(timezone.utc))

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        if not isinstance(value, str) or not value.strip():
            return None
        normalized = value.strip()
        if normalized.endswith("Z"):
            normalized = f"{normalized[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @classmethod
    def _access_token_expiration(cls, payload: dict[str, Any]) -> datetime | None:
        """仅用令牌的 exp 安排刷新，账号授权仍由上游判断。"""
        claims = cls._parse_jwt_claims(str(payload.get("access_token") or ""))
        return cls._parse_epoch_or_datetime(claims.get("exp"))

    @classmethod
    def _token_expiration(cls, token_data: dict[str, Any]) -> datetime:
        expiration = cls._access_token_expiration(token_data)
        if expiration is not None:
            return expiration
        expires_in = token_data.get("expires_in")
        if expires_in is not None:
            return datetime.now(timezone.utc) + timedelta(seconds=max(int(expires_in), 0))
        return datetime.now(timezone.utc) + CODEX_SCHEDULED_REFRESH_INTERVAL

    @classmethod
    def _proactive_refresh_reason(cls, payload: dict[str, Any]) -> str | None:
        now = datetime.now(timezone.utc)
        expires = cls._access_token_expiration(payload)
        if expires is not None:
            return "proactive_expiry" if expires <= now + CODEX_ACCESS_TOKEN_REFRESH_WINDOW else None
        last_refresh = cls._parse_datetime(payload.get("last_refresh"))
        if last_refresh and last_refresh <= now - CODEX_SCHEDULED_REFRESH_INTERVAL:
            return "scheduled"
        stored = cls._parse_datetime(payload.get("expired"))
        return "proactive_expiry" if stored and stored <= now else None

    def _is_auth_payload_expired(self, payload: dict[str, Any]) -> bool:
        expires_at = self._access_token_expiration(payload) or self._parse_datetime(payload.get("expired"))
        return expires_at is not None and expires_at <= datetime.now(timezone.utc)

    @staticmethod
    def _parse_callback_url(callback_url: str) -> dict[str, str]:
        parsed = urlparse(str(callback_url or "").strip())
        if not parsed.scheme or not parsed.netloc:
            raise ValueError("Callback URL must be a complete URL")
        query = parse_qs(parsed.query)
        return {
            "state": (query.get("state") or [""])[0].strip(),
            "code": (query.get("code") or [""])[0].strip(),
            "error": ((query.get("error") or query.get("error_description") or [""])[0]).strip(),
        }

    @staticmethod
    def _parse_jwt_claims(token: str) -> dict[str, Any]:
        parts = token.split(".")
        if len(parts) != 3:
            return {}
        payload = parts[1]
        padding = "=" * (-len(payload) % 4)
        try:
            decoded = base64.urlsafe_b64decode(f"{payload}{padding}")
            claims = json.loads(decoded.decode("utf-8"))
        except (ValueError, json.JSONDecodeError):
            return {}
        return claims if isinstance(claims, dict) else {}

    @classmethod
    def _resolve_chatgpt_account_id(cls, payload: dict[str, Any]) -> str:
        """优先从当前 ID Token 解析 ChatGPT workspace ID。"""
        claims = cls._parse_jwt_claims(str(payload.get("id_token") or ""))
        auth_info = claims.get("https://api.openai.com/auth")
        if isinstance(auth_info, dict):
            account_id = str(auth_info.get("chatgpt_account_id") or auth_info.get("chatgptAccountId") or "").strip()
            if account_id:
                return account_id

        account_id = str(claims.get("chatgpt_account_id") or claims.get("chatgptAccountId") or "").strip()
        if account_id:
            return account_id
        return str(payload.get("account_id") or "").strip()

    def _extract_plan_type_from_payload(self, payload: dict[str, Any]) -> str:
        claims = self._parse_jwt_claims(str(payload.get("id_token") or ""))
        auth_info = claims.get("https://api.openai.com/auth")
        if isinstance(auth_info, dict):
            return str(auth_info.get("chatgpt_plan_type") or "").strip()
        return ""

    def _purge_expired_sessions(self) -> None:
        now = time.time()
        expired_states = [state for state, session in self._sessions.items() if session.expires_at <= now]
        for state in expired_states:
            self._sessions.pop(state, None)

    @staticmethod
    def _normalize_text(value: Any) -> str:
        return str(value or "").strip()

    @staticmethod
    def _normalize_auth_file_name(name: str) -> str:
        cleaned_name = Path(str(name or "").strip()).name
        if not cleaned_name or cleaned_name != str(name or "").strip():
            return ""
        return cleaned_name

    @staticmethod
    def _truncate_state_text(value: Any) -> str:
        normalized = str(value or "").strip()
        return normalized[:1000]

    def _build_quota_windows(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        windows: list[dict[str, Any]] = []
        self._append_rate_limit_windows(windows, "Codex", payload.get("rate_limit") or payload.get("rateLimit"))
        self._append_rate_limit_windows(
            windows,
            "Code Review",
            payload.get("code_review_rate_limit") or payload.get("codeReviewRateLimit"),
        )
        additional = payload.get("additional_rate_limits") or payload.get("additionalRateLimits")
        if isinstance(additional, list):
            for item in additional:
                if not isinstance(item, dict):
                    continue
                label = (
                    item.get("limit_name")
                    or item.get("limitName")
                    or item.get("metered_feature")
                    or item.get("meteredFeature")
                    or "Additional"
                )
                self._append_rate_limit_windows(windows, str(label), item.get("rate_limit") or item.get("rateLimit"))
        return windows

    @classmethod
    def _build_rate_limit_reset_cards(cls, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """规范化上游返回的有效额度重置卡明细。"""
        raw_credits = payload.get("credits")
        if not isinstance(raw_credits, list):
            return []
        now = datetime.now(timezone.utc)
        cards: list[dict[str, Any]] = []
        for credit in raw_credits:
            if not isinstance(credit, dict):
                continue
            credit_id = cls._normalize_text(credit.get("id"))
            status = cls._normalize_text(credit.get("status")).lower()
            supported_by_plan = credit.get("is_supported_by_plan")
            if not credit_id or status != "available" or supported_by_plan is False:
                continue
            raw_expires_at = credit.get("expires_at")
            if raw_expires_at is None:
                raw_expires_at = credit.get("expiresAt")
            expires_at = cls._parse_epoch_or_datetime(raw_expires_at)
            if expires_at is not None and expires_at <= now:
                continue
            cards.append(
                {
                    "id": credit_id,
                    "reset_type": cls._normalize_text(credit.get("reset_type") or credit.get("resetType")),
                    "status": status,
                    "granted_at": cls._normalize_text(credit.get("granted_at") or credit.get("grantedAt")),
                    "expires_at": (
                        cls._format_datetime(expires_at)
                        if expires_at is not None
                        else cls._normalize_text(raw_expires_at)
                    ),
                    "title": cls._normalize_text(credit.get("title")),
                    "description": cls._normalize_text(credit.get("description")),
                }
            )
        return sorted(
            cards,
            key=lambda card: (
                cls._parse_epoch_or_datetime(card.get("expires_at")) or datetime.max.replace(tzinfo=timezone.utc)
            ),
        )

    def _append_rate_limit_windows(self, windows: list[dict[str, Any]], label: str, rate_limit: Any) -> None:
        if not isinstance(rate_limit, dict):
            return
        for key, fallback_label in (("primary_window", "5 小时"), ("secondary_window", "7 天")):
            window = rate_limit.get(key) or rate_limit.get(self._camelize(key))
            if not isinstance(window, dict):
                continue
            used_percent_value = window.get("used_percent")
            if used_percent_value is None:
                used_percent_value = window.get("usedPercent")
            used_percent = self._parse_float(used_percent_value)
            remaining_percent = None if used_percent is None else max(0.0, min(100.0, 100.0 - used_percent))
            window_seconds = self._parse_float(
                window.get("limit_window_seconds")
                if window.get("limit_window_seconds") is not None
                else window.get("limitWindowSeconds")
            )
            windows.append(
                {
                    "label": f"{label} {self._format_quota_window_duration(window, fallback_label)}",
                    "window_key": key,
                    "limit_window_seconds": window_seconds,
                    "used_percent": used_percent,
                    "remaining_percent": remaining_percent,
                    "reset_label": self._format_reset_label(window),
                    "reset_at": self._resolve_reset_at(window),
                }
            )

    @classmethod
    def _format_quota_window_duration(cls, window: dict[str, Any], fallback_label: str) -> str:
        """根据上游声明的完整窗口时长生成额度标签。"""
        window_seconds = cls._parse_float(window.get("limit_window_seconds"))
        if window_seconds is None:
            window_seconds = cls._parse_float(window.get("limitWindowSeconds"))
        if window_seconds is None or window_seconds <= 0:
            return fallback_label

        total_seconds = int(round(window_seconds))
        if total_seconds % 86400 == 0:
            return f"{total_seconds // 86400} 天"
        if total_seconds % 3600 == 0:
            return f"{total_seconds // 3600} 小时"
        if total_seconds % 60 == 0:
            return f"{total_seconds // 60} 分钟"
        return f"{total_seconds} 秒"

    @staticmethod
    def _camelize(value: str) -> str:
        parts = value.split("_")
        return parts[0] + "".join(part.capitalize() for part in parts[1:])

    @staticmethod
    def _parse_float(value: Any) -> float | None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_non_negative_int(value: Any) -> int:
        try:
            return max(int(value), 0)
        except (TypeError, ValueError):
            return 0

    def _format_reset_label(self, window: dict[str, Any]) -> str:
        reset_seconds = self._parse_float(
            window.get("reset_after_seconds")
            or window.get("resetAfterSeconds")
            or window.get("resets_in_seconds")
            or window.get("resetsInSeconds")
        )
        if reset_seconds is not None:
            return self._format_seconds(reset_seconds)
        reset_at = self._normalize_text(
            window.get("resets_at") or window.get("resetsAt") or window.get("reset_at") or window.get("resetAt")
        )
        return reset_at or "-"

    def _resolve_reset_at(self, window: dict[str, Any]) -> str:
        reset_seconds = self._parse_float(
            window.get("reset_after_seconds")
            or window.get("resetAfterSeconds")
            or window.get("resets_in_seconds")
            or window.get("resetsInSeconds")
        )
        if reset_seconds is not None:
            return self._format_datetime(datetime.now(timezone.utc) + timedelta(seconds=max(reset_seconds, 0.0)))

        reset_at = window.get("resets_at") or window.get("resetsAt") or window.get("reset_at") or window.get("resetAt")
        parsed_reset = self._parse_epoch_or_datetime(reset_at)
        if parsed_reset is not None:
            return self._format_datetime(parsed_reset)
        return self._normalize_text(reset_at)

    @classmethod
    def _parse_epoch_or_datetime(cls, value: Any) -> datetime | None:
        if value is None:
            return None
        parsed_number = cls._parse_float(value)
        if parsed_number is not None:
            timestamp = parsed_number / 1000 if parsed_number > 100000000000 else parsed_number
            try:
                return datetime.fromtimestamp(timestamp, tz=timezone.utc)
            except (OSError, OverflowError, ValueError):
                return None
        return cls._parse_datetime(value)

    @staticmethod
    def _format_seconds(seconds: float) -> str:
        total = max(int(seconds), 0)
        hours, remainder = divmod(total, 3600)
        minutes, _ = divmod(remainder, 60)
        if hours:
            return f"{hours}小时{minutes}分钟后"
        return f"{minutes}分钟后"
