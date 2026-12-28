#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, cast

from flask import request

from ..config import (
    ConfigManager,
    ProviderManager,
    ProviderRuntimeFactory,
    build_auth_group_schemas,
    build_provider_schemas,
)
from ..presentation import (
    AdminExtensionManager,
    AgentConfigController,
    ApiKeyController,
    AuthenticationController,
    ModelMappingController,
    OAuthController,
    ProviderController,
    ProxyController,
    UiController,
    UserController,
    WebController,
    create_flask_app,
)
from ..proxy_core.limits import ProxyLimits
from ..repositories import (
    ApiKeyRepository,
    AuthGroupRepository,
    LogRepository,
    ModelMappingRepository,
    UserRepository,
)
from ..services import (
    ApiKeyService,
    AuthenticationService,
    AuthGroupService,
    ClaudeOAuthService,
    ClaudeProxyService,
    CodexOAuthService,
    CodexProxyService,
    LLMRecordingService,
    LogService,
    ModelCatalogService,
    ModelDiscoveryService,
    ModelMappingService,
    ProviderModelTestService,
    ProviderService,
    ProxyService,
    SettingsService,
    UserService,
)
from ..services.agent_config_service import AgentConfigService
from ..utils import resolve_client_ip
from ..utils.async_logging import AsyncLogHandler, NativeLogListener, RotatingLogHandler
from ..utils.blocking_io import run_blocking
from ..utils.database import create_connection_factory
from .app_context import AppContext, Logger
from .listener_runtime import ListenerRuntime


