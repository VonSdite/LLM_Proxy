from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import requests
from flask import Flask, Response

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.application.app_context import AppContext
from src.external import LLMProvider, StaticUpstreamResponse
from src.external.stream_probe import BufferedUpstreamResponse
from src.hooks import BaseHook, HookContext, HookErrorType
from src.presentation.proxy_controller import ProxyController
from src.services.proxy_service import ProxyErrorInfo, ProxyService


class FakeLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def _log(self, level: str, msg: str, *args) -> None:
        rendered = msg % args if args else msg
        self.records.append((level, rendered))

    def info(self, msg: str, *args) -> None:
        self._log("info", msg, *args)

    def warning(self, msg: str, *args) -> None:
        self._log("warning", msg, *args)

    def error(self, msg: str, *args) -> None:
        self._log("error", msg, *args)

    def debug(self, msg: str, *args) -> None:
        self._log("debug", msg, *args)

    def messages(self, level: str) -> list[str]:
        return [message for record_level, message in self.records if record_level == level]


class FakeConfigManager:
    def __init__(
        self,
        whitelist_enabled: bool = False,
        *,
        real_ip_enabled: bool = False,
        real_ip_header: str = "X-Forwarded-For",
    ) -> None:
        self._whitelist_enabled = whitelist_enabled
        self._real_ip_enabled = real_ip_enabled
        self._real_ip_header = real_ip_header

    def is_chat_whitelist_enabled(self) -> bool:
        return self._whitelist_enabled

    def is_llm_request_debug_enabled(self) -> bool:
        return False

    def is_real_client_ip_enabled(self) -> bool:
        return self._real_ip_enabled

    def get_real_client_ip_header(self) -> str:
        return self._real_ip_header


class FakeUserService:
    _UNSET = object()

    def __init__(
        self,
        *,
        user: dict[str, Any] | None | object = _UNSET,
        accessible_models: list[str] | None = None,
    ) -> None:
        self._user: dict[str, Any] | None = (
            {"username": "tester", "model_permissions": "*"}
            if user is self._UNSET
            else cast(dict[str, Any] | None, user)
        )
        self._accessible_models = None if accessible_models is None else list(accessible_models)
        self.ip_lookups: list[str] = []

    def get_user_by_ip(
        self,
        ip_address: str,
        require_whitelist_access: bool = True,
    ) -> dict[str, Any] | None:
        del require_whitelist_access
        self.ip_lookups.append(ip_address)
        return self._user

    def can_user_access_model(
        self,
        user: dict[str, Any] | None,
        model_name: str,
        available_models=None,
    ) -> bool:
        del user
        if self._accessible_models is None:
            return True
        return model_name in set(self._accessible_models)

    def get_accessible_models_for_user(
        self,
        user: dict[str, Any] | None,
        available_models=None,
    ) -> list[str]:
        del user
        if self._accessible_models is None:
            return list(available_models or [])
        if available_models is None:
            return list(self._accessible_models)
        available_set = set(available_models)
        return [model_name for model_name in self._accessible_models if model_name in available_set]


class FakeLogService:
    @staticmethod
    def log_request(
        request_model: str,
        response_model: str | None,
        total_tokens: int,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        start_time: Any = None,
        end_time: Any = None,
        ip_address: str | None = None,
        api_key_id: int | None = None,
    ) -> int | None:
        del (
            request_model,
            response_model,
            total_tokens,
            prompt_tokens,
            completion_tokens,
            start_time,
            end_time,
            ip_address,
            api_key_id,
        )
        return None


class FakeProviderManager:
    def __init__(self, provider: LLMProvider, *, hidden_models: tuple[str, ...] = ()) -> None:
        self._provider = provider
        self._hidden_models = set(hidden_models)

    def get_provider_for_model(self, model_name: str):
        model_names = set(self._provider.model_list)
        prefixed_model_names = {f"{self._provider.name}/{model}" for model in model_names}
        if model_name in model_names | prefixed_model_names:
            return self._provider
        return None

    def list_model_names(self) -> tuple[str, ...]:
        return tuple(f"{self._provider.name}/{model}" for model in self._provider.model_list)

    def list_visible_model_names(self) -> tuple[str, ...]:
        return tuple(
            f"{self._provider.name}/{model}" for model in self._provider.model_list if model not in self._hidden_models
        )

    def get_provider_view(self, provider_name: str):
        if provider_name != self._provider.name:
            return None
        return SimpleNamespace(
            name=self._provider.name,
            api=self._provider.api,
            transport=self._provider.transport,
            source_format=self._provider.source_format,
            target_formats=self._provider.target_formats,
            model_list=self._provider.model_list,
            proxy=self._provider.proxy,
            timeout_seconds=self._provider.timeout_seconds,
            max_retries=self._provider.max_retries,
            verify_ssl=self._provider.verify_ssl,
            hook=self._provider.hook,
        )


