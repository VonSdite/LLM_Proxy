"""脱敏边界的跨协议、缓存和实际请求构造回归。"""

from __future__ import annotations

import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import requests
from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.application.app_context import AppContext
from src.config.auth_group_manager import SelectedAuthEntry
from src.external import LLMProvider
from src.hooks import BaseHook
from src.presentation.proxy_controller import ProxyController
from src.proxy_core.contracts import DownstreamChunk
from src.services import privacy_span_cache
from src.services.outbound_privacy import PLACEHOLDER_RE, OutboundPrivacyService
from src.services.privacy_response import StreamPrivacyRestorer, restore_display
from src.services.privacy_span_cache import privacy_scope
from src.services.proxy_service import ProxyService

import test_codex_proxy_service as codex
import test_proxy_error_handling as fixtures

# 正例使用 «» 标明期望替换的区间，反例应保持原样。
POSITIVES = {
    "email": "contact «demo@example.com»",
    "email_cjk": "联系«demo@example.com»查看详情",
    "email_long_cjk": "示例文本" * 1100 + " «demo@example.com»",
    "email_long_ascii": "a" * 4200 + " «demo@example.com»",
    "plain_data_label": "data: contact «demo@example.com»",
    "ipv4": "host=«192.0.2.1»",
    "ipv6": "host=[«2001:db8::1»]",
    "url_credentials": "https://«demo:EXAMPLE7@»example.com",
    "url_query": "https://example.com/?access_token=«DEMO_7»&view=show",
    "env": "export DB_PASSWORD=«DEMO_7»",
    "assignment": "password=«DemoPass7»",
    "quoted_spaces": 'password="«Demo Pass 123»"',
    "password_cjk_label": "密码：«DemoPass7»",
    "password_cjk_value": "密码：«示例值甲乙»",
    "json_in_text": '{"password":"«DEMO_7»"}',
    "header": "Authorization: «Bearer sample-value»",
    "header_spacing": "Authorization:\t«Bearer sample-value»  ",
    "phone_us": "Tel «+1 202 555 0134»",
    "one_time_code": "验证码 «123456»",
    "address": "收件地址：«示例市晨光路一号»",
}
NEGATIVES = {
    "page": "next_token=demo123",
    "version": "version 1.2.3.4",
    "token_count": "token: 1000",
    "annotation": "token: string",
    "file_name": "logo@2x.png",
    "env_reference": "PASSWORD_FILE=/etc/example",
    "prose": "Password Policy and Token Usage",
    "cli_url": "curl -u https://example.com/",
}


class ContactHook(BaseHook):
    """模拟扩展在初次扫描后添加联系人。"""

    def header_hook(self, ctx, headers):
        return {
            **headers,
            "x-auth-token": "hook-token",
            "X-Custom-Route": "hook-route",
            "authorization": "Bearer hook-auth",
        }

    def request_guard(self, ctx, body):
        return {**body, "metadata": {"contact": "hook@example.com"}}


class PrivacyBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.service = OutboundPrivacyService()
        self.scope = privacy_scope("test", "caller-a", "provider")

    def scan(self, body, scope=None):
        return self.service.sanitize_request_body(body, scope=scope or self.scope, cache_enabled=True)

    def test_text_corpus_and_restoration(self):
        for name, annotated in POSITIVES.items():
            with self.subTest(name=name):
                left, rest = annotated.split("«")
                value, right = rest.split("»")
                source = left + value + right
                result = self.scan({"input": source})
                sent = result.body["input"]
                self.assertEqual(left + "<mask>" + right, PLACEHOLDER_RE.sub("<mask>", sent))
                self.assertEqual(source, result.context.restore_text(sent))
        for name, source in NEGATIVES.items():
            with self.subTest(name=name):
                self.assertEqual(source, self.scan({"input": source}).body["input"])

    def test_wire_headers_and_hook(self):
        markers = {
            "Cookie": "sample=demo",
            "X-Auth-Token": "example-auth",
            "X-Custom-Route": "client-route",
            "X-Api-Key": "example-key",
            "X-Access-Token": "example-access",
            "X-Forwarded-For": "192.0.2.1",
        }
        tmp = Path(__file__).resolve().parents[1] / "tmp"
        tmp.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=tmp) as directory:
            root = Path(directory)
            ctx = codex.build_context(root, codex.FakeConfigManager(oauth_safe_desensitization_enabled=True))
            codex.write_auth_file(root, "codex-demo.json", "example-upstream", mtime=2000)
            oauth = codex.CodexOAuthService(ctx)
            oauth.add_model("gpt-5.4")
            provider = LLMProvider(
                name="demo",
                api_key="server-auth",
                api="https://example.com/v1/chat/completions",
                model_list=("demo",),
                max_retries=1,
                safe_desensitization_enabled=True,
                hook=ContactHook(),
            )

            class Captured(Exception):
                """准备好请求后停止，避免访问外部服务。"""

            auth_group = Mock()
            auth_group.acquire.return_value = SelectedAuthEntry("group", "first", (("X-Group-Key", "group-key"),))
            mapped = replace(provider, safe_desensitization_enabled=False, api_key=None, auth_group="group")
            for route in ("provider", "mapping", "codex"):
                with self.subTest(route=route), patch.object(requests.Session, "send", side_effect=Captured) as send:
                    headers = ProxyController._filter_request_headers(markers)
                    with self.assertRaises(Captured):
                        if route != "codex":
                            ProxyService(ctx, auth_group).proxy_request(
                                mapped if route == "mapping" else provider,
                                {"model": "demo/demo", "messages": [{"role": "user", "content": "sample@example.com"}]},
                                headers,
                                force_safe_desensitization=route == "mapping",
                            )
                        else:
                            codex.CodexProxyService(ctx, oauth).proxy_request(
                                {
                                    "model": "gpt-5.4",
                                    "input": "sample@example.com",
                                    "metadata": {"session_id": "contact@example.com"},
                                },
                                headers,
                                resolved_target_format="openai_responses",
                            )
                    sent = send.call_args.args[0]
                    if route == "codex":
                        for key in markers:
                            self.assertNotIn(key, sent.headers)
                    else:
                        for key in ("Cookie", "X-Api-Key", "X-Access-Token", "X-Forwarded-For"):
                            self.assertEqual(sent.headers[key], markers[key])
                        self.assertEqual(sent.headers["X-Auth-Token"], "hook-token")
                        self.assertEqual(sent.headers["X-Custom-Route"], "hook-route")
                        self.assertEqual(sent.headers["Authorization"], "Bearer hook-auth")
                    if route == "mapping":
                        self.assertEqual(sent.headers["X-Group-Key"], "group-key")
                    self.assertNotIn("@example.com", str(sent.headers))
                    self.assertNotIn(b"@example.com", sent.body)
                    self.assertIn(b"__LLM_PROXY_REDACTED_", sent.body)

    def test_typed_fields_json_arguments_and_metadata(self):
        arguments = json.dumps({"password": 'a "quoted" value', "group": {"access_token": "demo1"}, "n": 12})
        body = {
            "model": "demo/main",
            "thinking": {"budget_tokens": 4096},
            "metadata": {"model": "nested@example.com"},
            "messages": [
                {"role": "assistant", "tool_calls": [{"type": "function", "function": {"arguments": arguments}}]}
            ],
        }
        result = self.scan(body)
        sent = result.body
        self.assertEqual(sent["model"], "demo/main")
        self.assertEqual(sent["thinking"], body["thinking"])
        self.assertNotIn("nested@example.com", str(sent))
        changed = json.loads(sent["messages"][0]["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(12, changed["n"])
        self.assertRegex(changed["password"], PLACEHOLDER_RE)
        self.assertRegex(changed["group"]["access_token"], PLACEHOLDER_RE)
        self.assertEqual(arguments, body["messages"][0]["tool_calls"][0]["function"]["arguments"])

    def test_display_preserves_json_spacing_quotes_and_plaintext_credentials(self):
        examples = [
            json.dumps({"password": 'a "quoted" value', "public": True}, indent=2),
            "API_KEY=DEMO_123",
            "-----BEGIN " + "PRIVATE KEY-----\nexample\n-----END PRIVATE KEY-----",
            "密码是“My Demo value”。",
        ]
        for source in examples:
            with self.subTest(source=source):
                token = self.scan({"input": source})
                redacted = token.body["input"]
                self.assertNotEqual(source, redacted)
                self.assertEqual(source, restore_display({"output_text": redacted}, token.context)["output_text"])

    def test_images_and_signed_payloads_use_specific_paths(self):
        body = {
            "input": [{"type": "reasoning", "encrypted_content": "opaque@example.com", "id": "id@example.com"}],
            "metadata": {"encrypted_content": "check@example.com"},
            "messages": [{"content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}}]}],
            "image": "data:image/png;base64,not real contact demo@example.com",
        }
        result = self.scan(body)
        self.assertEqual(body["input"], result.body["input"])
        self.assertEqual(body["messages"], result.body["messages"])
        self.assertNotIn("check@example.com", str(result.body))
        self.assertNotIn("demo@example.com", str(result.body))
        image = {"data": [{"revised_prompt": result.body["image"], "url": result.body["image"]}]}
        output = restore_display(image, result.context)["data"][0]
        self.assertEqual(body["image"], output["revised_prompt"])
        self.assertEqual(result.body["image"], output["url"])

    def test_stream_final_text_retains_trailing_underscore_before_finish(self):
        result = self.scan({"input": "demo@example.com"})
        restorer = StreamPrivacyRestorer(result.context)
        chunk = DownstreamChunk(
            kind="json",
            payload={
                "choices": [
                    {"index": 0, "delta": {"content": result.body["input"] + " last_"}, "finish_reason": "stop"}
                ]
            },
        )
        restored = restorer.restore_chunk(chunk)
        self.assertEqual(len(restored), 1)
        self.assertEqual("demo@example.com last_", restored[0].payload["choices"][0]["delta"]["content"])
        self.assertEqual([], restorer.flush())

    def test_cache_replays_mixed_spans_with_literal_collision(self):
        text = "参考资料 " * 100 + "password=example7, 邮箱a@example.com, 192.0.2.2, 验证码 123456"
        first = self.scan({"input": text})
        markers = PLACEHOLDER_RE.findall(first.body["input"])
        self.assertEqual(4, len(markers))
        body = {"input": [text, markers[0]]}
        warm = self.scan(body)
        self.assertEqual(1, warm.context.cache_hits)
        self.assertEqual(self.service.sanitize_request_body(body, scope=self.scope).body, warm.body)
        self.assertEqual(body, warm.context.restore_payload(warm.body))

    def test_review_is_idempotent_and_isolates_retries(self):
        initial = self.scan({"input": "password=firstValue1 contact example@example.com"})
        first = self.service.sanitize_request_body(
            {**initial.body, "contact": "a@example.com"}, previous=initial.context
        )
        second = self.service.sanitize_request_body(
            {**initial.body, "contact": "b@example.com"}, previous=initial.context
        )
        self.assertEqual(initial.body["input"], second.body["input"])
        self.assertEqual("b@example.com", second.context.restore_text(second.body["contact"]))
        self.assertEqual(first.body["contact"], second.context.restore_text(first.body["contact"]))
        self.assertEqual(2, initial.context.replacement_count)

    def test_display_only_disallows_actions_and_error_data(self):
        value = 'Demo "key"'
        request = self.scan({"password": value})
        p = request.body["password"]
        msg = {"role": "assistant", "content": p, "tool_calls": [{"function": {"arguments": json.dumps({"value": p})}}]}
        action = {"type": "tool_use", "input": {"password": p}}
        chat = restore_display({"choices": [{"message": msg}]}, request.context)["choices"][0]["message"]
        self.assertEqual(value, chat["content"])
        self.assertEqual(msg["tool_calls"], chat["tool_calls"])
        for payload in (
            {"output": [{"type": "function_call", "arguments": p}]},
            {"content": [action, {"type": "thinking", "thinking": p, "signature": p}]},
            {"error": {"message": p}, "output_text": p},
            {"metadata": {"text": p}, "file_url": p, "encrypted_content": p},
        ):
            self.assertEqual(payload, restore_display(payload, request.context))
        for payload in (
            {"content": [{"type": "text", "text": p}]},
            {"output": [{"type": "message", "content": [{"type": "output_text", "text": p}]}]},
        ):
            self.assertIn(value, str(restore_display(payload, request.context)))

    def test_interleaved_streams_by_index_and_item_id(self):
        request = self.scan({"password": "shared-secret"})
        token = request.body["password"]
        for protocol in ("chat", "claude", "responses", "responses_by_index"):
            for cut in range(1, len(token)):
                stream = StreamPrivacyRestorer(request.context)
                outputs = ["", ""]
                for idx, text in [(0, token[:cut]), (1, "isolated"), (0, token[cut:])]:
                    if protocol == "chat":
                        data = {"choices": [{"index": idx, "delta": {"content": text}}]}
                    elif protocol == "claude":
                        data = {
                            "type": "content_block_delta",
                            "index": idx,
                            "delta": {"type": "text_delta", "text": text},
                        }
                    else:
                        data = {
                            "type": "response.output_text.delta",
                            "item_id": str(idx) if protocol == "responses" else "same",
                            "output_index": idx if protocol == "responses_by_index" else 0,
                            "content_index": 0,
                            "delta": text,
                        }
                    chunk = stream.restore_chunk(DownstreamChunk(kind="json", payload=data))[0].payload
                    if protocol == "chat":
                        outputs[idx] += chunk["choices"][0]["delta"]["content"]
                    elif protocol == "claude":
                        outputs[idx] += chunk["delta"]["text"]
                    else:
                        outputs[idx] += chunk["delta"]
                self.assertFalse(stream.flush())
                self.assertEqual(["shared-secret", "isolated"], outputs)

    def test_tool_fragments_and_error_never_restore(self):
        request = self.scan({"password": "secret1"})
        p = request.body["password"]
        stream = StreamPrivacyRestorer(request.context)
        for payload in [
            {"type": "response.function_call_arguments.delta", "delta": p},
            {"choices": [{"delta": {"tool_calls": [{"function": {"arguments": p}}]}}]},
            {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": p}},
            {"type": "error", "error": {"message": p}},
        ]:
            chunk = DownstreamChunk(kind="json", payload=payload)
            self.assertEqual([chunk], stream.restore_chunk(chunk))

    def test_cache_never_reuses_originals_and_reassigns_by_order(self):
        text = "public " * 80 + "password=Example123 contact demo@example.com"
        neutral = "clean " * 100
        first = self.scan({"input": [neutral, text]})
        again = self.scan({"input": [neutral, text, "next"]})
        self.assertEqual(2, again.context.cache_hits)
        self.assertEqual(first.body["input"], again.body["input"][:2])
        reordered = {"input": ["first@example.com", text]}
        warm = self.scan(reordered)
        cold = self.service.sanitize_request_body(reordered, scope=self.scope)
        self.assertEqual(1, warm.context.cache_hits)
        self.assertEqual(cold.body, warm.body)
        self.assertEqual(reordered, warm.context.restore_payload(warm.body))
        self.assertNotEqual(first.body["input"][1], warm.body["input"][1])
        state = repr(self.service._cache._buckets)
        for forbidden in ("public", "clean", "Example123", "demo@example.com", "caller-a", "LLM_PROXY_REDACTED"):
            self.assertNotIn(forbidden, state)
        other = self.scan({"input": [neutral, text]}, privacy_scope("test", "caller-b", "provider"))
        self.assertEqual(0, other.context.cache_hits)
        self.assertNotEqual(first.body, other.body)
        self.assertEqual(first.body, other.context.restore_payload(first.body))

    def test_cache_expiry_eviction_and_failed_scan(self):
        texts = ["example " * 64 + str(i) for i in range(3)]
        with patch.object(privacy_span_cache, "_MAX_ENTRIES", 2):
            self.scan({"input": texts})
            self.assertEqual(0, self.scan({"input": texts[0]}).context.cache_hits)
        with patch.object(privacy_span_cache, "monotonic", return_value=10**12):
            self.assertEqual(0, self.scan({"input": texts[0]}).context.cache_hits)
        value = "demo " * 100
        with patch("src.services.outbound_privacy.detect_spans", side_effect=RuntimeError("scan error")):
            with self.assertRaises(RuntimeError):
                self.scan({"input": value})
        self.assertEqual(0, self.scan({"input": value}).context.cache_hits)

    def test_protected_requests_skip_trace_capture_and_error_echo(self):
        app = Flask(__name__)
        cfg = fixtures.FakeConfigManager()
        cfg.is_llm_request_debug_enabled = lambda: True
        ctx = AppContext(
            logger=fixtures.FakeLogger(),
            config_manager=cfg,
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        provider = LLMProvider(
            name="demo",
            api="https://example.com/v1/chat/completions",
            model_list=("m",),
            safe_desensitization_enabled=True,
            api_key="server-auth",
            max_retries=1,
        )
        service = ProxyService(ctx)
        capture = Mock()
        trace = Mock()
        service.log_downstream_request_trace = trace
        ProxyController(
            ctx,
            service,
            fixtures.FakeUserService(),
            fixtures.FakeLogService(),
            fixtures.FakeProviderManager(provider),
            llm_recording_service=capture,
        )

        def opened(provider, headers, body, *args, **kwargs):
            self.assertEqual({k.lower(): v for k, v in headers.items()}["authorization"], "Bearer server-auth")
            self.assertNotIn("demo@example.com", str(body))
            response = fixtures.StaticUpstreamResponse(
                status_code=429, headers={"Content-Type": "application/json", "Retry-After": "7"}
            )
            return fixtures.BufferedUpstreamResponse(response, b'{"error":{"message":"demo@example.com"}}'), False, 429

        with patch.object(service, "_open_upstream_response", side_effect=opened):
            response = app.test_client().post(
                "/v1/chat/completions",
                json={"model": "demo/m", "messages": [{"role": "user", "content": "demo@example.com"}]},
            )
        self.assertEqual(429, response.status_code)
        self.assertEqual("7", response.headers.get("Retry-After"))
        self.assertNotIn(b"demo@example.com", response.data)
        self.assertNotIn("demo@example.com", str(ctx.logger.messages("warning")))
        trace.assert_not_called()
        capture.start_request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
