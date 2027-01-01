"""管理端 Codex 模型探测，复用真实账号调度和响应观测。"""

from __future__ import annotations

import time
from typing import Any

from gevent import Timeout

from ..utils.local_time import now_local_datetime
from .codex_oauth_service import CodexOAuthService
from .codex_proxy_service import CodexProxyService
from .log_service import LogService
from .request_observation import RequestObservation


class CodexModelTestService:
    """直接测试目录中的单个目标，不参与映射选路。"""

    def __init__(self, oauth: CodexOAuthService, proxy: CodexProxyService, log_service: LogService):
        self._oauth = oauth
        self._proxy = proxy
        self._log_service = log_service

    def test_model(self, model: str, *, ip_address: str, desensitize: bool) -> dict[str, Any]:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("Model ID is required")
        model = model.strip()
        if not isinstance(desensitize, bool):
            raise ValueError("safe_desensitization_enabled must be a boolean")
        # 同名时优先文本，避免意外生成图片。
        image = not any(item["id"] == model for item in self._oauth.list_models()["models"])
        if image and not self._oauth.has_image_model(model):
            raise ValueError("Unknown Codex model ID")

        metrics: dict[str, Any] = {}
        observation = RequestObservation(
            metrics.update,
            started_at=time.perf_counter(),
            start_time=now_local_datetime(),
            request_model=model,
            ip_address=ip_address,
        )
        error = "Model test deadline exceeded"
        observation.activate()
        try:
            # 总时限覆盖账号切换与流式读取，独立于上游连接的读超时。
            with Timeout(1200, False):
                error = self._probe(model, image, ip_address, desensitize, observation)
        finally:
            observation.deactivate()
        if not error:
            self._log_service.log_request(**metrics)
        return {
            "requested_model": model,
            "available": not error,
            "first_token_latency_ms": None if error else metrics.get("first_token_latency_ms"),
            "tps": None if error else metrics.get("tps"),
            "response_model": metrics.get("response_model"),
            "error": error,
        }

    def _probe(
        self, model: str, image: bool, ip_address: str, desensitize: bool, observation: RequestObservation
    ) -> str | None:
        options = {
            "request_headers": {},
            "on_complete": observation.complete,
            "client_ip": ip_address,
            "force_safe_desensitization": desensitize,
        }
        if image:
            response, status, failure = self._proxy.proxy_image_request(
                {"model": model, "prompt": "A blue circle on a white background.", "quality": "low"},
                action="generate",
                **options,
            )
        else:
            response, status, failure = self._proxy.proxy_request(
                {"model": model, "messages": [{"role": "user", "content": "Count from 1 to 10."}], "stream": True},
                resolved_target_format="openai_chat",
                **options,
            )
        if response is None or failure or status >= 400:
            if response is not None:
                response.close()
            return (failure and failure.message) or f"Codex request failed (HTTP {status})"
        with response:
            # 图片已由代理校验，只收集用量，避免再次解析图片数据。
            if not image:
                observation.stream = True
                for chunk in response.iter_encoded():
                    observation.feed(chunk)
                if observation.error_type or not observation.terminal:
                    return observation.error_message or "Codex stream interrupted"
                if observation.first_at is None:
                    return "Upstream returned success but no valid model output"
            observation.finish("success", status_code=status)
        return None