class StubProxyService:
    def __init__(self, proxy_result) -> None:
        self._proxy_result = proxy_result

    def proxy_request(self, *args, **kwargs):
        del args, kwargs
        return self._proxy_result


class RecordingProxyService:
    def __init__(self, proxy_result) -> None:
        self._proxy_result = proxy_result
        self.last_args: tuple[object, ...] | None = None
        self.last_kwargs: dict[str, object] | None = None

    def proxy_request(self, *args, **kwargs):
        self.last_args = args
        self.last_kwargs = kwargs
        return self._proxy_result


class CompletingProxyService(RecordingProxyService):
    def __init__(self, proxy_result, response_meta: dict[str, Any]) -> None:
        super().__init__(proxy_result)
        self._response_meta = response_meta

    def proxy_request(self, *args, **kwargs):
        result = super().proxy_request(*args, **kwargs)
        kwargs["on_complete"](dict(self._response_meta))
        return result


class RecordingLogService:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def log_request(self, **kwargs) -> int:
        self.calls.append(dict(kwargs))
        return len(self.calls)


class FakeCodexProxyService:
    def __init__(
        self,
        models: tuple[str, ...] = ("gpt-5",),
        proxy_result=None,
        image_models: tuple[str, ...] = ("gpt-image-2",),
        image_proxy_result=None,
    ) -> None:
        self._models = models
        self._proxy_result = proxy_result
        self._image_models = image_models
        self._image_proxy_result = image_proxy_result
        self.last_image_args: tuple[object, ...] | None = None
        self.last_image_kwargs: dict[str, object] | None = None

    def has_model(self, model_name: str) -> bool:
        return model_name in self._models

    def list_model_names(self) -> tuple[str, ...]:
        return self._models

    def has_image_model(self, model_name: str) -> bool:
        return model_name in self._image_models

    def list_image_model_names(self) -> tuple[str, ...]:
        return self._image_models

    def get_default_image_model(self) -> str:
        return self._image_models[0] if self._image_models else ""

    def proxy_request(self, *args, **kwargs):
        del args, kwargs
        if self._proxy_result is not None:
            return self._proxy_result
        return (
            None,
            503,
            ProxyErrorInfo(
                message="No available Codex OAuth account for model: gpt-5",
                status_code=503,
                error_type="upstream_error",
                error_code="codex_auth_unavailable",
            ),
        )

    def proxy_image_request(self, *args, **kwargs):
        self.last_image_args = args
        self.last_image_kwargs = kwargs
        if self._image_proxy_result is not None:
            return self._image_proxy_result
        return (
            None,
            503,
            ProxyErrorInfo(
                message="No available Codex OAuth account for image generation",
                status_code=503,
                error_type="upstream_error",
                error_code="codex_auth_unavailable",
            ),
        )


class FakeClaudeProxyService:
    def __init__(self, models: tuple[str, ...] = ("claude-sonnet-4-5",), proxy_result=None) -> None:
        self._models = models
        self._proxy_result = proxy_result

    def has_model(self, model_name: str) -> bool:
        return model_name in self._models

    def list_model_names(self) -> tuple[str, ...]:
        return self._models

    def proxy_request(self, *args, **kwargs):
        del args, kwargs
        if self._proxy_result is not None:
            return self._proxy_result
        return (
            None,
            503,
            ProxyErrorInfo(
                message="No available Claude OAuth account for model: claude-sonnet-4-5",
                status_code=503,
                error_type="upstream_error",
                error_code="claude_auth_unavailable",
            ),
        )


class ContextRecordingHook(BaseHook):
    def __init__(self) -> None:
        self.contexts: list[HookContext] = []

    def header_hook(self, ctx: HookContext, headers: dict[str, str]) -> dict[str, str]:
        self.contexts.append(ctx)
        return headers


