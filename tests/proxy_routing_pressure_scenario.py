"""在真实代理监听器上验证 OAuth、跨协议映射和脱敏的并发行为。"""

from gevent import monkey

monkey.patch_all()


def main():
    import json
    import re
    import sys
    import tempfile
    from collections import Counter
    from pathlib import Path
    from unittest.mock import patch

    import gevent
    import requests
    import yaml
    from gevent.event import Event
    from gevent.pywsgi import WSGIServer

    project = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(project))
    from src.application.application import Application
    from src.services import claude_proxy_service, codex_oauth_service, codex_proxy_service, outbound_privacy
    from src.services.outbound_privacy import PLACEHOLDER_RE

    hold = Event()
    calls = []
    seen = {}
    quota_checks = []
    auth_swaps = []
    sending_heartbeats = set()
    closed = set()
    errors = []

    def event(kind, **fields):
        payload = {"type": kind, **fields} if kind else fields
        return ("data: " + json.dumps(payload) + "\n\n").encode()

    def upstream(environ, start):
        path = environ["PATH_INFO"]
        if path == "/usage":
            quota_checks.append(environ["HTTP_AUTHORIZATION"])
            start("200 OK", [("Content-Type", "application/json")])
            yield b'{"rate_limit":{"primary_window":{"used_percent":1,"reset_after_seconds":3600}}}'
            return
        data = environ["wsgi.input"].read(int(environ["CONTENT_LENGTH"])).decode()
        case = re.search(r"scenario-(\w+)", data).group(1)
        calls.append((path, case))
        model = json.loads(data)["model"]
        match = PLACEHOLDER_RE.search(data)
        if match is None or "@example.com" in data:
            errors.append((case, "raw contact or missing placeholder", path))
        value = match.group() if match else "missing"
        seen.setdefault(case, set()).add(value)
        if case == "swap":
            auth_swaps.append(environ.get("HTTP_AUTHORIZATION"))
        if (case == "swap" and len(auth_swaps) == 1) or (case == "failover" and path == "/provider"):
            start("503 Service Unavailable", [("Content-Type", "application/json")])
            yield b'{"error":{"message":"synthetic outage"}}'
            return

        start("200 OK", [("Content-Type", "text/event-stream")])
        if case.startswith("early"):
            yield b"x" * 100000
            return
        if case.startswith("first"):
            for _ in range(120):
                yield b": heartbeat\n\n"
                gevent.sleep(0.05)
            return
        if path == "/claude":
            yield event(
                "message_start",
                message={
                    "id": "msg_1",
                    "type": "message",
                    "model": model,
                    "role": "assistant",
                    "content": [],
                    "usage": {"input_tokens": 3, "output_tokens": 0},
                },
            )
            yield event("content_block_start", index=0, content_block={"type": "text", "text": ""})
        if path == "/responses":
            yield event(
                "response.created", response={"id": "resp_1", "model": model, "status": "in_progress", "output": []}
            )

        for piece in ("ready ", value[:12], value[12:]):
            if path == "/provider":
                yield event(None, model=model, choices=[{"index": 0, "delta": {"content": piece}}])
            elif path == "/responses":
                yield event("response.output_text.delta", delta=piece, output_index=0, content_index=0)
            else:
                yield event("content_block_delta", index=0, delta={"type": "text_delta", "text": piece})
            gevent.sleep(0.001)
        if case.startswith("hold"):
            hold.wait(3)
        if case.startswith("cancel") or case.startswith("slow"):
            try:
                sending_heartbeats.add(case)
                for _ in range(150):
                    yield b": heartbeat\n\n"
                    gevent.sleep(0.05)
            finally:
                closed.add(case)
            return
        if case.startswith("large"):
            yield b"x" * 100000
            return
        if path == "/provider":
            yield b"data: [DONE]\n\n"
        elif path == "/responses":
            yield event(
                "response.completed",
                response={
                    "id": "resp_1",
                    "model": model,
                    "status": "completed",
                    "output": [],
                    "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
                },
            )
        else:
            yield event("content_block_stop", index=0)
            yield event("message_delta", delta={"stop_reason": "end_turn"}, usage={"output_tokens": 2})
            yield event("message_stop")

    class Isolated(Application):
        def _setup_config(self):
            self._root_path = root
            super()._setup_config()

    def wait_for(predicate, seconds=3):
        with gevent.Timeout(seconds, AssertionError("Timed out waiting for test condition")):
            while not predicate():
                gevent.sleep(0.01)

    send = requests.Session.send

    def local_only(session, request, **kwargs):
        assert request.url.startswith("http://127.0.0.1:"), "External connections are disabled"
        return send(session, request, **kwargs)

    scan = outbound_privacy._sanitize_text
    thread_id = monkey.get_original("_thread", "get_ident")
    main_thread = thread_id()
    scan_threads = set()

    def track_scan(text, context):
        scan_threads.add(thread_id())
        return scan(text, context)

    temp = project / "tmp"
    temp.mkdir(exist_ok=True)
    with (
        tempfile.TemporaryDirectory(dir=temp) as directory,
        patch.object(requests.Session, "send", local_only),
        patch.object(outbound_privacy, "_sanitize_text", track_scan),
    ):
        root = Path(directory)
        server = WSGIServer(("127.0.0.1", 0), upstream, log=None, error_log=None)
        server.start()
        endpoint = f"http://127.0.0.1:{server.server_port}"
        codex_oauth_service.CODEX_USAGE_URL = endpoint + "/usage"
        codex_proxy_service.CODEX_BACKEND_RESPONSES_URL = endpoint + "/responses"
        claude_proxy_service.CLAUDE_MESSAGES_URL = endpoint + "/claude"
        config = {
            "oauth": {"enabled": True, "proxy_mode": "direct"},
            "logging": {"path": str(root / "logs"), "level": "ERROR"},
            "database": {"path": str(root / "test.db")},
            "proxy_limits": {
                "max_concurrency": 6,
                "first_response_timeout_seconds": 2,
                "total_timeout_seconds": 4,
                "max_stream_event_bytes": 65536,
            },
            "providers": [
                {
                    "name": "plain",
                    "model_list": ["model"],
                    "api": endpoint + "/provider",
                    "max_retries": 1,
                    "proxy_mode": "direct",
                }
            ],
        }
        config_file = root / "config.yaml"
        config_file.write_text(yaml.safe_dump(config), encoding="utf-8", newline="\n")
        for kind in ("codex", "claude"):
            folder = root / "data" / "oauth" / kind
            folder.mkdir(parents=True)
            for i in range(2):
                token = f"synthetic-{kind}-{i}"
                (folder / f"{kind}-{i}.json").write_text(
                    json.dumps(
                        {
                            "access_token": token,
                            "account_id": token,
                            "plan_type": "plus",
                            "expired": "2999-01-01T00:00:00Z",
                        }
                    ),
                    encoding="utf-8",
                    newline="\n",
                )
        app = Isolated(config_file)
        mapping = app._model_mapping_service
        auth = app._codex_oauth_service
        auth.add_model("test-codex")
        mapping._claude_oauth_service.add_model("test-claude")
        for key, targets in {
            "via_codex": ["test-codex", "plain/model"],
            "via_claude": ["test-claude", "plain/model"],
            "via_plain": ["plain/model", "test-codex"],
            "fallback": ["plain/model", "test-codex"],
        }.items():
            mapping.create_mapping(
                {
                    "id": key,
                    "safe_desensitization_enabled": True,
                    "targets": [{"model_id": m, "priority": 10 - i} for i, m in enumerate(targets)],
                }
            )
        runtime = app._listener_runtime
        runtime.start("127.0.0.1", 0)
        base = f"http://127.0.0.1:{runtime._server.server_port}"
        routes = ["via_codex", "via_claude", "via_plain"]

        def request(route, case, *, stream=False):
            message = f"scenario-{case} contact {case}@example.com"
            if route == "via_codex":
                path = "/v1/responses"
                body = {"input": message}
            else:
                path = "/v1/messages" if route == "via_claude" else "/v1/chat/completions"
                body = {"messages": [{"role": "user", "content": message}], "max_tokens": 32}
            body.update(model=route, stream=True)
            with requests.Session() as client:
                client.trust_env = False
                return client.post(base + path, json=body, stream=stream, timeout=7)

        def check(route, case):
            result = request(route, case)
            assert result.status_code == 200, (route, result.status_code, result.text[:200])
            assert "__LLM_PROXY_REDACTED_" not in result.text and f"{case}@example.com" in result.text, (
                route,
                case,
                result.text[:1200],
            )
            return result

        def idle():
            wait_for(lambda: runtime._gate.active == 0)

        try:
            # 三类模型共享并发上限。每条请求分别检查分片脱敏、上下文隔离和恢复。
            jobs = [gevent.spawn(check, routes[i % 3], f"hold{i}") for i in range(6)]
            wait_for(lambda: len(calls) >= 6)
            assert runtime._gate.active == 6
            assert request("via_codex", "over").status_code == 503
            assert requests.get(base + "/api/providers", timeout=2).status_code == 200
            hold.set()
            gevent.joinall(jobs, timeout=5, raise_error=True)
            idle()
            assert len(calls) == 6 and len(quota_checks) > 0, (calls, quota_checks)
            assert len(set.union(*seen.values())) == 6
            assert scan_threads and main_thread not in scan_threads
            check("fallback", "failover")
            assert [p for p, c in calls if c == "failover"] == ["/provider", "/responses"], calls
            check("via_codex", "swap")
            assert len(auth_swaps) == 2 and len(set(auth_swaps)) == 2
            assert [path for path, case in calls if case == "swap"] == ["/responses", "/responses"]
            assert not errors, errors
            idle()
            # 快照保留正常成功、故障切换后的目标和账号状态。后面的本地限制不应修改它们。
            snapshots = [service._load_auth_file_state() for service in (auth, mapping._claude_oauth_service)]
            print("Mixed routing, overload, failover and redaction passed", flush=True)

            for i, route in enumerate(routes):
                case = f"cancel{i}"
                with request(route, case, stream=True) as resp:
                    assert resp.status_code == 200
                    for chunk in resp.iter_content(chunk_size=None):
                        if b"ready " in chunk:
                            wait_for(lambda: case in sending_heartbeats)
                            break
                idle()
                wait_for(lambda: case in closed)

            # 首帧前和提交后的两类错误都不能触发二次上游请求。
            for prefix in ("first", "slow", "early", "large"):
                jobs = [gevent.spawn(request, route, f"{prefix}{i}") for i, route in enumerate(routes)]
                for i, job in enumerate(jobs):
                    case = f"{prefix}{i}"
                    try:
                        resp = job.get(timeout=7)
                    except requests.RequestException as exc:
                        errors.append((case, type(exc).__name__))
                        continue
                    expected_status, code = {
                        "first": (504, "proxy_first_response_timeout"),
                        "slow": (200, "proxy_total_timeout"),
                        "early": (502, "stream_event_too_large"),
                        "large": (200, "stream_event_too_large"),
                    }[prefix]
                    if resp.status_code != expected_status or code not in resp.text:
                        errors.append((case, resp.status_code, resp.text[-120:]))
                idle()
            for route in routes:
                states = app._model_mapping_repository.list_target_runtime_states(route)
                if any(s.get("last_error_type") or s.get("cooldown_until") for s in states.values()):
                    errors.append((route, "target penalized", states))
            with app._db_connection_factory() as db:
                rows = [
                    tuple(r)
                    for r in db.execute(
                        "SELECT request_model, target_model_id, outcome, http_status, error_type, auth_file_name FROM request_logs ORDER BY id"
                    )
                ]
            for before, service in zip(snapshots, (auth, mapping._claude_oauth_service), strict=True):
                after = service._load_auth_file_state()
                for key, state in before["files"].items():
                    assert state.get("usage_status") == after["files"][key].get("usage_status")
            assert Counter(r[2:5] for r in rows) == {
                ("success", 200, None): 8,
                ("cancelled", 200, None): 3,
                ("error", 504, "proxy_first_response_timeout"): 3,
                ("error", 200, "proxy_total_timeout"): 3,
                ("error", 502, "stream_event_too_large"): 3,
                ("error", 200, "stream_event_too_large"): 3,
            }, rows
            for row in rows:
                if row[0] == "via_codex" and row[3] == 200 and not row[5]:
                    errors.append(("lost auth identity", row))
            assert not errors, errors
            counts = Counter(case for _, case in calls)
            assert all(n == (2 if case in {"failover", "swap"} else 1) for case, n in counts.items()), counts
            assert len(rows) == len(counts)
            # 本地超限后直接恢复正常调用，不等待冷却，仍按原模型路由。
            for i, route in enumerate(routes):
                check(route, f"recover{i}")
            assert [path for path, case in calls if case.startswith("recover")] == [
                "/responses",
                "/claude",
                "/provider",
            ]
            idle()
            # 模拟客户端读到终止事件立即断开，此时代理尚在更新 OAuth 账号状态。
            entered, release = Event(), Event()
            save_success = auth.record_auth_file_success

            def delayed_success(name):
                entered.set()
                release.wait(2)
                save_success(name)

            with patch.object(auth, "record_auth_file_success", delayed_success):
                with request("via_codex", "afterdone", stream=True) as response:
                    assert response.status_code == 200
                    assert any(b"response.completed" in data for data in response.iter_content(chunk_size=None))
                    assert entered.wait(1)
                gevent.sleep(0.1)
                release.set()
                idle()
            with app._db_connection_factory() as db:
                row = db.execute(
                    "SELECT outcome, response_model, total_tokens, auth_file_name, auth_account_id, upstream_attempts "
                    "FROM request_logs ORDER BY id DESC LIMIT 1"
                ).fetchone()
            assert tuple(row[:3]) == ("success", "test-codex", 5) and row[3] and row[4], tuple(row)
            assert json.loads(row[5])[-1]["response_model"] == "test-codex"
            print("Mixed route pressure checks passed")
        finally:
            hold.set()
            app.close()
            server.stop(timeout=0.1)


if __name__ == "__main__":
    main()
