"""在真实 gevent HTTP 链路中验证错误体截止时间和 429 冷却。"""

# ruff: noqa: E402
from gevent import monkey

monkey.patch_all()

import faulthandler
import json
import logging
import sys
from pathlib import Path
from unittest.mock import patch

import gevent
import yaml
from gevent.pywsgi import WSGIServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.application.application import Application
from src.executors import HttpExecutor
from src.external import LLMProvider
from src.services.proxy_service import ProxyErrorInfo


def error_deadline(root):
    del root

    def upstream(environ, start_response):
        environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
        start_response("429 Too Many Requests", [("Content-Type", "text/event-stream"), ("Retry-After", "60")])
        while True:
            yield b": keepalive\n\n"
            gevent.sleep(0.01)

    server = WSGIServer(("127.0.0.1", 0), upstream, log=None)
    server.start()
    executor = HttpExecutor(logging.Logger("test"))
    provider = LLMProvider(name="mock", api=f"http://127.0.0.1:{server.server_port}/", model_list=["model"])
    try:
        for stream in (False, True):
            ticks = []
            timer = gevent.spawn_later(0.01, ticks.append, True)
            try:
                with patch("src.utils.upstream_limits.ERROR_BODY_TIMEOUT_SECONDS", 0.05), gevent.Timeout(2):
                    opened = executor.execute(provider, {}, {"model": "model", "stream": stream}, stream, 1, False, {})
                assert opened.status_code == 429
                assert opened.response.headers["Retry-After"] == "60"
                assert json.loads(opened.response.content)["error"]["code"] == "upstream_error_body_timeout"
                assert ticks
            finally:
                timer.kill()
    finally:
        server.stop()


def cooling_routes(root):
    attempts = []

    def upstream(environ, start_response):
        environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
        attempts.append(True)
        start_response("429 Too Many Requests", [("Content-Type", "application/json"), ("Retry-After", "120")])
        return [b'{"error":{"message":"Synthetic rate limit"}}']

    server = WSGIServer(("127.0.0.1", 0), upstream, log=None)
    server.start()
    config_path = root / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "logging": {"path": str(root / "logs")},
                "database": {"path": str(root / "requests.db")},
                "auth_groups": [
                    {"name": "shared", "entries": [{"id": "one", "headers": {"Authorization": "Bearer example"}}]}
                ],
                "providers": [
                    {"name": name, "api": f"http://127.0.0.1:{server.server_port}/", "model_list": ["model"], **extra}
                    for name, extra in (("plain", {}), ("pooled", {"auth_group": "shared"}))
                ],
            }
        ),
        encoding="utf-8",
        newline="\n",
    )

    class IsolatedApplication(Application):
        def _setup_config(self):
            self._root_path = root
            super()._setup_config()

    with patch("src.application.application.logging.StreamHandler", logging.NullHandler):
        application = IsolatedApplication(config_path)
    try:
        client = application._flask_app.test_client()

        def send(model):
            result = client.post(
                "/v1/chat/completions", json={"model": model, "messages": [{"role": "user", "content": "synthetic"}]}
            )
            assert result.status_code == 429, result.get_data(as_text=True)
            assert 115 <= int(result.headers["Retry-After"]) <= 120
            return result

        send("plain/model")
        assert len(attempts) == 1
        send("pooled/model")
        assert len(attempts) == 2
        send("pooled/model")
        assert len(attempts) == 2
        created = client.post("/api/model-mappings", json={"id": "alias", "targets": [{"model_id": "plain/model"}]})
        assert created.status_code in {200, 201}, created.get_data(as_text=True)
        send("alias")
        assert len(attempts) == 3
        send("alias")
        assert len(attempts) == 3
        failure = ProxyErrorInfo("Synthetic failure", status_code=429, response_headers={"Retry-After": "120"})
        with patch("src.services.proxy_service.ProxyService.proxy_request", return_value=(None, 429, failure)):
            send("plain/model")
            for route, payload in (
                ("/v1/responses", {"input": "synthetic"}),
                ("/v1/messages", {"messages": [{"role": "user", "content": "synthetic"}], "max_tokens": 16}),
            ):
                result = client.post(route, json={"model": "plain/model", **payload})
                assert result.status_code == 429
                assert result.headers["Retry-After"] == "120"
    finally:
        application.close()
        server.stop()


if __name__ == "__main__":
    faulthandler.dump_traceback_later(10, exit=True)
    try:
        {"error_deadline": error_deadline, "cooling_routes": cooling_routes}[sys.argv[1]](Path(sys.argv[2]))
        print(json.dumps({"case": sys.argv[1], "completed": True}))
    finally:
        faulthandler.cancel_dump_traceback_later()
