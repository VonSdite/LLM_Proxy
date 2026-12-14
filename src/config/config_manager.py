#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置访问层。"""

import logging
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from gevent.lock import RLock

from ..utils.blocking_io import blocking_io
from ..utils.net import (
    DEFAULT_REAL_CLIENT_IP_HEADER,
    PROXY_MODE_CUSTOM,
    PROXY_MODE_DIRECT,
    normalize_proxy_mode,
    normalize_proxy_url,
    normalize_real_client_ip_header,
)

LOGGER = logging.getLogger("app")


class ConfigManager:
    """提供配置项的类型化读取方法。"""

    def __init__(self, config_path: Path, root_path: Path):
        self._write_lock = RLock()
        self._config_path = Path(config_path).resolve()
        self._config = self._load_config(self._config_path)
        self._root_path = Path(root_path).resolve()

    def get(self, key: str, default: Any = None) -> Any:
        value: Any = self._config
        for part in key.split("."):
            if isinstance(value, dict) and part in value:
                value = value[part]
            else:
                return default
        return value

    def get_server_port(self) -> int:
        return int(self.get("server.port", 8080))

    def get_server_host(self) -> str:
        return str(self.get("server.host", "127.0.0.1"))

    def get_admin_config(self) -> dict[str, str] | None:
        admin = self.get("admin")
        return dict(admin) if isinstance(admin, dict) else None

    def is_auth_enabled(self) -> bool:
        admin = self.get_admin_config()
        return bool(admin and admin.get("username") and admin.get("password"))

    def is_chat_whitelist_enabled(self) -> bool:
        return self._read_bool("chat.whitelist_enabled", default=False)

    def is_real_client_ip_enabled(self) -> bool:
        return self._read_bool("client_ip.real_ip_enabled", default=False)

    def get_real_client_ip_header(self) -> str:
        return normalize_real_client_ip_header(self.get("client_ip.real_ip_header", DEFAULT_REAL_CLIENT_IP_HEADER))

    def is_llm_request_debug_enabled(self) -> bool:
        return self._read_bool("logging.llm_request_debug_enabled", default=False)

    def is_llm_recording_enabled(self) -> bool:
        return self._read_bool("llm_recording.enabled", default=False)

    def get_llm_recording_directory(self) -> str:
        directory = str(self.get("llm_recording.directory", "") or "").strip()
        if directory:
            return directory
        return str((self._root_path / "data/llm-records").resolve())

    def get_oauth_proxy(self) -> str | None:
        if self.get_oauth_proxy_mode() != PROXY_MODE_CUSTOM:
            return None
        return normalize_proxy_url(
            self.get("oauth.proxy"),
            error_message="OAuth proxy must be a valid absolute URL",
        )

    def get_oauth_proxy_mode(self) -> str:
        return normalize_proxy_mode(
            self.get("oauth.proxy_mode"),
            proxy_value=self.get("oauth.proxy"),
            error_message="OAuth proxy_mode must be one of: direct, system, custom",
        )

    def is_oauth_enabled(self) -> bool:
        return self._read_bool("oauth.enabled", default=False)

    def is_api_key_management_enabled(self) -> bool:
        return self._read_bool("api_keys.enabled", default=False)

    def is_model_mapping_enabled(self) -> bool:
        """模型映射始终可用，兼容历史总开关读取入口。"""
        return True

    def is_oauth_verify_ssl_enabled(self) -> bool:
        return self._read_bool("oauth.verify_ssl", default=False)

    def is_oauth_responses_lite_compatibility_enabled(self) -> bool:
        return self._read_bool("oauth.responses_lite_compatibility_enabled", default=False)

    def is_oauth_safe_desensitization_enabled(self) -> bool:
        return self._read_bool("oauth.safe_desensitization_enabled", default=False)

    def get_database_path(self) -> str:
        return self.get("database.path", self._root_path / "data/requests.db")

    def get_log_path(self) -> str:
        return self.get("logging.path", self._root_path / "logs")

    def get_log_level(self) -> str:
        return self.get("logging.level", "INFO").upper()

    def get_raw_config(self) -> dict[str, Any]:
        return deepcopy(self._config)

    @property
    def write_lock(self) -> RLock:
        """配置读改写与运行时重载共用的协作锁。"""
        return self._write_lock

    def write_raw_config(self, config: dict[str, Any]) -> None:
        if not isinstance(config, dict):
            raise ValueError("Configuration file must contain a top-level mapping")

        with self._write_lock:
            normalized, _ = self._normalize_config(config)
            self._write_config(normalized)
            self._config = deepcopy(normalized)

    def reload(self) -> None:
        with self._write_lock:
            self._config = self._load_config(self._config_path)

    @classmethod
    @blocking_io
    def _load_config(cls, config_path: str | Path) -> dict[str, Any]:
        path = Path(config_path).resolve()
        if not path.exists():
            raise FileNotFoundError(f"Configuration file not found: {path}")

        with open(path, "r", encoding="utf-8") as file:
            data = yaml.safe_load(file)

        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError("Configuration file must contain a top-level mapping")
        normalized, changed = cls._normalize_config(data)
        if changed:
            cls._write_config_file(path, normalized)
            LOGGER.info(
                "Normalized legacy config fields: %s",
                path,
            )
        return normalized

    def _write_config(self, config: dict[str, Any]) -> None:
        self._write_config_file(self._config_path, config)

    @staticmethod
    @blocking_io
    def _write_config_file(config_path: Path, config: dict[str, Any]) -> None:
        temp_file_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                newline="\n",
                dir=config_path.parent,
                delete=False,
            ) as temp_file:
                yaml.safe_dump(config, temp_file, allow_unicode=True, sort_keys=False)
                temp_file.flush()
                os.fsync(temp_file.fileno())
                temp_file_path = temp_file.name

            os.replace(temp_file_path, config_path)
        finally:
            if temp_file_path and os.path.exists(temp_file_path):
                os.remove(temp_file_path)

    @classmethod
    def _normalize_config(cls, config: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        normalized = deepcopy(config)
        changed = False
        providers = normalized.get("providers")
        if isinstance(providers, list):
            normalized_providers = []
            for provider in providers:
                if not isinstance(provider, dict):
                    normalized_providers.append(provider)
                    continue

                normalized_provider = dict(provider)
                # TODO: 兼容历史配置里仍在使用 `target_format` / `target_formats` 的旧版本。
                # 当前公开配置与 API 已移除这两个字段，先在加载阶段自动删除并回写配置，
                # 待完成几个版本的迁移窗口后删除这段兼容逻辑。
                if "target_format" in normalized_provider:
                    normalized_provider.pop("target_format", None)
                    changed = True
                if "target_formats" in normalized_provider:
                    normalized_provider.pop("target_formats", None)
                    changed = True

                # TODO: 兼容历史配置里仍在使用 `transport` 的旧版本。
                # Provider 上游传输已固定为 HTTP，先在加载阶段自动删除并回写配置；
                # 待完成几个版本的迁移窗口后删除这段兼容逻辑。
                if "transport" in normalized_provider:
                    normalized_provider.pop("transport", None)
                    changed = True

                # TODO: 兼容历史本地配置里仍在使用已移除的 `codex` 协议值。
                # 先在启动加载阶段自动修正并落盘，让旧版本配置可以平滑启动；待完成几个版本的迁移窗口后删除这段兼容逻辑。
                source_format = normalized_provider.get("source_format")
                if isinstance(source_format, str) and source_format.strip().lower() == "codex":
                    normalized_provider["source_format"] = "openai_responses"
                    changed = True

                if not cls._has_text_value(normalized_provider.get("proxy_mode")):
                    normalized_provider["proxy_mode"] = (
                        PROXY_MODE_CUSTOM
                        if cls._has_text_value(normalized_provider.get("proxy"))
                        else PROXY_MODE_DIRECT
                    )
                    changed = True
                normalized_providers.append(normalized_provider)

            if changed:
                normalized["providers"] = normalized_providers
        oauth = normalized.get("oauth")
        if isinstance(oauth, dict) and not cls._has_text_value(oauth.get("proxy_mode")):
            normalized_oauth = dict(oauth)
            normalized_oauth["proxy_mode"] = (
                PROXY_MODE_CUSTOM if cls._has_text_value(normalized_oauth.get("proxy")) else PROXY_MODE_DIRECT
            )
            normalized["oauth"] = normalized_oauth
            changed = True
        return normalized, changed

    @staticmethod
    def _has_text_value(value: Any) -> bool:
        return bool(str(value or "").strip())

    def _read_bool(self, key: str, default: bool = False) -> bool:
        value = self.get(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        if isinstance(value, int):
            return value != 0
        return bool(default)
