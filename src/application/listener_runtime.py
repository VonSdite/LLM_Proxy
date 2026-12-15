"""管理进程内的 HTTP 监听切换与连接排空。"""

import json
import time
from collections.abc import Iterator
from contextlib import contextmanager

import gevent
from gevent import socket
from gevent.event import Event
from gevent.lock import RLock
from gevent.pool import Pool
from gevent.pywsgi import WSGIHandler, WSGIServer

from ..presentation.cors import data_plane_cors_headers
from ..proxy_core.limits import UPSTREAM_START, ProxyInterrupted, ProxyLimits
from .proxy_gate import MODEL_PATHS, ProxyGate


class DrainingWSGIHandler(WSGIHandler):
    """旧监听的连接在当前响应完成后结束 keep-alive。"""

    _guard = None

    def _log_error(self, t, v, tb):
        """WSGI 的异常也交给应用异步日志，不在 Hub 线程写终端。"""
        if issubclass(t, gevent.GreenletExit):
            return
        gate = self.server.proxy_gate
        if gate is None:
            self.log_error("WSGI handler failed: %s: %s", t.__name__, v)
        else:
            gate.logger.error("WSGI handler failed", exc_info=(t, v, tb))

    def _reject(self, status: str, code: str, message: str) -> None:
        self.close_connection = True
        error = {
            "type": "overloaded_error" if status.startswith("503") else "timeout_error",
            "message": message,
            "code": code,
        }
        payload = {"error": error}
        if self.environ.get("PATH_INFO") == "/v1/messages":
            payload["type"] = "error"
        data = json.dumps(payload).encode("utf-8")
        headers = [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(data))),
            ("Connection", "close"),
            ("Vary", "Origin, Access-Control-Request-Method, Access-Control-Request-Headers"),
            *data_plane_cors_headers(self.environ).items(),
        ]
        if status.startswith("503"):
            headers.extend([("Retry-After", "1"), ("Access-Control-Expose-Headers", "Retry-After")])
        # 已拒绝的连接不等待慢客户端上传剩余正文。
        self.socket.settimeout(1)
        try:
            self.start_response(status, headers)
            self.write(data)
        finally:
            # pywsgi 收尾会尝试读完剩余正文，拒绝后只丢弃已经到达的数据。
            self.socket.setblocking(False)

    def run_application(self) -> None:
        gate = self.server.proxy_gate
        path = self.environ.get("PATH_INFO")
        if gate is None or self.command != "POST" or path not in MODEL_PATHS:
            super().run_application()
            return

        try:
            with gate.admit(self.socket) as guard:
                if guard is None:
                    self._reject("503 Service Unavailable", "proxy_overloaded", "Proxy concurrency limit reached")
                    return
                self._guard = guard
                self.environ[UPSTREAM_START] = guard.start_upstream
                super().run_application()
        except ProxyInterrupted as exc:
            self.close_connection = True
            if exc.cancelled:
                return
            gate.logger.warning("Proxy request timed out: path=%s reason=%s active=%d", path, exc.reason, gate.active)
            if not self.headers_sent:
                self._reject("504 Gateway Timeout", exc.reason, "Proxy request deadline exceeded")
        finally:
            if self._guard is not None and self._guard.state.interruption is not None:
                self.close_connection = True
            self._guard = None
            self.environ.pop(UPSTREAM_START, None)

    def write(self, data):
        if self._guard is not None and data:
            self._guard.first_response()
        super().write(data)

    def handle_one_response(self) -> None:
        try:
            super().handle_one_response()
        finally:
            if self.server.draining:
                self.close_connection = True


class ManagedWSGIServer(WSGIServer):
    draining = False
    handler_class = DrainingWSGIHandler
    proxy_gate: ProxyGate | None = None

    @classmethod
    def get_listener(cls, address, backlog=None, family=None):
        """显式释放绑定失败的 socket，避免反复保存时积累句柄。"""
        listener = socket.socket(family=family or socket.AF_INET)
        try:
            if cls.reuse_addr is not None:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, cls.reuse_addr)
            listener.bind(address)
            listener.listen(backlog if backlog is not None else cls.backlog)
            listener.setblocking(False)
            return listener
        except BaseException:
            listener.close()
            raise


class ListenerRuntime:
    """监听生命周期独立于单个 WSGIServer，切换不结束应用进程。"""

    def __init__(self, application, logger, limits: ProxyLimits | None = None):
        self._application = application
        self._logger = logger
        self._server: ManagedWSGIServer | None = None
        self._handlers = Pool()
        self._gate = ProxyGate(limits or ProxyLimits(), logger)
        self._monitor = None
        self._stopped = Event()
        self._lock = RLock()

    def _new_server(self, host: str, port: int) -> ManagedWSGIServer:
        # 访问记录由应用的异步日志负责，WSGI 默认同步写 stderr 会阻塞整个 Hub。
        server = ManagedWSGIServer(
            (host, port), self._application, spawn=self._handlers, log=None, error_log=self._logger
        )
        server.proxy_gate = self._gate
        return server

    def _watch_hub(self) -> None:
        """调度恢复后报告长时间停顿和当时负载。"""
        while True:
            start = time.monotonic()
            gevent.sleep(1)
            lag = time.monotonic() - start - 1
            self._gate.report_rejections()
            if lag >= 1:
                pool = gevent.get_hub().threadpool
                self._logger.warning(
                    "Event loop stalled: lag=%.3fs active_proxy=%d connections=%d io_tasks=%d workers=%d",
                    lag,
                    self._gate.active,
                    len(self._handlers),
                    len(pool),
                    pool.size,
                )

    def start(self, host: str, port: int) -> None:
        with self._lock:
            server = self._new_server(host, port)
            try:
                server.start()
            except BaseException:
                server.close()
                raise
            self._server = server
            self._stopped.clear()
            self._monitor = gevent.spawn(self._watch_hub)

    def wait(self) -> None:
        self._stopped.wait()

    @contextmanager
    def prepare(self, host: str, port: int) -> Iterator[bool]:
        """先绑定候选监听，配置提交成功后启用并排空旧监听。"""
        with self._lock:
            previous = self._server
            if previous is None:
                # 外部 WSGI 宿主负责监听时，仅保存配置并提示重启。
                yield False
                return
            if previous.address[:2] == (host, port):
                yield True
                return
            candidate = self._new_server(host, port)
            try:
                try:
                    candidate.init_socket()
                except OSError as exc:
                    self._logger.warning("Cannot bind listener %s:%s (errno=%s)", host, port, exc.errno)
                    raise ValueError("Cannot bind new listener; current listener is unchanged") from exc
                yield True
                candidate.start()
            except BaseException:
                candidate.close()
                raise
            self._server = candidate
            previous.draining = True
            # close 只停止监听，不调用 stop 杀死仍在输出的请求协程。
            previous.close()
            self._logger.info("HTTP listener switched to %s:%s", host, port)

    def close(self) -> None:
        with self._lock:
            if self._server is not None:
                self._server.close()
                self._server = None
            self._stopped.set()
        if self._monitor is not None:
            self._monitor.kill()
            self._monitor = None
        self._handlers.kill()
        self._gate.report_rejections()
