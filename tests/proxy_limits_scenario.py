"""真实 gevent 监听器下验证过载、取消及上游不结束的场景。"""

from gevent import monkey

monkey.patch_all()


def main() -> None:
    import json
    import sys
    import tempfile
    from pathlib import Path

    import gevent
    import requests
    import yaml
    from gevent import socket
    from gevent.event import Event
    from gevent.pywsgi import WSGIServer

    project = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(project))
    from src.application.application import Application
    from src.application.proxy_gate import MODEL_PATHS

    hold = Event()
    waiting = Event()
    finish_ready = Event()
    disconnect = Event()
    released = Event()
    calls = []
    first = b'data: {"model":"mock","choices":[{"index":0,"delta":{"content":"hello"}}]}\n\n'
    done = b"data: [DONE]\n\n"

    def upstream(environ, start):
        payload = json.loads(environ["wsgi.input"].read(int(environ["CONTENT_LENGTH"])))
        case = payload["messages"][0]["content"]
        calls.append(case)
        start("200 OK", [("Content-Type", "text/event-stream")])
        if case == "large":
            yield b'data: {"choices":[{"delta":{"content":"'
            for _ in range(512):
                yield b"x" * 1024
            yield b'"}}]}\n\n'
        if case == "no_headers":
            gevent.sleep(5)
        if case in {"oversized", "oversized_late"}:
            if case == "oversized_late":
                yield first
            for _ in range(12):
                yield b"x" * 65536
            return
        if case in {"idle", "disconnect", "slow"}:
            if case == "slow":
                yield first
            try:
                for _ in range(120):
                    yield b": heartbeat\n\n"
                    if case == "disconnect":
                        disconnect.set()
                    gevent.sleep(0.05)
            finally:
                if case == "disconnect":
                    released.set()
            return
        yield first
        if case == "finish":
            finish_ready.wait(4)
        if case == "hold":
            if calls.count("hold") == 2:
                waiting.set()
            hold.wait(6)
        yield done
        if case == "linger":
            gevent.sleep(6)

    class Isolated(Application):
        def _setup_config(self):
            self._root_path = root
            super()._setup_config()

    work = project / "tmp"
    work.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as directory:
        root = Path(directory)
        mock = WSGIServer(("127.0.0.1", 0), upstream, log=None, error_log=None)
        mock.start()
        path = root / "config.yaml"
        path.write_text(
            yaml.safe_dump(
                {
                    "logging": {"path": str(root / "logs"), "level": "ERROR"},
                    "database": {"path": str(root / "test.db")},
                    "proxy_limits": {
                        "max_concurrency": 2,
                        "first_response_timeout_seconds": 1,
                        "total_timeout_seconds": 3,
                        "max_stream_event_bytes": 600000,
                    },
                    "api_keys": {"enabled": True},
                    "auth_groups": [
                        {
                            "name": "group",
                            "entries": [
                                {"id": "test-entry", "headers": {"Authorization": "Bearer mock"}, "max_concurrency": 2}
                            ],
                        }
                    ],
                    "providers": [
                        {
                            "name": "mock",
                            "auth_group": "group",
                            "api": f"http://127.0.0.1:{mock.server_port}/chat",
                            "model_list": ["model"],
                            "max_retries": 3,
                            "timeout_seconds": 10,
                        }
                    ],
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
        app = Isolated(path)
        runtime = app._listener_runtime
        runtime.start("127.0.0.1", 0)
        server = runtime._server
        base = f"http://127.0.0.1:{server.server_port}"
        client = requests.Session()
        client.trust_env = False
        key = app._api_key_service.create_api_key("test-key", token_limit_k=100, request_limits={"max_concurrency": 2})
        client.headers["Authorization"] = "Bearer " + key["api_key"]
        client.headers["Origin"] = "https://example.com"

        def body(case):
            return {"model": "mock/model", "stream": True, "messages": [{"role": "user", "content": case}]}

        def send(case):
            return client.post(base + "/v1/chat/completions", json=body(case), timeout=5)

        def idle():
            with gevent.Timeout(2):
                while runtime._gate.active:
                    gevent.sleep(0.01)
            assert not app._api_key_service._inflight_counts
            assert not app._auth_group_manager._inflight_counts
            assert not app._auth_group_manager._pending_dispatch

        try:
            assert server.log is not sys.stderr and server.error_log is not sys.stderr
            workers = [gevent.spawn(send, "hold") for _ in range(2)]
            assert waiting.wait(2)
            assert runtime._gate.active == 2
            assert app._api_key_service._inflight_counts == {key["id"]: 2}
            assert app._auth_group_manager._inflight_counts == {("group", "test-entry"): 2}
            # 切换监听期间，旧连接和新入口使用同一个进程内并发上限。
            with runtime.prepare("127.0.0.1", 0) as prepared:
                assert prepared
            assert runtime._server is not server
            server = runtime._server
            base = f"http://127.0.0.1:{server.server_port}"
            for route in MODEL_PATHS:
                resp = client.post(base + route, json={}, timeout=2)
                assert resp.status_code == 503 and resp.headers["Retry-After"] == "1", resp.text
                assert resp.json()["error"]["code"] == "proxy_overloaded"
                assert resp.headers["Access-Control-Allow-Origin"] == "https://example.com"
                assert resp.headers["Access-Control-Expose-Headers"] == "Retry-After"

            assert client.options(base + "/v1/messages", timeout=2).status_code == 204
            # 未上传完的请求体也应立即收到拒绝响应，且服务端随后关闭连接。
            with socket.create_connection(("127.0.0.1", server.server_port), timeout=1) as slow_peer:
                slow_peer.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: localhost\r\nContent-Length: 99999\r\n\r\nx")
                received = bytearray()
                while part := slow_peer.recv(4096):
                    received.extend(part)
                assert b"503 Service Unavailable" in received and b"proxy_overloaded" in received
            for route in ["/", "/api/providers", "/v1/models"]:
                assert client.get(base + route, timeout=2).status_code == 200, route
            hold.set()
            assert all(worker.get(timeout=3).status_code == 200 for worker in workers)
            idle()

            # [DONE] 后上游仍保持 HTTP 连接，代理应随协议终止并可复用下游连接。
            with gevent.Timeout(2):
                assert send("linger").content.endswith(done)
            idle()
            assert b"x" * 524288 in send("large").content
            resp = send("oversized")
            assert resp.status_code == 502 and resp.json()["error"]["code"] == "stream_event_too_large", resp.text[:250]

            resp = send("oversized_late")
            assert resp.status_code == 200 and b"stream_event_too_large" in resp.content
            assert resp.content.count(done) == 1
            idle()

            # 客户端先断开，上游即使仅发送心跳也应及时关闭。
            peer = socket.create_connection(("127.0.0.1", server.server_port), timeout=2)
            data = json.dumps(body("disconnect")).encode()
            peer.sendall(
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: "
                + client.headers["Authorization"].encode()
                + b"\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(data)).encode()
                + b"\r\n\r\n"
                + data
            )
            assert disconnect.wait(2)
            peer.close()
            idle()
            assert released.wait(2), "Upstream connection not closed after downstream disconnect"

            # 终止事件已到客户端，凭据池的结算仍在排队，此时断开也必须释放所有并发名额。
            with client.post(base + "/v1/chat/completions", json=body("finish"), timeout=3, stream=True) as stream:
                chunks = stream.iter_content(chunk_size=None)
                assert b"hello" in next(chunks)
                with app._auth_group_manager._state_lock:
                    finish_ready.set()
                    assert b"[DONE]" in next(chunks)
                    stream.close()
                    gevent.sleep(0.1)
            idle()

            resp = send("idle")
            assert resp.headers["Access-Control-Allow-Origin"] == "https://example.com"
            assert resp.status_code == 504 and resp.json()["error"]["code"] == "proxy_first_response_timeout", (
                resp.text[:250]
            )
            resp = send("slow")
            assert resp.status_code == 200 and b"hello" in resp.content and b"proxy_total_timeout" in resp.content
            assert resp.content.count(b"[DONE]") == 1
            idle()
            # 非流式上游长时间不发送响应头，触发总超时且不重新尝试。
            resp = client.post(base + "/v1/chat/completions", json={**body("no_headers"), "stream": False}, timeout=5)
            assert resp.status_code == 504 and resp.json()["error"]["code"] == "proxy_total_timeout", resp.text[:250]
            assert calls.count("no_headers") == 1
            idle()
            assert send("ok").content.endswith(done)
            idle()
            assert (
                calls.count("idle") == calls.count("slow") == calls.count("disconnect") == calls.count("oversized") == 1
            ), calls
            with app._db_connection_factory() as db:
                rows = [
                    tuple(x)
                    for x in db.execute("select outcome, http_status, error_type from request_logs order by id")
                ]
            assert len(rows) == len(calls), (rows, calls)
            assert ("cancelled", 499, None) in rows, rows
            assert rows[calls.index("finish")][0] == "success", rows
            assert ("error", 504, "proxy_total_timeout") in rows, rows
            assert ("error", 504, "proxy_first_response_timeout") in rows, rows
            assert ("error", 200, "proxy_total_timeout") in rows, rows
            assert rows[-1][0] == "success", rows
            print("Proxy pressure checks passed")
        finally:
            hold.set()
            client.close()
            app.close()
            mock.stop(timeout=0.1)


if __name__ == "__main__":
    main()
