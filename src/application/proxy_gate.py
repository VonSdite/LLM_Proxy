"""推理请求的并发准入、期限及断开监测，生命周期覆盖 WSGI 响应迭代。"""

from __future__ import annotations

from contextlib import contextmanager

import gevent
from gevent import socket
from gevent.lock import BoundedSemaphore

from ..proxy_core.limits import ProxyInterrupted, ProxyLimits, ProxyRequestState, current_proxy_request

MODEL_PATHS = frozenset(
    {
        "/v1/chat/completions",
        "/v1/responses",
        "/v1/responses/compact",
        "/v1/messages",
        "/v1/images/generations",
        "/v1/images/edits",
    }
)


class ProxyGate:
    """同一服务的所有监听器共用计数器，已满时不排队。"""

    def __init__(self, limits: ProxyLimits, logger):
        self.limits = limits
        self.logger = logger
        self._slots = BoundedSemaphore(limits.max_concurrency)
        self._rejected = 0

    @property
    def active(self) -> int:
        return self.limits.max_concurrency - self._slots.counter

    def report_rejections(self) -> None:
        """监听器按周期汇总拒绝量，突发过载结束后也能看到完整计数。"""
        rejected, self._rejected = self._rejected, 0
        if rejected:
            self.logger.warning("Proxy capacity reached: limit=%d rejected=%d", self.limits.max_concurrency, rejected)

    @contextmanager
    def admit(self, client):
        if not self._slots.acquire(blocking=False):
            self._rejected += 1
            yield None
            return
        state = ProxyRequestState(self.limits)
        token = current_proxy_request.set(state)
        try:
            guard = RequestGuard(client, state)
            try:
                yield guard
            finally:
                guard.close()
        finally:
            current_proxy_request.reset(token)
            self._slots.release()


class RequestGuard:
    """监测单个请求；连接复用前取消所有计时器和读监听。"""

    def __init__(self, client, state: ProxyRequestState):
        self._owner = gevent.getcurrent()
        self._client = client
        self._watcher = None
        self._first = None
        self.state = state
        self._loop = gevent.get_hub().loop
        self._total = self._loop.timer(state.limits.total_timeout_seconds)
        self._total.start(self._interrupt, "proxy_total_timeout")

    def start_upstream(self, stream: bool) -> None:
        """仅在请求体已读完后观察对端，避免与 WSGI 读取请求正文争用。"""
        if self._watcher is not None:
            return
        if stream:
            self._first = self._loop.timer(self.state.limits.first_response_timeout_seconds)
            self._first.start(self._interrupt, "proxy_first_response_timeout")
        self._watcher = gevent.spawn(self._watch_peer)

    def _watch_peer(self) -> None:
        try:
            if self._client.recv(1, socket.MSG_PEEK):
                # 有后续 HTTP 请求排队，不取走数据，留给 WSGI 处理。
                return
        except OSError:
            pass
        # 从 Hub 进入目标协程，回调执行时再核对归属，不能取消复用连接上的新请求。
        self._loop.run_callback(self._interrupt, "client_disconnected")

    def _interrupt(self, reason: str) -> None:
        """超时和断连可能同时触发，第二次中断不能打断第一次中断的资源回收。"""
        if self._owner is None or self._owner.dead or self.state.interruption is not None:
            return
        # 客户端收到终止帧即可关闭连接。此时仍需结算账号与映射，保留总时限约束。
        if reason == "client_disconnected" and self.state.terminal_written:
            return
        self.state.interruption = reason
        if reason != "client_disconnected":
            # 总时限已到时，错误尾帧也不能无限等待下游接收。
            self._client.settimeout(1)
        if not self.state.cleaning:
            self._owner.throw(ProxyInterrupted(reason))

    def first_response(self) -> None:
        if self._first is not None:
            self._first.stop()
            self._first.close()
            self._first = None

    def close(self) -> None:
        self._owner = None
        self.first_response()
        self._total.stop()
        self._total.close()
        if self._watcher is not None:
            self._watcher.kill()
