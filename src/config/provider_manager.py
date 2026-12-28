#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Provider 管理器：负责加载配置、构建运行时对象并暴露只读注册表接口。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from ..application.app_context import AppContext, Logger
from ..external import LLMProvider
from .provider_config import ProviderConfigSchema, ProviderRuntimeView, RuntimeProviderSpec
from .provider_runtime_factory import ProviderRuntimeFactory


@dataclass(frozen=True)
class _ProviderRegistry:
    """发布后只读，路由与目录来自同一批 Provider。"""

    by_model: dict[str, LLMProvider]
    views: dict[str, ProviderRuntimeView]
    model_names: tuple[str, ...]
    visible_model_names: tuple[str, ...]


class ProviderManager:
    """管理模型到 provider 的运行时映射关系。"""

    def __init__(self, ctx: AppContext, runtime_factory: ProviderRuntimeFactory | None = None):
        self._logger: Logger = ctx.logger
        self._runtime_factory = runtime_factory or ProviderRuntimeFactory(ctx)
        self._registry = _ProviderRegistry({}, {}, (), ())

    def load_providers(self, providers_config: Sequence[ProviderConfigSchema]) -> None:
        """构建 Hook 时可能让出执行权，完整构建成功后一次替换注册表。"""
        by_model: dict[str, LLMProvider] = {}
        views: dict[str, ProviderRuntimeView] = {}
        visible: set[str] = set()
        self._runtime_factory.clear_cache()
        for provider_cfg in providers_config:
            self._load_provider(provider_cfg, by_model, views, visible)
        self._registry = _ProviderRegistry(by_model, views, tuple(sorted(by_model)), tuple(sorted(visible)))

    def get_provider_for_model(self, model_name: str) -> LLMProvider | None:
        """按模型 key 查询运行时 provider。"""
        return self._registry.by_model.get(model_name)

    def list_model_names(self) -> tuple[str, ...]:
        """返回当前已注册的模型 key 列表。"""
        return self._registry.model_names

    def list_visible_model_names(self) -> tuple[str, ...]:
        """返回允许通过下游模型目录公开的模型 key 列表。"""
        return self._registry.visible_model_names

    def get_provider_view(self, provider_name: str) -> ProviderRuntimeView | None:
        """按 provider 名称返回只读运行时视图。"""
        return self._registry.views.get(str(provider_name).strip())

    def list_provider_views(self) -> tuple[ProviderRuntimeView, ...]:
        """返回所有 provider 的只读运行时视图。"""
        views = self._registry.views
        return tuple(views[name] for name in sorted(views))

    def has_model(self, model_name: str) -> bool:
        """判断模型 key 是否已注册。"""
        return model_name in self._registry.by_model

    def _load_provider(
        self,
        config: ProviderConfigSchema,
        by_model: dict[str, LLMProvider],
        views: dict[str, ProviderRuntimeView],
        visible: set[str],
    ) -> None:
        """加载单个 provider，并注册其模型映射。"""
        spec = RuntimeProviderSpec.from_schema(config)
        if spec.name in views:
            raise ValueError(f"Duplicate provider name detected: {spec.name}")

        if not spec.enabled:
            self._logger.info("Provider '%s' disabled: skipped runtime registration", spec.name)
            return

        if not spec.model_list:
            self._logger.warning("Provider '%s' skipped: model_list is empty", spec.name)
            return

        provider = self._runtime_factory.build_provider_from_spec(spec)
        views[spec.name] = ProviderRuntimeView.from_spec(
            spec,
            legacy_api_key=bool(spec.api_key) and spec.auth_group is None,
        )

        hidden_models = set(spec.hidden_model_list)
        for model in spec.model_list:
            model_key = f"{spec.name}/{model}"
            if model_key in by_model:
                raise ValueError(f"Duplicate provider model mapping detected: {model_key}")
            by_model[model_key] = provider
            if model not in hidden_models:
                visible.add(model_key)

        self._logger.info(
            "Loaded provider: %s, models: %s, auth_group=%s",
            spec.name,
            list(spec.model_list),
            spec.auth_group or "<none>",
        )