class ProxyControllerErrorFormatTests(unittest.TestCase):
    def test_unrepresentable_tool_media_returns_400_before_upstream_request(self) -> None:
        cases = (
            (
                "/v1/chat/completions",
                "claude_chat",
                {
                    "messages": [
                        {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {"id": "call_0", "type": "function", "function": {"name": "read", "arguments": "{}"}}
                            ],
                        },
                        {
                            "role": "tool",
                            "tool_call_id": "call_0",
                            "content": [{"type": "file", "file": {"file_id": "file-1"}}],
                        },
                    ]
                },
            ),
            (
                "/v1/responses",
                "openai_chat",
                {
                    "input": [
                        {"type": "function_call", "call_id": "call_0", "name": "read", "arguments": "{}"},
                        {
                            "type": "function_call_output",
                            "call_id": "call_0",
                            "output": [{"type": "input_file", "file_url": "https://example.com/a.pdf"}],
                        },
                    ]
                },
            ),
            (
                "/v1/messages",
                "openai_chat",
                {
                    "max_tokens": 100,
                    "messages": [
                        {
                            "role": "assistant",
                            "content": [{"type": "tool_use", "id": "call_0", "name": "read", "input": {}}],
                        },
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "call_0",
                                    "content": [
                                        {
                                            "type": "document",
                                            "source": {"type": "url", "url": "https://example.com/a.pdf"},
                                        }
                                    ],
                                }
                            ],
                        },
                    ],
                },
            ),
        )
        for route, source_format, body in cases:
            with self.subTest(route=route):
                provider = LLMProvider(
                    name="demo",
                    api="https://example.com/v1/chat/completions",
                    source_format=source_format,
                    model_list=("model",),
                    target_formats=("openai_chat", "openai_responses", "claude_chat"),
                    max_retries=1,
                )
                app = Flask(__name__)
                ctx = AppContext(
                    logger=FakeLogger(),
                    config_manager=FakeConfigManager(),
                    root_path=Path(__file__).resolve().parents[1],
                    flask_app=app,
                )
                proxy_service = ProxyService(ctx)
                ProxyController(ctx, proxy_service, FakeUserService(), FakeLogService(), FakeProviderManager(provider))
                with patch.object(proxy_service, "_open_upstream_response") as open_mock:
                    response = app.test_client().post(route, json={"model": "demo/model", **body})
                    open_mock.assert_not_called()
                self.assertEqual(400, response.status_code)
                self.assertEqual("invalid_request_error", response.get_json()["error"]["type"])
                self.assertIn("unsupported or missing media source", response.get_json()["error"]["message"])

    def test_list_models_includes_provider_protocol_metadata(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/responses",
            transport="http",
            source_format="openai_responses",
            target_formats=("openai_responses",),
            model_list=("gpt-5-codex",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService((None, 200, None)),
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().get("/v1/models")

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            {
                "object": "list",
                "data": [
                    {
                        "id": "demo/gpt-5-codex",
                        "object": "model",
                        "owned_by": "demo",
                        "provider_name": "demo",
                        "source_format": "openai_responses",
                        "target_formats": ["openai_responses"],
                    }
                ],
            },
            response.get_json(),
        )

    def test_list_models_hides_provider_model_without_disabling_route(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("visible", "hidden"),
        )
        provider_manager = FakeProviderManager(provider, hidden_models=("hidden",))
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService((None, 200, None)),
            FakeUserService(),
            FakeLogService(),
            provider_manager,
        )

        response = app.test_client().get("/v1/models")

        self.assertEqual(200, response.status_code)
        self.assertEqual(["demo/visible"], [item["id"] for item in response.get_json()["data"]])
        self.assertIs(provider, provider_manager.get_provider_for_model("demo/hidden"))

    def test_list_models_includes_codex_models_without_provider_prefix(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("regular",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService((None, 200, None)),
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
            codex_proxy_service=FakeCodexProxyService(("gpt-5",)),
        )

        response = app.test_client().get("/v1/models")
        payload = response.get_json()

        self.assertEqual(200, response.status_code)
        model_ids = [item["id"] for item in payload["data"]]
        self.assertIn("demo/regular", model_ids)
        self.assertIn("gpt-5", model_ids)
        self.assertIn("gpt-image-2", model_ids)
        codex_entry = next(item for item in payload["data"] if item["id"] == "gpt-5")
        self.assertEqual("codex", codex_entry["provider_name"])
        self.assertEqual("openai_responses", codex_entry["source_format"])
        image_entry = next(item for item in payload["data"] if item["id"] == "gpt-image-2")
        self.assertEqual("codex", image_entry["provider_name"])
        self.assertEqual(["openai_images"], image_entry["target_formats"])
        self.assertEqual(["image_generation"], image_entry["capabilities"])

    def test_list_models_includes_claude_oauth_models_without_provider_prefix(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("regular",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService((None, 200, None)),
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
            claude_proxy_service=FakeClaudeProxyService(("claude-sonnet-4-5",)),
        )

        response = app.test_client().get("/v1/models")
        payload = response.get_json()

        self.assertEqual(200, response.status_code)
        model_ids = [item["id"] for item in payload["data"]]
        self.assertIn("demo/regular", model_ids)
        self.assertIn("claude-sonnet-4-5", model_ids)
        claude_entry = next(item for item in payload["data"] if item["id"] == "claude-sonnet-4-5")
        self.assertEqual("claude", claude_entry["provider_name"])
        self.assertEqual("claude_chat", claude_entry["source_format"])

    def test_images_generations_uses_default_codex_image_model(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("regular",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        codex_proxy_service = FakeCodexProxyService(
            image_proxy_result=(
                Response(
                    b'{"created":1770000000,"data":[]}',
                    status=200,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                ),
                200,
                None,
            )
        )
        ProxyController(
            ctx,
            StubProxyService((None, 200, None)),
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
            codex_proxy_service=codex_proxy_service,
        )

        response = app.test_client().post("/v1/images/generations", json={"prompt": "draw"})

        self.assertEqual(200, response.status_code)
        self.assertEqual({"created": 1770000000, "data": []}, response.get_json())
        self.assertIsNotNone(codex_proxy_service.last_image_args)
        request_data = codex_proxy_service.last_image_args[0]
        self.assertEqual("gpt-image-2", request_data["model"])  # type: ignore[index]
        self.assertEqual("generate", codex_proxy_service.last_image_kwargs["action"])  # type: ignore[index]

    def test_list_models_filters_to_models_allowed_for_whitelisted_user(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1", "gpt-4.1-mini"),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(whitelist_enabled=True),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService((None, 200, None)),
            FakeUserService(accessible_models=["demo/gpt-4.1-mini"]),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().get("/v1/models", environ_base={"REMOTE_ADDR": "127.0.0.1"})

        self.assertEqual(200, response.status_code)
        payload = response.get_json()
        self.assertEqual(["demo/gpt-4.1-mini"], [item["id"] for item in payload["data"]])

    def test_list_models_rejects_non_whitelisted_ip_when_whitelist_enabled(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(whitelist_enabled=True),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService((None, 200, None)),
            FakeUserService(user=None),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().get("/v1/models", environ_base={"REMOTE_ADDR": "127.0.0.1"})

        self.assertEqual(403, response.status_code)
        self.assertEqual("ip_not_whitelisted", response.get_json()["error"]["code"])

    def test_chat_completions_rejects_model_not_allowed_for_whitelisted_user(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1", "gpt-4.1-mini"),
        )
        logger = FakeLogger()
        app = Flask(__name__)
        ctx = AppContext(
            logger=logger,
            config_manager=FakeConfigManager(whitelist_enabled=True),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService((None, 200, None)),
            FakeUserService(accessible_models=["demo/gpt-4.1-mini"]),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/chat/completions",
            json={"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": "hi"}]},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(403, response.status_code)
        self.assertEqual("model_not_allowed", response.get_json()["error"]["code"])
        self.assertTrue(any("is not allowed to access model=demo/gpt-4.1" in msg for msg in logger.messages("warning")))

    def test_chat_completions_uses_configured_real_ip_header_when_enabled(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(
                whitelist_enabled=True,
                real_ip_enabled=True,
                real_ip_header="X-Real-IP",
            ),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        proxy_service = RecordingProxyService(
            (
                app.response_class(
                    '{"id":"chatcmpl_1","object":"chat.completion"}',
                    status=200,
                    mimetype="application/json",
                ),
                200,
                None,
            )
        )
        user_service = FakeUserService()
        ProxyController(
            ctx,
            proxy_service,
            user_service,
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/chat/completions",
            json={"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Real-IP": "203.0.113.20"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual(["203.0.113.20"], user_service.ip_lookups)
        self.assertIsNotNone(proxy_service.last_kwargs)
        assert proxy_service.last_kwargs is not None
        self.assertEqual("203.0.113.20", proxy_service.last_kwargs["client_ip"])

    def test_chat_completions_ignores_real_ip_header_when_disabled(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(whitelist_enabled=True, real_ip_enabled=False),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        proxy_service = RecordingProxyService(
            (
                app.response_class(
                    '{"id":"chatcmpl_1","object":"chat.completion"}',
                    status=200,
                    mimetype="application/json",
                ),
                200,
                None,
            )
        )
        user_service = FakeUserService()
        ProxyController(
            ctx,
            proxy_service,
            user_service,
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/chat/completions",
            json={"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"X-Forwarded-For": "203.0.113.20"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual(["127.0.0.1"], user_service.ip_lookups)
        self.assertIsNotNone(proxy_service.last_kwargs)
        assert proxy_service.last_kwargs is not None
        self.assertEqual("127.0.0.1", proxy_service.last_kwargs["client_ip"])

    def test_chat_completions_drops_downstream_authorization_before_proxy_service(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        proxy_service = RecordingProxyService(
            (
                app.response_class(
                    '{"id":"chatcmpl_1","object":"chat.completion"}',
                    status=200,
                    mimetype="application/json",
                ),
                200,
                None,
            )
        )
        ProxyController(
            ctx,
            proxy_service,
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/chat/completions",
            json={"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": "hi"}]},
            headers={
                "Authorization": "Bearer downstream-token",
                "X-API-Key": "downstream-token",
            },
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(200, response.status_code)
        self.assertIsNotNone(proxy_service.last_args)
        assert proxy_service.last_args is not None
        forwarded_headers = proxy_service.last_args[2]
        self.assertIsInstance(forwarded_headers, dict)
        self.assertNotIn("Authorization", forwarded_headers)
        forwarded_api_key = next(value for key, value in forwarded_headers.items() if key.lower() == "x-api-key")
        self.assertEqual("downstream-token", forwarded_api_key)

    def test_chat_completions_returns_openai_style_error_payload_for_upstream_failures(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
        )
        logger = FakeLogger()
        app = Flask(__name__)
        ctx = AppContext(
            logger=logger,
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService(
                (
                    None,
                    502,
                    ProxyErrorInfo(
                        message="HTTP upstream request failed after 2 attempts: dial tcp timeout",
                        status_code=502,
                        error_type="upstream_error",
                        error_code="upstream_request_failed",
                    ),
                )
            ),
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/chat/completions",
            json={"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": "hi"}]},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(502, response.status_code)
        self.assertEqual(
            {
                "error": {
                    "message": "HTTP upstream request failed after 2 attempts: dial tcp timeout",
                    "type": "upstream_error",
                    "param": None,
                    "code": "upstream_request_failed",
                }
            },
            response.get_json(),
        )
        self.assertTrue(
            any(
                "upstream_error=HTTP upstream request failed after 2 attempts: dial tcp timeout" in msg
                for msg in logger.messages("error")
            )
        )

    def test_codex_proxy_warning_error_includes_confirmation_url(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
        )
        confirmation_url = "http://114.114.114.114:9421/proxycontrolwarn/httpwarning_3355.html?ori_url=demo"
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService((None, 200, None)),
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
            codex_proxy_service=FakeCodexProxyService(
                ("gpt-5",),
                (
                    None,
                    511,
                    ProxyErrorInfo(
                        message=f"Network proxy confirmation required: {confirmation_url}",
                        status_code=511,
                        error_type="upstream_error",
                        error_code="proxy_warning_required",
                        details={"confirmation_url": confirmation_url, "upstream_status": 302},
                    ),
                ),
            ),
        )

        response = app.test_client().post(
            "/v1/chat/completions",
            json={"model": "gpt-5", "messages": [{"role": "user", "content": "hi"}]},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        payload = response.get_json()

        self.assertEqual(511, response.status_code)
        self.assertEqual("proxy_warning_required", payload["error"]["code"])
        self.assertEqual(confirmation_url, payload["error"]["details"]["confirmation_url"])
        self.assertEqual(302, payload["error"]["details"]["upstream_status"])

    def test_claude_oauth_model_routes_to_claude_proxy(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService((None, 200, None)),
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
            claude_proxy_service=FakeClaudeProxyService(
                ("claude-sonnet-4-5",),
                (
                    None,
                    503,
                    ProxyErrorInfo(
                        message="No available Claude OAuth account for model: claude-sonnet-4-5",
                        status_code=503,
                        error_type="upstream_error",
                        error_code="claude_auth_unavailable",
                    ),
                ),
            ),
        )

        response = app.test_client().post(
            "/v1/chat/completions",
            json={"model": "claude-sonnet-4-5", "messages": [{"role": "user", "content": "hi"}]},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        payload = response.get_json()

        self.assertEqual(503, response.status_code)
        self.assertEqual("claude_auth_unavailable", payload["error"].get("code"))

    def test_responses_route_resolves_target_format_from_route(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
            target_formats=("openai_chat",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        proxy_service = RecordingProxyService(
            (
                app.response_class(
                    '{"id":"resp_1","object":"response"}',
                    status=200,
                    mimetype="application/json",
                ),
                200,
                None,
            )
        )
        ProxyController(
            ctx,
            proxy_service,
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/responses",
            json={"model": "demo/gpt-4.1", "input": "hi"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(200, response.status_code)
        self.assertIsNotNone(proxy_service.last_kwargs)
        assert proxy_service.last_kwargs is not None
        self.assertEqual("openai_responses", proxy_service.last_kwargs["resolved_target_format"])

    def test_text_completion_logs_cache_usage_metadata(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/responses",
            source_format="openai_responses",
            model_list=("gpt-5.2",),
            target_formats=("openai_responses",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        proxy_service = CompletingProxyService(
            (
                app.response_class(
                    '{"id":"resp_1","object":"response"}',
                    status=200,
                    mimetype="application/json",
                ),
                200,
                None,
            ),
            {
                "response_model": "gpt-5.2",
                "total_tokens": 15,
                "prompt_tokens": 12,
                "completion_tokens": 3,
                "usage_status": "known",
                "cache_read_input_tokens": 4,
                "cache_creation_input_tokens": 2,
                "cache_usage_status": "known",
            },
        )
        log_service = RecordingLogService()
        ProxyController(
            ctx,
            proxy_service,
            FakeUserService(),
            log_service,
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/responses",
            json={"model": "demo/gpt-5.2", "input": "hi"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual(1, len(log_service.calls))
        self.assertEqual(4, log_service.calls[0]["cache_read_input_tokens"])
        self.assertEqual(2, log_service.calls[0]["cache_creation_input_tokens"])
        self.assertEqual("known", log_service.calls[0]["cache_usage_status"])

    def test_responses_route_allows_openai_responses_target(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
            target_formats=("openai_responses",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService(
                (
                    app.response_class(
                        '{"id":"resp_1","object":"response"}',
                        status=200,
                        mimetype="application/json",
                    ),
                    200,
                    None,
                )
            ),
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/responses",
            json={"model": "demo/gpt-4.1", "input": "hi"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual('{"id":"resp_1","object":"response"}', response.get_data(as_text=True))

    def test_chat_route_resolves_target_format_from_route(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
            target_formats=("claude_chat",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        proxy_service = RecordingProxyService(
            (
                app.response_class(
                    '{"id":"chatcmpl_1","object":"chat.completion"}',
                    status=200,
                    mimetype="application/json",
                ),
                200,
                None,
            )
        )
        ProxyController(
            ctx,
            proxy_service,
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/chat/completions",
            json={"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": "hi"}]},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(200, response.status_code)
        self.assertIsNotNone(proxy_service.last_kwargs)
        assert proxy_service.last_kwargs is not None
        self.assertEqual("openai_chat", proxy_service.last_kwargs["resolved_target_format"])

    def test_responses_route_allows_openai_responses_target_on_responses_provider(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/responses",
            model_list=("gpt-5.2",),
            target_formats=("openai_responses",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService(
                (
                    app.response_class(
                        '{"id":"resp_1","object":"response"}',
                        status=200,
                        mimetype="application/json",
                    ),
                    200,
                    None,
                )
            ),
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/responses",
            json={"model": "demo/gpt-5.2", "input": "hi"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual('{"id":"resp_1","object":"response"}', response.get_data(as_text=True))

    def test_messages_route_resolves_target_format_from_route(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
            target_formats=("openai_chat",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        proxy_service = RecordingProxyService(
            (
                app.response_class(
                    '{"id":"msg_1","type":"message"}',
                    status=200,
                    mimetype="application/json",
                ),
                200,
                None,
            )
        )
        ProxyController(
            ctx,
            proxy_service,
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/messages",
            json={"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(200, response.status_code)
        self.assertIsNotNone(proxy_service.last_kwargs)
        assert proxy_service.last_kwargs is not None
        self.assertEqual("claude_chat", proxy_service.last_kwargs["resolved_target_format"])

    def test_messages_route_allows_claude_target(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/messages",
            model_list=("claude-sonnet-4-5",),
            target_formats=("claude_chat",),
        )
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService(
                (
                    app.response_class(
                        '{"id":"msg_1","type":"message"}',
                        status=200,
                        mimetype="application/json",
                    ),
                    200,
                    None,
                )
            ),
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/messages",
            json={
                "model": "demo/claude-sonnet-4-5",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            },
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual('{"id":"msg_1","type":"message"}', response.get_data(as_text=True))

    def test_messages_route_returns_claude_style_error_payload_for_upstream_failures(self) -> None:
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/messages",
            model_list=("claude-sonnet-4-5",),
            target_formats=("claude_chat",),
        )
        logger = FakeLogger()
        app = Flask(__name__)
        ctx = AppContext(
            logger=logger,
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        ProxyController(
            ctx,
            StubProxyService(
                (
                    None,
                    502,
                    ProxyErrorInfo(
                        message="Upstream Claude request failed: overloaded",
                        status_code=502,
                        error_type="api_error",
                        error_code="upstream_overloaded",
                    ),
                )
            ),
            FakeUserService(),
            FakeLogService(),
            FakeProviderManager(provider),
        )

        response = app.test_client().post(
            "/v1/messages",
            json={
                "model": "demo/claude-sonnet-4-5",
                "max_tokens": 256,
                "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            },
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )

        self.assertEqual(502, response.status_code)
        self.assertEqual(
            {
                "type": "error",
                "error": {
                    "type": "api_error",
                    "message": "Upstream Claude request failed: overloaded",
                },
            },
            response.get_json(),
        )
        self.assertTrue(
            any("upstream_error=Upstream Claude request failed: overloaded" in msg for msg in logger.messages("error"))
        )


class ProxyServiceErrorLoggingTests(unittest.TestCase):
    def test_proxy_service_logs_upstream_error_payload(self) -> None:
        logger = FakeLogger()
        ctx = AppContext(
            logger=logger,
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=Flask(__name__),
        )
        service = ProxyService(ctx)
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
            max_retries=1,
        )
        upstream_response = BufferedUpstreamResponse(
            StaticUpstreamResponse(
                status_code=429,
                headers={"Content-Type": "application/json"},
            ),
            b'{"error":{"message":"Rate limit reached","type":"rate_limit_error","code":"rate_limit_exceeded"}}',
        )
        service._open_upstream_response = lambda *args, **kwargs: (upstream_response, False, 429)  # type: ignore[method-assign]

        response, status_code, failure_info = service.proxy_request(
            provider,
            {"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": "hi"}]},
            {},
        )

        self.assertIsNone(failure_info)
        self.assertEqual(429, status_code)
        self.assertIsNotNone(response)
        assert response is not None
        self.assertIn("Rate limit reached", response.get_data(as_text=True))
        self.assertTrue(
            any(
                "Rate limit reached (type=rate_limit_error, code=rate_limit_exceeded)" in msg
                for msg in logger.messages("warning")
            )
        )


class ProxyObservationIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=self.app,
        )
        self.provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
            max_retries=2,
        )
        self.service = ProxyService(self.ctx)
        self.logs = RecordingLogService()
        ProxyController(self.ctx, self.service, FakeUserService(), self.logs, FakeProviderManager(self.provider))
        self.client = self.app.test_client()

    def test_retry_then_success_records_one_final_request(self):
        attempts = [
            ProxyServiceRetryHookContextTests._chat_completion_response(429, b'{"error":{"message":"limited"}}'),
            ProxyServiceRetryHookContextTests._success_response(),
        ]
        with patch.object(self.service, "_open_upstream_response", side_effect=attempts) as opened:
            response = self.client.post(
                "/v1/chat/completions",
                json={
                    "model": "demo/gpt-4.1",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        response.close()
        self.assertEqual(200, response.status_code, response.get_data(as_text=True))
        self.assertEqual(2, opened.call_count)
        self.assertEqual(1, len(self.logs.calls))
        self.assertEqual("success", self.logs.calls[0]["outcome"])
        self.assertIsNone(self.logs.calls[0]["error_message"])
        self.assertEqual(2, self.logs.calls[0]["total_tokens"])
        self.assertEqual(
            round(self.logs.calls[0]["completion_tokens"] * 1000 / self.logs.calls[0]["duration_ms"], 2),
            self.logs.calls[0]["tps"],
        )

    def test_retry_exhaustion_records_one_failure(self):
        with patch.object(self.service, "_open_upstream_response", side_effect=requests.exceptions.Timeout("timeout")):
            response = self.client.post(
                "/v1/chat/completions",
                json={
                    "model": "demo/gpt-4.1",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        response.close()
        self.assertGreaterEqual(response.status_code, 400)
        self.assertEqual(1, len(self.logs.calls))
        self.assertEqual("error", self.logs.calls[0]["outcome"])
        self.assertEqual(response.get_json()["error"]["message"], self.logs.calls[0]["error_message"])
        self.assertIn("timeout", self.logs.calls[0]["error_message"])
        self.assertEqual("unknown", self.logs.calls[0]["usage_status"])

    def test_stream_error_and_disconnect_are_recorded_once(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                self.logs.calls.clear()
                chunks = iter(
                    [
                        b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
                        b'data: {"error":{"message":"failed"}}\n\n' if fail else b"data: [DONE]\n\n",
                    ]
                )
                upstream = Response(chunks, content_type="text/event-stream")
                with patch.object(self.service, "proxy_request", return_value=(upstream, 200, None)):
                    response = self.client.post(
                        "/v1/chat/completions",
                        json={
                            "model": "demo/gpt-4.1",
                            "messages": [],
                            "stream": True,
                        },
                        buffered=False,
                    )
                    if fail:
                        self.assertIn(b"failed", response.get_data())
                    response.close()
                self.assertEqual(1, len(self.logs.calls))
                self.assertEqual("error" if fail else "cancelled", self.logs.calls[0]["outcome"])
                self.assertEqual("failed" if fail else None, self.logs.calls[0]["error_message"])


class ProxyServiceRetryHookContextTests(unittest.TestCase):
    def _build_service(self) -> ProxyService:
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=FakeConfigManager(),
            root_path=Path(__file__).resolve().parents[1],
            flask_app=Flask(__name__),
        )
        return ProxyService(ctx)

    @staticmethod
    def _chat_completion_response(status_code: int, body: bytes) -> tuple[BufferedUpstreamResponse, bool, int]:
        response = BufferedUpstreamResponse(
            StaticUpstreamResponse(
                status_code=status_code,
                headers={"Content-Type": "application/json"},
            ),
            body,
        )
        return response, False, status_code

    @staticmethod
    def _success_response() -> tuple[BufferedUpstreamResponse, bool, int]:
        return ProxyServiceRetryHookContextTests._chat_completion_response(
            200,
            (
                b'{"id":"chatcmpl_1","object":"chat.completion","created":123,"model":"gpt-4.1",'
                b'"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}'
            ),
        )

    def test_hook_sees_previous_retryable_status_code_on_next_attempt(self) -> None:
        service = self._build_service()
        hook = ContextRecordingHook()
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
            hook=hook,
            max_retries=2,
        )
        attempts = iter(
            [
                self._chat_completion_response(
                    429,
                    b'{"error":{"message":"Rate limit reached","type":"rate_limit_error","code":"rate_limit_exceeded"}}',
                ),
                self._success_response(),
            ]
        )
        service._open_upstream_response = lambda *args, **kwargs: next(attempts)  # type: ignore[method-assign]

        response, status_code, failure_info = service.proxy_request(
            provider,
            {"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": "hi"}]},
            {},
        )

        self.assertIsNone(failure_info)
        self.assertEqual(200, status_code)
        self.assertIsNotNone(response)
        self.assertEqual(2, len(hook.contexts))
        self.assertIsNone(hook.contexts[0].last_status_code)
        self.assertIsNone(hook.contexts[0].last_error_type)
        self.assertEqual(429, hook.contexts[1].last_status_code)
        self.assertIsNone(hook.contexts[1].last_error_type)

    def test_hook_sees_timeout_error_type_on_next_attempt(self) -> None:
        service = self._build_service()
        hook = ContextRecordingHook()
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
            hook=hook,
            max_retries=2,
        )
        calls = {"count": 0}

        def stub_open_upstream_response(*args, **kwargs):
            del args, kwargs
            if calls["count"] == 0:
                calls["count"] += 1
                raise requests.exceptions.Timeout("timed out")
            return self._success_response()

        service._open_upstream_response = stub_open_upstream_response  # type: ignore[method-assign]

        response, status_code, failure_info = service.proxy_request(
            provider,
            {"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": "hi"}]},
            {},
        )

        self.assertIsNone(failure_info)
        self.assertEqual(200, status_code)
        self.assertIsNotNone(response)
        self.assertEqual(2, len(hook.contexts))
        self.assertIsNone(hook.contexts[1].last_status_code)
        self.assertEqual(HookErrorType.TIMEOUT, hook.contexts[1].last_error_type)

    def test_hook_sees_connection_error_type_on_next_attempt(self) -> None:
        service = self._build_service()
        hook = ContextRecordingHook()
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
            hook=hook,
            max_retries=2,
        )
        calls = {"count": 0}

        def stub_open_upstream_response(*args, **kwargs):
            del args, kwargs
            if calls["count"] == 0:
                calls["count"] += 1
                raise requests.exceptions.ConnectionError("connection lost")
            return self._success_response()

        service._open_upstream_response = stub_open_upstream_response  # type: ignore[method-assign]

        response, status_code, failure_info = service.proxy_request(
            provider,
            {"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": "hi"}]},
            {},
        )

        self.assertIsNone(failure_info)
        self.assertEqual(200, status_code)
        self.assertIsNotNone(response)
        self.assertEqual(2, len(hook.contexts))
        self.assertIsNone(hook.contexts[1].last_status_code)
        self.assertEqual(HookErrorType.CONNECTION_ERROR, hook.contexts[1].last_error_type)

    def test_non_retryable_status_does_not_trigger_second_attempt(self) -> None:
        service = self._build_service()
        hook = ContextRecordingHook()
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("gpt-4.1",),
            hook=hook,
            max_retries=2,
        )
        attempts = iter(
            [
                self._chat_completion_response(
                    401,
                    b'{"error":{"message":"Unauthorized","type":"invalid_request_error","code":"invalid_api_key"}}',
                )
            ]
        )
        service._open_upstream_response = lambda *args, **kwargs: next(attempts)  # type: ignore[method-assign]

        response, status_code, failure_info = service.proxy_request(
            provider,
            {"model": "demo/gpt-4.1", "messages": [{"role": "user", "content": "hi"}]},
            {},
        )

        self.assertIsNone(failure_info)
        self.assertEqual(401, status_code)
        self.assertIsNotNone(response)
        self.assertEqual(1, len(hook.contexts))
        self.assertIsNone(hook.contexts[0].last_status_code)
        self.assertIsNone(hook.contexts[0].last_error_type)


if __name__ == "__main__":
    unittest.main()
