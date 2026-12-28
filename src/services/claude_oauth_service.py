#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Claude OAuth 登录与认证文件管理。"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlparse
from weakref import WeakValueDictionary

import requests
from gevent import Timeout
from gevent.lock import RLock

from ..application.app_context import AppContext
from ..utils.blocking_io import blocking_io, run_blocking
from ..utils.concurrency import CooperativeLock
from ..utils.net import (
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

CLAUDE_AUTH_URL = "https://claude.ai/oauth/authorize"
CLAUDE_TOKEN_URL = "https://api.anthropic.com/v1/oauth/token"
CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_REDIRECT_URI = "http://localhost:54545/callback"
CLAUDE_SCOPE = "user:profile user:inference user:sessions:claude_code user:mcp_servers user:file_upload"
OAUTH_SESSION_TTL_SECONDS = 10 * 60
DEFAULT_CLAUDE_MODEL_IDS: tuple[str, ...] = ()
AUTH_FAILURE_ERROR_TYPES = {
    "authentication_error",
    "invalid_api_key",
    "invalid_grant",
    "missing_access_token",
    "permission_error",
    "token_refresh_failed",
}


@dataclass(frozen=True)
class ClaudeAuthCandidate:
    """可用于一次 Claude OAuth 请求的认证文件快照。"""

    name: str
    path: Path
    access_token: str
    email: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class _ClaudeOAuthSession:
    """Claude OAuth 临时会话。"""

    state: str
    code_verifier: str
    code_challenge: str
    expires_at: float


class ClaudeOAuthService:
    """处理 Claude OAuth 授权与认证文件生成。"""

    def __init__(self, ctx: AppContext):
        self._logger = ctx.logger
        self._config_manager = ctx.config_manager
        self._auth_dir = ctx.root_path / "data" / "oauth" / "claude"
        self._deleted_dir = self._auth_dir / "deleted"
        self._models_file = self._auth_dir / "models.json"
        self._state_file = self._auth_dir / ".state" / "auth_files.json"
        self._file_lock = RLock()
        self._token_refresh_locks: WeakValueDictionary[str, CooperativeLock] = WeakValueDictionary()
        self._sessions: dict[str, _ClaudeOAuthSession] = {}

    def start_login(self) -> dict[str, Any]:
        """生成新的 Claude OAuth 授权链接。"""
        self._purge_expired_sessions()
        state = secrets.token_hex(16)
        code_verifier = self._generate_code_verifier()
        code_challenge = self._generate_code_challenge(code_verifier)
        expires_at = time.time() + OAUTH_SESSION_TTL_SECONDS
        self._sessions[state] = _ClaudeOAuthSession(
            state=state,
            code_verifier=code_verifier,
            code_challenge=code_challenge,
            expires_at=expires_at,
        )

        params = {
            "code": "true",
            "client_id": CLAUDE_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": CLAUDE_REDIRECT_URI,
            "scope": CLAUDE_SCOPE,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        authorization_url = f"{CLAUDE_AUTH_URL}?{urlencode(params)}"
        return {
            "authorization_url": authorization_url,
            "auth_url": authorization_url,
            "state": state,
            "redirect_uri": CLAUDE_REDIRECT_URI,
            "expires_at": self._format_timestamp(expires_at),
        }

    def complete_login(self, callback_url: str) -> dict[str, Any]:
        """根据 Claude 回调 URL 换取 token 并写入认证文件。"""
        parsed_callback = self._parse_callback_url(callback_url)
        error = parsed_callback["error"]
        error_description = parsed_callback["error_description"]
        if error:
            if error_description:
                raise ValueError(f"Claude OAuth failed: {error}: {error_description}")
            raise ValueError(f"Claude OAuth failed: {error}")

        state = parsed_callback["state"]
        code = parsed_callback["code"]
        if not state:
            raise ValueError("Callback URL missing state")
        if not code:
            raise ValueError("Callback URL missing code")

        self._purge_expired_sessions()
        session = self._sessions.get(state)
        if session is None:
            raise ValueError("OAuth state is unknown or expired")

        token_data = self._exchange_code_for_tokens(
            code=code,
            state=state,
            code_verifier=session.code_verifier,
        )
        email = self._extract_email(token_data)
        if not email:
            raise ValueError("Claude token storage missing account information")

        expires_in = int(token_data.get("expires_in") or 0)
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(expires_in, 0))
        organization = token_data.get("organization")
        if not isinstance(organization, dict):
            organization = {}
        account = token_data.get("account")
        if not isinstance(account, dict):
            account = {}
        auth_payload = {
            "type": "claude",
            "id_token": token_data.get("id_token") or "",
            "access_token": token_data.get("access_token") or "",
            "refresh_token": token_data.get("refresh_token") or "",
            "email": email,
            "account_uuid": account.get("uuid") or "",
            "organization_uuid": organization.get("uuid") or "",
            "organization_name": organization.get("name") or "",
            "expired": self._format_datetime(expires_at),
            "last_refresh": self._format_datetime(datetime.now(timezone.utc)),
        }
        auth_file = self._write_auth_file(auth_payload)
        self._reset_auth_file_runtime_state(auth_file.name)
        self._sessions.pop(state, None)
        self._logger.info("Claude OAuth auth file generated: file=%s email=%s", auth_file.name, email)
        return {
            "status": "ok",
            "auth_file": self._build_auth_file_entry(auth_file),
        }

    def list_auth_files(self) -> dict[str, Any]:
        """列出本地 Claude OAuth 认证文件。"""
        files: list[dict[str, Any]] = []
        state = self._load_auth_file_state()
        for path in self._iter_auth_file_paths():
            entry = self._build_auth_file_entry(path, state)
            if entry:
                files.append(entry)
        files.sort(key=lambda item: str(item.get("name") or "").lower())
        return {
            "files": files,
            "total": len(files),
            "auth_dir": str(self._auth_dir),
        }

    def set_auth_file_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        """设置 Claude OAuth 认证文件是否参与请求调度。"""
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        auth_file = self._resolve_auth_file(name)
        self._set_auth_file_enabled_state(auth_file.name, enabled)
        self._logger.info(
            "Claude OAuth auth file enabled state updated: file=%s enabled=%s",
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
        """把指定 Claude OAuth 认证文件移动到删除归档目录。"""
        auth_file = self._resolve_auth_file(name)
        deleted_name = auth_file.name
        archived_file = move_auth_file_to_deleted(auth_file, self._deleted_dir)
        self._delete_auth_file_state_entry(deleted_name)
        self._clear_last_success_auth_file(deleted_name)
        self._logger.info(
            "Claude OAuth auth file moved to deleted directory: file=%s archived_file=%s",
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
        """导出选中的 Claude OAuth 认证文件 ZIP。"""
        auth_files = self._resolve_auth_files(names)
        result = build_auth_files_zip(auth_files, "claude")
        self._logger.info("Claude OAuth auth files exported: count=%s", result.count)
        return result

    def import_auth_files(self, sources: list[tuple[str, bytes]]) -> OAuthAuthFileImportResult:
        """导入 Claude OAuth 认证文件，支持 JSON 和导出结构一致的 ZIP。"""
        items, failures = expand_auth_file_import_sources(sources)
        imported_names: list[str] = []
        for item in items:
            try:
                import_name = self._normalize_import_auth_file_name(item.name)
                payload = self._read_import_auth_payload(item.content)
                self._validate_import_auth_payload(payload)
                auth_file = self._auth_dir / import_name
                self._write_json_file(auth_file, payload)
                self._reset_auth_file_runtime_state(import_name)
                self._clear_last_success_auth_file(import_name)
                imported_names.append(import_name)
            except ValueError as exc:
                failures.append({"name": item.name, "source": item.source, "reason": str(exc)})
            except Exception as exc:
                self._logger.warning("Claude OAuth auth file import failed: file=%s error=%s", item.name, exc)
                failures.append({"name": item.name, "source": item.source, "reason": str(exc)})
        result = OAuthAuthFileImportResult(
            imported=len(imported_names),
            failed=len(failures),
            total=len(imported_names) + len(failures),
            imported_files=tuple(imported_names),
            failed_files=tuple(failures),
        )
        self._logger.info(
            "Claude OAuth auth files imported: imported=%s failed=%s",
            result.imported,
            result.failed,
        )
        return result

    def list_models(self) -> dict[str, Any]:
        """返回当前 Claude OAuth 可用模型目录。"""
        models = self._build_model_entries(self._load_model_ids())
        return {
            "status": "ok",
            "provider": "claude",
            "models": models,
            "total": len(models),
        }

    @oauth_file_operation
    def add_model(self, model_id: str) -> dict[str, Any]:
        """添加一个本地 Claude 模型 ID。"""
        normalized_model_id = self._normalize_model_id(model_id)
        model_ids = list(self._load_model_ids())
        if normalized_model_id in model_ids:
            return self.list_models()
        model_ids.append(normalized_model_id)
        self._write_model_ids(model_ids)
        return self.list_models()

    @oauth_file_operation
    def delete_model(self, model_id: str) -> dict[str, Any]:
        """删除一个本地 Claude 模型 ID。"""
        normalized_model_id = self._normalize_model_id(model_id)
        model_ids = [
            current_model_id for current_model_id in self._load_model_ids() if current_model_id != normalized_model_id
        ]
        self._write_model_ids(model_ids)
        return self.list_models()

    def list_model_names(self) -> tuple[str, ...]:
        """返回当前认证文件实际可用的 Claude 模型名。"""
        if not self._iter_auth_file_paths():
            return ()
        return tuple(sorted(dict.fromkeys(self._load_model_ids())))

    def has_model(self, model_name: str) -> bool:
        """判断模型名是否属于当前 Claude OAuth 可代理模型。"""
        normalized_model = str(model_name or "").strip()
        return bool(normalized_model) and normalized_model in set(self.list_model_names())

    def iter_auth_candidates_for_model(self, model_name: str) -> list[ClaudeAuthCandidate]:
        """按认证文件顺序返回可用于 Claude 请求的账号。"""
        normalized_model = str(model_name or "").strip()
        if not normalized_model or normalized_model not in set(self._load_model_ids()):
            return []

        candidates: list[ClaudeAuthCandidate] = []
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
            candidate = self._build_auth_candidate(path)
            if candidate is None:
                continue
            candidates.append(candidate)
        return self._prioritize_last_success_candidate(candidates, state)

    def record_auth_file_success(self, name: str) -> None:
        """记录认证文件最近一次 Claude 模型代理成功。"""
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
                "usage_status_updated_at": self._now_iso(),
            },
        )
        self._remember_last_success_auth_file(normalized_name)

    def record_auth_file_failure(
        self,
        name: str,
        message: str,
        *,
        status_code: int | None = None,
        error_type: str | None = None,
    ) -> None:
        """记录认证文件最近一次 Claude 模型代理失败。"""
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
                "usage_status_updated_at": self._now_iso(),
            },
        )

    def _exchange_code_for_tokens(self, *, code: str, state: str, code_verifier: str) -> dict[str, Any]:
        request_body = {
            "code": code,
            "state": state,
            "grant_type": "authorization_code",
            "client_id": CLAUDE_CLIENT_ID,
            "redirect_uri": CLAUDE_REDIRECT_URI,
            "code_verifier": code_verifier,
        }
        response = self._request_with_proxy_warning_retry(
            "POST",
            CLAUDE_TOKEN_URL,
            json=request_body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=30,
        )
        if response.status_code != 200:
            raise ValueError(f"Claude token exchange failed with status {response.status_code}: {response.text}")
        token_data = response.json()
        if not isinstance(token_data, dict):
            raise ValueError("Claude token response must be a JSON object")
        return token_data

    def _request_with_proxy_warning_retry(
        self,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> requests.Response:
        session = requests.Session()
        request_options = self._build_request_options(session=session)
        normalized_method = str(method or "").strip().upper()

        def send_request() -> requests.Response:
            if normalized_method == "POST":
                return session.post(
                    url,
                    allow_redirects=False,
                    **kwargs,
                    **request_options,
                )
            raise ValueError(f"Unsupported OAuth request method: {method}")

        try:
            with Timeout(30, requests.exceptions.Timeout("OAuth request deadline exceeded")):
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

    def _build_request_options(self, *, session: requests.Session | None = None) -> dict[str, Any]:
        if self._config_manager is None:
            if session is not None:
                session.trust_env = False
            return {
                "proxies": {"http": None, "https": None, "all": None},
                "verify": False,
            }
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
            "verify": self._config_manager.is_oauth_verify_ssl_enabled(),
        }

    def _get_oauth_proxy_mode(self) -> str | None:
        getter = getattr(self._config_manager, "get_oauth_proxy_mode", None)
        if callable(getter):
            value = getter()
            if isinstance(value, str):
                return value
        return None

    def _refresh_auth_file(self, auth_file: Path, payload: dict[str, Any]) -> dict[str, Any]:
        refresh_token = str(payload.get("refresh_token") or "").strip()
        response = self._request_with_proxy_warning_retry(
            "POST",
            CLAUDE_TOKEN_URL,
            json={
                "client_id": CLAUDE_CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=30,
        )
        if response.status_code != 200:
            raise ValueError(f"Claude token refresh failed with status {response.status_code}: {response.text}")
        token_data = response.json()
        if not isinstance(token_data, dict):
            raise ValueError("Claude refresh response must be a JSON object")

        expires_in = int(token_data.get("expires_in") or 0)
        account = token_data.get("account")
        if not isinstance(account, dict):
            account = {}
        organization = token_data.get("organization")
        if not isinstance(organization, dict):
            organization = {}
        next_payload = dict(payload)
        next_payload["access_token"] = token_data.get("access_token") or payload.get("access_token") or ""
        next_payload["refresh_token"] = token_data.get("refresh_token") or refresh_token
        next_payload["id_token"] = token_data.get("id_token") or payload.get("id_token") or ""
        next_payload["email"] = self._extract_email(token_data) or payload.get("email") or ""
        next_payload["account_uuid"] = account.get("uuid") or payload.get("account_uuid") or ""
        next_payload["organization_uuid"] = organization.get("uuid") or payload.get("organization_uuid") or ""
        next_payload["organization_name"] = organization.get("name") or payload.get("organization_name") or ""
        next_payload["expired"] = self._format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=max(expires_in, 0))
        )
        next_payload["last_refresh"] = self._format_datetime(datetime.now(timezone.utc))
        self._write_json_file(auth_file, next_payload)
        self._clear_auth_file_auth_failure(auth_file.name)
        return next_payload

    def _build_auth_candidate(self, path: Path) -> ClaudeAuthCandidate | None:
        # 凭据可能在刷新时轮换。等待者拿到锁后读取最新文件，不复用已失效的刷新令牌。
        with self._token_refresh_locks.setdefault(path.name, CooperativeLock()):
            return self._read_or_refresh_candidate(path)

    def _read_or_refresh_candidate(self, path: Path) -> ClaudeAuthCandidate | None:
        try:
            payload = self._read_auth_file(path)
        except Exception as exc:
            self._logger.warning("Claude auth file ignored: file=%s error=%s", path.name, exc)
            return None

        if self._is_auth_payload_expired(payload):
            refresh_token = str(payload.get("refresh_token") or "").strip()
            if refresh_token:
                try:
                    payload = self._refresh_auth_file(path, payload)
                except Exception as exc:
                    self._logger.warning("Claude auth file refresh failed: file=%s error=%s", path.name, exc)
                    self.record_auth_file_failure(
                        path.name,
                        f"Token refresh failed: {exc}",
                        status_code=401,
                        error_type="token_refresh_failed",
                    )
                    return None

        access_token = str(payload.get("access_token") or "").strip()
        if not access_token:
            self.record_auth_file_failure(
                path.name,
                "Auth file does not contain access_token",
                status_code=401,
                error_type="missing_access_token",
            )
            return None

        return ClaudeAuthCandidate(
            name=path.name,
            path=path,
            access_token=access_token,
            email=str(payload.get("email") or "").strip(),
            payload=payload,
        )

    @oauth_file_operation
    def _write_auth_file(self, payload: dict[str, Any]) -> Path:
        auth_file = self._auth_dir / self._build_credential_file_name(payload)
        self._write_json_file(auth_file, payload)
        return auth_file

    @staticmethod
    def _write_json_file(path: Path, payload: Any) -> None:
        write_json_file(path, payload)

    def _build_auth_file_entry(
        self,
        path: Path,
        state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = self._read_auth_file(path)
        token_status = "expired" if self._is_auth_payload_expired(payload) else "active"
        auth_file_state = state if state is not None else self._load_auth_file_state()
        state_files = auth_file_state.get("files")
        file_state = {}
        if isinstance(state_files, dict) and isinstance(state_files.get(path.name), dict):
            file_state = state_files[path.name]
        enabled = self._is_auth_file_enabled(file_state)
        availability = self._build_auth_file_availability(payload, file_state)
        file_stat = run_blocking(path.stat)
        return {
            "name": path.name,
            "path": str(path),
            "type": payload.get("type") or "claude",
            "email": payload.get("email") or "",
            "account_uuid": payload.get("account_uuid") or "",
            "organization_uuid": payload.get("organization_uuid") or "",
            "organization_name": payload.get("organization_name") or "",
            "status": token_status,
            "status_message": "Token expired" if token_status == "expired" else "Ready",
            "token_status": token_status,
            "token_status_message": "Token expired" if token_status == "expired" else "Ready",
            "enabled": enabled,
            "disabled": not enabled,
            "availability_status": availability["status"],
            "availability_status_message": availability["message"],
            "usage_status": str(file_state.get("usage_status") or "unknown"),
            "usage_status_message": str(file_state.get("usage_status_message") or ""),
            "usage_status_code": file_state.get("usage_status_code"),
            "usage_error_type": str(file_state.get("usage_error_type") or ""),
            "usage_status_updated_at": str(file_state.get("usage_status_updated_at") or ""),
            "expired": payload.get("expired") or "",
            "last_refresh": payload.get("last_refresh") or "",
            "size": file_stat.st_size,
            "modified": int(file_stat.st_mtime),
        }

    def _build_auth_file_availability(
        self,
        payload: dict[str, Any],
        file_state: dict[str, Any],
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
        return self._availability("available", "可用：未命中过滤条件")

    def _build_availability_failure_reason(self, file_state: dict[str, Any]) -> str:
        message = str(file_state.get("usage_status_message") or "").strip()
        if message and message != "success":
            return self._truncate_state_text(message)
        error_type = str(file_state.get("usage_error_type") or "").strip()
        if error_type:
            return self._truncate_state_text(error_type)
        return ""

    @staticmethod
    def _availability(status: str, message: str) -> dict[str, str]:
        return {
            "status": status,
            "message": message,
        }

    @oauth_file_operation
    def _iter_auth_file_paths(self) -> list[Path]:
        if not self._auth_dir.exists():
            return []
        paths = [
            path for path in self._auth_dir.glob("*.json") if path.name != self._models_file.name and path.is_file()
        ]
        return sorted(paths, key=lambda item: item.stat().st_mtime, reverse=True)

    @oauth_file_operation
    def _load_model_ids(self) -> list[str]:
        if not self._models_file.exists():
            return list(DEFAULT_CLAUDE_MODEL_IDS)
        try:
            with self._models_file.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except Exception as exc:
            self._logger.warning("Claude models file ignored: error=%s", exc)
            return list(DEFAULT_CLAUDE_MODEL_IDS)
        return self._normalize_model_ids(payload)

    @oauth_file_operation
    def _write_model_ids(self, model_ids: list[str]) -> None:
        self._write_json_file(self._models_file, self._normalize_model_ids(model_ids))

    @staticmethod
    def _build_model_entries(model_ids: list[str]) -> list[dict[str, Any]]:
        return [{"id": model_id} for model_id in model_ids]

    @oauth_file_operation
    def _load_auth_file_state(self) -> dict[str, Any]:
        if not self._state_file.exists():
            return {"files": {}}
        try:
            payload = self._read_auth_file(self._state_file)
        except Exception as exc:
            self._logger.warning("Claude auth file state ignored: error=%s", exc)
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
            self._logger.warning("Claude auth file state write failed: file=%s error=%s", name, exc)

    @oauth_file_operation
    def _remember_last_success_auth_file(self, name: str) -> None:
        """记录最近一次真实请求成功的认证文件，用于后续候选优先级。"""
        state = self._load_auth_file_state()
        state["last_success_auth_file"] = name
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Claude last success auth file write failed: file=%s error=%s", name, exc)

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
            self._logger.warning("Claude last success auth file clear failed: file=%s error=%s", name, exc)

    @staticmethod
    def _get_last_success_auth_file(state: dict[str, Any]) -> str:
        value = str(state.get("last_success_auth_file") or "").strip()
        if not value or Path(value).name != value:
            return ""
        return value

    def _prioritize_last_success_candidate(
        self,
        candidates: list[ClaudeAuthCandidate],
        state: dict[str, Any],
    ) -> list[ClaudeAuthCandidate]:
        """把最近成功的认证文件放到候选列表首位，其余顺序保持不变。"""
        last_success_name = self._get_last_success_auth_file(state)
        if not last_success_name:
            return candidates
        return sorted(candidates, key=lambda candidate: 0 if candidate.name == last_success_name else 1)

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
            self._logger.warning("Claude auth file state delete failed: file=%s error=%s", name, exc)

    @oauth_file_operation
    def _reset_auth_file_runtime_state(self, name: str) -> None:
        """清理认证运行状态，同时保留人工禁用设置。"""
        state = self._load_auth_file_state()
        files = state.get("files")
        if not isinstance(files, dict):
            return
        current = files.get(name)
        if not isinstance(current, dict):
            return
        if self._is_auth_file_enabled(current):
            files.pop(name, None)
        else:
            files[name] = {"disabled": True}
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Claude auth file runtime state reset failed: file=%s error=%s", name, exc)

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
                "usage_status_updated_at": self._now_iso(),
            }
        )
        try:
            self._write_auth_file_state(state)
        except Exception as exc:
            self._logger.warning("Claude auth file state clear failed: file=%s error=%s", name, exc)

    @staticmethod
    def _is_auth_file_enabled(file_state: dict[str, Any]) -> bool:
        """读取认证文件启用状态，缺省值保持启用。"""
        return file_state.get("disabled") is not True

    @classmethod
    def _is_auth_failure_state(cls, file_state: dict[str, Any]) -> bool:
        status_code = file_state.get("usage_status_code")
        if status_code is not None:
            try:
                if int(status_code) in {401, 403}:
                    return True
            except (TypeError, ValueError):
                pass

        error_type = str(file_state.get("usage_error_type") or "").strip().lower()
        if error_type in AUTH_FAILURE_ERROR_TYPES:
            return True

        message = str(file_state.get("usage_status_message") or "").strip().lower()
        return cls._is_auth_error_text(message)

    @staticmethod
    def _is_auth_error_text(value: str) -> bool:
        text = value.lower()
        return (
            "invalid or expired token" in text
            or "invalid bearer" in text
            or "invalid_api_key" in text
            or "invalid_grant" in text
            or "authentication_error" in text
            or "permission_error" in text
            or "token refresh failed" in text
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

    @staticmethod
    def _normalize_auth_file_name(name: str) -> str:
        normalized_name = Path(str(name or "").strip()).name
        return normalized_name if normalized_name == str(name or "").strip() else ""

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
        if cleaned_name == self._models_file.name:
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
        if not cleaned_name.lower().endswith(".json") or cleaned_name == self._models_file.name:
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
        """校验 Claude OAuth 认证文件内容。"""
        if str(payload.get("type") or "").strip() != "claude":
            raise ValueError("Auth file type must be claude")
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

    @staticmethod
    def _build_credential_file_name(payload: dict[str, Any]) -> str:
        email = str(payload.get("email") or "").strip()
        if not email:
            raise ValueError("Claude token storage missing account information")
        safe_email = "-".join(part for part in re.split(r"[/\\\r\n]+", email) if part).strip()
        return f"claude-{safe_email or 'account'}.json"

    @staticmethod
    def _extract_email(token_data: dict[str, Any]) -> str:
        account = token_data.get("account")
        if not isinstance(account, dict):
            account = {}
        return str(token_data.get("email") or account.get("email_address") or "").strip()

    @classmethod
    def _parse_callback_url(cls, value: str) -> dict[str, str]:
        text = str(value or "").strip()
        if not text:
            raise ValueError("Callback URL is required")

        raw_code_state = cls._parse_raw_code_state(text)
        if raw_code_state:
            return raw_code_state

        candidate = text
        if "://" not in candidate:
            if candidate.startswith("?"):
                candidate = f"http://localhost{candidate}"
            elif any(char in candidate for char in "/?#") or ":" in candidate:
                candidate = f"http://{candidate}"
            elif "=" in candidate:
                candidate = f"http://localhost/?{candidate}"
            else:
                raise ValueError("Invalid callback URL")

        parsed = urlparse(candidate)
        query = parse_qs(parsed.query)
        fragment = parse_qs(parsed.fragment)

        code = cls._first_query_value(query, "code") or cls._first_query_value(fragment, "code")
        state = cls._first_query_value(query, "state") or cls._first_query_value(fragment, "state")
        error = cls._first_query_value(query, "error") or cls._first_query_value(fragment, "error")
        error_description = cls._first_query_value(query, "error_description") or cls._first_query_value(
            fragment, "error_description"
        )

        if code and not state and "#" in code:
            code, state = code.split("#", 1)
        if code and not state and parsed.fragment and "=" not in parsed.fragment:
            state = parsed.fragment

        if not code and not error:
            raise ValueError("Callback URL missing code")
        return {
            "code": code.strip(),
            "state": state.strip(),
            "error": error.strip(),
            "error_description": error_description.strip(),
        }

    @staticmethod
    def _parse_raw_code_state(text: str) -> dict[str, str] | None:
        if "://" in text or "?" in text or "=" in text or "#" not in text:
            return None
        code, state = text.split("#", 1)
        code = unquote(code).strip()
        state = unquote(state).strip()
        if not code or not state:
            return None
        return {
            "code": code,
            "state": state,
            "error": "",
            "error_description": "",
        }

    @staticmethod
    def _first_query_value(query: dict[str, list[str]], key: str) -> str:
        values = query.get(key)
        if not values:
            return ""
        return str(values[0] or "").strip()

    def _purge_expired_sessions(self) -> None:
        now = time.time()
        expired_states = [state for state, session in self._sessions.items() if session.expires_at <= now]
        for state in expired_states:
            self._sessions.pop(state, None)

    @staticmethod
    def _generate_code_verifier() -> str:
        return base64.urlsafe_b64encode(secrets.token_bytes(96)).decode("ascii").rstrip("=")

    @staticmethod
    def _generate_code_challenge(code_verifier: str) -> str:
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")

    @staticmethod
    def _format_timestamp(value: float) -> str:
        return ClaudeOAuthService._format_datetime(datetime.fromtimestamp(value, tz=timezone.utc))

    @staticmethod
    def _format_datetime(value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _now_iso() -> str:
        return ClaudeOAuthService._format_datetime(datetime.now(timezone.utc))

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
    def _is_auth_payload_expired(cls, payload: dict[str, Any]) -> bool:
        expired_at = cls._parse_datetime(payload.get("expired"))
        if expired_at is None:
            return False
        return expired_at <= datetime.now(timezone.utc)

    @staticmethod
    def _truncate_state_text(value: Any, limit: int = 500) -> str:
        text = str(value or "").strip()
        if len(text) <= limit:
            return text
        return f"{text[:limit]}..."