class Application:
    """应用装配入口，负责初始化配置、日志、仓储与控制器。"""

    def __init__(self, config_path: Path):
        self._config_path = config_path
        self._flask_app = create_flask_app()
        self._root_path = Path(__file__).resolve().parents[2]

        self._setup_config()
        limits = ProxyLimits.from_mapping(self._config_manager.get("proxy_limits", {}))
        self._setup_logging()
        self._listener_runtime = ListenerRuntime(self._flask_app, self._logger, limits)
        self._setup_context()
        self._setup_repositories()
        self._setup_provider_manager()
        self._setup_controllers()
        self._setup_request_access_logging()

        self._logger.info("Application initialized successfully")

    def _setup_config(self) -> None:
        """初始化配置管理器。"""
        self._config_manager = ConfigManager(self._config_path, self._root_path)

    def _setup_logging(self) -> None:
        """初始化应用日志与访问日志。"""
        log_path = Path(self._config_manager.get_log_path())
        log_level = self._config_manager.get_log_level()

        run_blocking(log_path.mkdir, parents=True, exist_ok=True)
        level = getattr(logging, log_level.upper(), logging.INFO)

        formatter = logging.Formatter(
            "%(asctime)s|%(name)s|%(filename)s:%(lineno)d|%(levelname)s|%(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        logger = logging.getLogger("app")
        app_log_handler = RotatingLogHandler(
            log_path / "app.log",
            maxBytes=10 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
            delay=True,
        )
        app_log_handler.setFormatter(formatter)
        app_log_handler.setLevel(level)

        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        console_handler.setLevel(level)

        access_logger = logging.getLogger("access")
        access_handler = RotatingLogHandler(
            log_path / "access.log",
            maxBytes=10 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
            delay=True,
        )
        access_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s|%(name)s|%(filename)s:%(lineno)d|%(levelname)s|%(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        access_handler.setLevel(level)

        trace_logger = logging.getLogger("llm_request_trace")
        trace_handler = RotatingLogHandler(
            log_path / "llm_request_trace.log",
            maxBytes=10 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
            delay=True,
        )
        trace_handler.setFormatter(formatter)
        trace_handler.setLevel(level)

        listener = NativeLogListener(
            {
                "app": [app_log_handler, console_handler],
                "access": [access_handler],
                "llm_request_trace": [trace_handler],
            }
        )
        listener.start()
        previous_listener = getattr(self, "_log_listener", None)

        self._replace_logger_handlers(
            logger,
            [AsyncLogHandler(listener.queue)],
            level,
            propagate=False,
        )
        self._replace_logger_handlers(
            access_logger,
            [AsyncLogHandler(listener.queue)],
            level,
            propagate=False,
        )
        self._replace_logger_handlers(
            trace_logger,
            [AsyncLogHandler(listener.queue)],
            level,
            propagate=False,
        )

        self._logger = logger
        self._access_logger = access_logger
        self._trace_logger = trace_logger
        self._log_listener = listener
        cast(Any, self._flask_app).logger = logger
        if previous_listener is not None:
            previous_listener.close()

    @staticmethod
    def _replace_logger_handlers(
        logger: logging.Logger,
        handlers: list[logging.Handler],
        level: int,
        *,
        propagate: bool | None = None,
    ) -> None:
        """原子替换 logger handler，避免重载失败时丢失旧输出。"""
        previous_handlers = list(logger.handlers)
        logger.handlers.clear()
        for handler in handlers:
            logger.addHandler(handler)
        logger.setLevel(level)
        if propagate is not None:
            logger.propagate = propagate

        for handler in previous_handlers:
            try:
                handler.close()
            except Exception:
                pass

    def _setup_request_access_logging(self) -> None:
        """注册请求访问日志钩子，仅记录 IP、URL 与模型。"""

        @self._flask_app.before_request
        def log_request_access() -> None:
            if self._should_skip_access_log_request():
                return

            client_ip = self._get_request_client_ip() or "-"
            requested_url = request.url
            model = None
            if (
                self._should_read_access_log_model()
                and (request.content_length or 0) > 0
                and request.is_json
                and not request.headers.get("Content-Encoding")
            ):
                payload = request.get_json(silent=True)
                if isinstance(payload, dict):
                    model = payload.get("model")

            username = None
            if self._should_lookup_access_log_user():
                user = self._user_service.get_user_by_ip(client_ip)
                if user:
                    username = str(user.get("username") or "")

            log_message = f"ip={client_ip} url={requested_url}"
            if username:
                log_message = f"{log_message} username={username}"
            if model is not None:
                log_message = f"{log_message} model={model}"
            self._access_logger.info(log_message)

    @staticmethod
    def _should_skip_access_log_request() -> bool:
        """跳过静态资源访问日志，避免高频资源请求污染日志。"""
        path = str(request.path or "")
        return request.endpoint == "static" or path.startswith("/static/")

    @staticmethod
    def _should_read_access_log_model() -> bool:
        """仅数据平面模型请求需要解析 JSON 读取 model。"""
        return request.method == "POST" and request.path in {
            "/v1/chat/completions",
            "/v1/images/edits",
            "/v1/images/generations",
            "/v1/responses",
            "/v1/messages",
        }

    @staticmethod
    def _should_lookup_access_log_user() -> bool:
        """仅数据平面请求需要按 IP 补充用户名。"""
        return str(request.path or "").startswith("/v1/")

    def _get_request_client_ip(self) -> str:
        """按系统设置解析当前请求的客户端 IP。"""
        return resolve_client_ip(
            request.headers,
            request.remote_addr,
            real_ip_enabled=self._config_manager.is_real_client_ip_enabled(),
            real_ip_header=self._config_manager.get_real_client_ip_header(),
        )

    def _setup_context(self) -> None:
        """创建全局运行上下文。"""
        self._ctx = AppContext(
            logger=cast(Logger, self._logger),
            config_manager=self._config_manager,
            root_path=self._root_path,
            flask_app=self._flask_app,
        )

    def _setup_repositories(self) -> None:
        """初始化数据库连接工厂与仓储层。"""
        db_path = Path(self._config_manager.get_database_path())
        self._db_connection_factory = create_connection_factory(db_path)
        self._user_repository = UserRepository(self._db_connection_factory)
        self._api_key_repository = ApiKeyRepository(self._db_connection_factory)
        self._log_repository = LogRepository(self._db_connection_factory)
        self._auth_group_repository = AuthGroupRepository(self._db_connection_factory)
        self._model_mapping_repository = ModelMappingRepository(self._db_connection_factory)

    def _setup_provider_manager(self) -> None:
        """加载 provider 配置并注册可用模型。"""
        from ..config import AuthGroupManager

        self._auth_group_manager = AuthGroupManager(self._ctx, self._auth_group_repository)
        self._provider_runtime_factory = ProviderRuntimeFactory(self._ctx)
        self._provider_manager = ProviderManager(self._ctx, runtime_factory=self._provider_runtime_factory)
        self.reload_providers()

    def _setup_controllers(self) -> None:
        """初始化服务层并完成路由注册。"""
        auth_service = AuthenticationService(self._ctx)
        self._ui_controller = UiController(self._ctx, auth_service)
        codex_oauth_service = CodexOAuthService(self._ctx, self._log_repository)
        claude_oauth_service = ClaudeOAuthService(self._ctx)
        self._codex_oauth_service = codex_oauth_service
        model_mapping_service = ModelMappingService(
            self._ctx,
            self._model_mapping_repository,
            provider_manager=self._provider_manager,
            codex_oauth_service=codex_oauth_service,
            claude_oauth_service=claude_oauth_service,
        )
        self._model_mapping_service = model_mapping_service
        codex_oauth_service.set_quota_recovered_callback(model_mapping_service.restore_codex_quota_targets)
        model_catalog_service = ModelCatalogService(
            self._ctx,
            codex_oauth_service=codex_oauth_service,
            claude_oauth_service=claude_oauth_service,
            model_mapping_service=model_mapping_service,
        )
        user_service = UserService(
            self._ctx,
            self._user_repository,
            model_catalog_service,
        )
        api_key_service = ApiKeyService(self._ctx, self._api_key_repository, model_catalog_service)
        self._user_service = user_service
        self._api_key_service = api_key_service
        self._user_service.sync_model_permissions()
        self._api_key_service.sync_model_permissions()
        proxy_service = ProxyService(self._ctx, self._auth_group_manager)
        log_service = LogService(self._ctx, self._log_repository)
        provider_service = ProviderService(
            self._ctx,
            self.reload_providers,
            self._auth_group_repository,
        )
        provider_model_test_service = ProviderModelTestService(
            self._ctx,
            self._provider_runtime_factory,
            log_service,
        )
        auth_group_service = AuthGroupService(
            self._ctx,
            self.reload_providers,
            self._auth_group_manager,
        )
        model_discovery_service = ModelDiscoveryService(self._ctx, self._provider_runtime_factory)
        codex_proxy_service = CodexProxyService(self._ctx, codex_oauth_service)
        claude_proxy_service = ClaudeProxyService(self._ctx, claude_oauth_service)
        self._llm_recording_service = LLMRecordingService(
            self._config_manager,
            self._root_path,
            self._logger,
        )
        settings_service = SettingsService(
            self._ctx,
            reload_logging_callback=self.reload_logging_settings,
            model_catalog_changed_callback=self._sync_model_permissions,
            prepare_listener_callback=self._listener_runtime.prepare,
        )

        self._auth_controller = AuthenticationController(self._ctx, auth_service)
        self._user_controller = UserController(self._ctx, user_service, auth_service)
        self._api_key_controller = ApiKeyController(self._ctx, api_key_service, auth_service)
        self._agent_config_service = AgentConfigService(
            self._ctx,
            self._provider_manager,
            api_key_service,
            model_mapping_service,
            codex_oauth_service,
            claude_oauth_service,
        )
        self._agent_config_controller = AgentConfigController(self._ctx, self._agent_config_service, auth_service)
        self._provider_controller = ProviderController(
            self._ctx,
            provider_service,
            provider_model_test_service,
            auth_group_service,
            model_discovery_service,
            settings_service,
            auth_service,
        )
        self._oauth_controller = OAuthController(
            self._ctx,
            codex_oauth_service,
            claude_oauth_service,
            auth_service,
        )
        self._model_mapping_controller = ModelMappingController(
            self._ctx,
            model_mapping_service,
            auth_service,
            model_catalog_changed_callback=self._sync_model_permissions,
        )
        self._proxy_controller = ProxyController(
            self._ctx,
            proxy_service,
            user_service,
            log_service,
            self._provider_manager,
            codex_proxy_service=codex_proxy_service,
            claude_proxy_service=claude_proxy_service,
            api_key_service=api_key_service,
            model_mapping_service=model_mapping_service,
            llm_recording_service=self._llm_recording_service,
        )
        self._web_controller = WebController(
            self._ctx,
            log_service,
            settings_service,
            auth_service,
        )
        self._admin_extension_manager = AdminExtensionManager(
            self._ctx,
            auth_service,
            self._db_connection_factory,
            services={
                "authentication": auth_service,
                "model_catalog": model_catalog_service,
                "users": user_service,
                "api_keys": api_key_service,
                "providers": provider_service,
                "settings": settings_service,
                "logs": log_service,
                "provider_manager": self._provider_manager,
            },
        )

        self._logger.info("All controllers initialized successfully")

    def reload_providers(self) -> None:
        self._config_manager.reload()
        config_dict = self._config_manager.get_raw_config()
        auth_groups_config = config_dict.get("auth_groups", [])
        if auth_groups_config is None:
            auth_groups_config = []
        providers_config = config_dict.get("providers", [])
        if providers_config is None:
            providers_config = []
        auth_group_schemas = build_auth_group_schemas(auth_groups_config)
        provider_schemas = build_provider_schemas(
            providers_config,
            available_auth_group_names={schema.name for schema in auth_group_schemas},
        )
        self._auth_group_manager.load_auth_groups(auth_group_schemas)
        self._provider_manager.load_providers(provider_schemas)
        if hasattr(self, "_user_service"):
            self._user_service.sync_model_permissions()
        if hasattr(self, "_api_key_service"):
            self._api_key_service.sync_model_permissions()

    def _sync_model_permissions(self) -> None:
        """按当前模型目录同步用户与 API Key 权限。"""
        if hasattr(self, "_user_service"):
            self._user_service.sync_model_permissions()
        if hasattr(self, "_api_key_service"):
            self._api_key_service.sync_model_permissions()

    def run(self) -> None:
        """启动 WSGI 服务。"""
        host = self._config_manager.get_server_host()
        port = self._config_manager.get_server_port()

        self._start_background_workers()
        self._logger.info("Starting LLM Proxy on %s:%s...", host, port)
        try:
            self._listener_runtime.start(host, port)
            self._listener_runtime.wait()
        finally:
            self.close()

    def close(self) -> None:
        """关闭后台服务并排空应用持有的记录与日志资源。"""
        if hasattr(self, "_listener_runtime"):
            self._listener_runtime.close()
        if hasattr(self, "_codex_oauth_service"):
            self._codex_oauth_service.close()
        if hasattr(self, "_admin_extension_manager"):
            self._admin_extension_manager.close()
        if hasattr(self, "_agent_config_service"):
            self._agent_config_service.close()
        if hasattr(self, "_llm_recording_service"):
            self._llm_recording_service.close()
        self._log_listener.close()

    def _start_background_workers(self) -> None:
        """启动应用后台任务。"""
        if hasattr(self, "_admin_extension_manager"):
            self._admin_extension_manager.start()
        if hasattr(self, "_agent_config_service"):
            self._agent_config_service.start_cleanup()
        if hasattr(self, "_codex_oauth_service"):
            self._codex_oauth_service.start_quota_auto_refresh_worker()

    def reload_logging_settings(self) -> None:
        """按当前配置重新装配日志输出。"""
        self._setup_logging()
        self._logger.info(
            "Logging settings reloaded: path=%s level=%s",
            self._config_manager.get_log_path(),
            self._config_manager.get_log_level(),
        )
