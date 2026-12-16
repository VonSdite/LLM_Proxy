"""推理请求的资源边界，管理请求不占用推理槽位。"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields
from typing import Any

UPSTREAM_START = "llm_proxy.upstream_start"


@dataclass(frozen=True)
class ProxyLimits:
    """同一进程的所有推理入口共享配置。"""

    max_concurrency: int = 128
    first_response_timeout_seconds: int = 300
    total_timeout_seconds: int = 1800
    max_stream_event_bytes: int = 16 * 1024 * 1024

    @classmethod
    def from_mapping(cls, values: Any) -> ProxyLimits:
        if not isinstance(values, dict):
            raise ValueError("proxy_limits must be a mapping")
        config = {}
        for field in fields(cls):
            value = values.get(field.name, field.default)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"proxy_limits.{field.name} must be a positive integer")
            config[field.name] = value
        return cls(**config)


DEFAULT_LIMITS = ProxyLimits()


class ProxyInterrupted(BaseException):
    """只在当前请求的协作等待点中止，跳过上游重试及模型目标切换。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason
        self.cancelled = reason == "client_disconnected"


@dataclass
class ProxyRequestState:
    """请求协程和 Hub 共享一次中断状态，清理临界区结束后再抛出中断。"""

    limits: ProxyLimits
    cleaning: bool = False
    terminal_written: bool = False
    interruption: str | None = None


current_proxy_request: ContextVar[ProxyRequestState | None] = ContextVar("proxy_request", default=None)


@contextmanager
def protect_proxy_cleanup():
    """保护并发名额归还和结果入库，嵌套调用只在最外层交付一次中断。"""
    state = current_proxy_request.get()
    if state is None or state.cleaning or state.interruption is not None:
        yield
        return
    state.cleaning = True
    try:
        yield
    finally:
        state.cleaning = False
    if state.interruption is not None:
        raise ProxyInterrupted(state.interruption)
