"""覆盖 Codex 客户端工具、原生 Lite 请求和独立图片接口。"""

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.config.config_manager import ConfigManager
from src.external import LLMProvider
from src.presentation.proxy_controller import ProxyController
from src.services.codex_oauth_service import CodexOAuthService
from src.services.codex_proxy_service import CodexProxyService
from src.translators.codex_images import has_client_image_tool
from tests.test_codex_proxy_service import FakeHTTPResponse, build_context, write_auth_file
from tests.test_proxy_error_handling import FakeProviderManager, FakeUserService, RecordingLogService, StubProxyService

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd

BASE = "https://chatgpt.com/backend-api/codex"
LITE_HEADER = "X-OpenAI-Internal-Codex-Responses-Lite"
EXEC_TOOL = {
    "type": "custom",
    "name": "exec",
    "description": "declare const tools: { image_gen__imagegen(args: {prompt: string}): Promise<unknown>; };",
}
UPSTREAM = {
    "created": 1760000000,
    "model": "gpt-image-2-codex",
    "data": [{"b64_json": "YWJj", "generation_id": "gen_a"}],
    "output_format": "png",
    "usage": {
        "input_tokens": 12,
        "output_tokens": 5,
        "total_tokens": 17,
        "input_tokens_details": {"text_tokens": 12, "image_tokens": 0},
        "output_tokens_details": {"text_tokens": 0, "image_tokens": 5},
    },
}


def make_response(payload=UPSTREAM, status=200):
    return FakeHTTPResponse(
        status_code=status,
        body=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Codex-Imagegen-Request-Id": "inner-id"},
    )


class CodexNativeImageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_auth_file(self.root, "first.json", "first", mtime=2000)
        config = self.root / "config.yaml"
        config.write_text("oauth:\n  enabled: true\n", encoding="utf-8", newline="\n")
        self.config = ConfigManager(config, self.root)
        self.ctx = build_context(self.root, self.config)
        self.oauth = CodexOAuthService(self.ctx)
        self.proxy = CodexProxyService(self.ctx, self.oauth)
        self.logs = RecordingLogService()
        provider = LLMProvider(name="demo", api="https://example.com/v1/chat/completions", model_list=("dummy",))
        ProxyController(
            self.ctx,
            StubProxyService((None, 200, None)),
            FakeUserService(),
            self.logs,
            FakeProviderManager(provider),
            codex_proxy_service=self.proxy,
        )
        self.client = self.ctx.flask_app.test_client()
        self.post = self.enterContext(patch("src.services.codex_proxy_service.requests.post"))

    def responses(self, body, *, headers=None, compressed=False):
        self.post.return_value = FakeHTTPResponse(
            status_code=200, chunks=[b'data: {"type":"response.completed","response":{"id":"resp_ok","output":[]}}\n\n']
        )
        raw = json.dumps({"model": "gpt-6.3-astra", "input": "Hello", **body}).encode()
        headers = dict(headers or {})
        if compressed:
            headers["Content-Encoding"] = "zstd"
            raw = zstd.compress(raw)
        result = self.client.post("/v1/responses", data=raw, content_type="application/json", headers=headers)
        self.assertEqual(200, result.status_code, result.data)
        return self.post.call_args.kwargs["json"], self.post.call_args.kwargs["headers"]

    def test_native_lite_keeps_code_mode_and_compression_is_decoded(self):
        tools = [{"type": "namespace", "name": "functions", "tools": [EXEC_TOOL]}]
        additional = {"type": "additional_tools", "role": "developer", "tools": tools}
        body, headers = self.responses(
            {"input": [additional], "reasoning": {"context": "all_turns"}, "include": ["output.encrypted_content"]},
            headers={LITE_HEADER: "true", "X-Codex-Exclude-Stream-Fields": "delta.sequence_number"},
            compressed=True,
        )
        self.assertEqual([additional], body["input"])
        self.assertNotIn("tools", body)
        self.assertNotIn("instructions", body)
        self.assertEqual("all_turns", body["reasoning"]["context"])
        self.assertEqual(["reasoning.encrypted_content", "output.encrypted_content"], body["include"])
        self.assertEqual("true", headers[LITE_HEADER])
        self.assertEqual("delta.sequence_number", headers["X-Codex-Exclude-Stream-Fields"])
        self.assertNotIn("Content-Encoding", headers)

    def test_body_privacy_keeps_codex_text_and_image_headers(self):
        headers = {
            "Session-Id": "client-session",
            "Thread-Id": "thread-id",
            "X-Codex-Image-Turn-Id": "image-turn-id",
            "X-Codex-Turn-Metadata": "turn-metadata",
            "X-Codex-Turn-State": "turn-state",
            "X-Client-Request-Id": "client-id",
            "User-Agent": "codex_vscode/0.177.3",
            "Originator": "codex_vscode",
            LITE_HEADER: "true",
        }
        contact = "sample@example.com"

        def capture(enabled):
            with patch.object(self.config, "is_oauth_safe_desensitization_enabled", return_value=enabled):
                text_body, text_headers = self.responses(
                    {"input": contact, "metadata": {"session_id": "body-session"}},
                    headers=headers,
                )
                self.post.return_value = make_response()
                response = self.client.post("/v1/images/generations", json={"prompt": contact}, headers=headers)
                self.assertEqual(200, response.status_code)
                image = self.post.call_args.kwargs
                self.assertEqual(not enabled, contact in str(text_body))
                self.assertEqual(not enabled, contact in image["json"]["prompt"])
                self.assertEqual("client-session", text_body["prompt_cache_key"])
                return text_headers, image["headers"]

        original = capture(False)
        self.assertEqual(original, capture(True))
        self.assertEqual("client-session", original[0]["Session-Id"])
        self.assertEqual("image-turn-id", original[1]["X-Codex-Image-Turn-Id"])

    def test_standard_client_tools_are_not_duplicated(self):
        for tool in [
            EXEC_TOOL,
            {"type": "function", "name": "image_gen.imagegen"},
            {"type": "function", "name": "image_gen__imagegen"},
            {"type": "function", "namespace": "image_gen", "name": "imagegen"},
            {"type": "namespace", "name": "image_gen", "tools": [{"type": "function", "name": "imagegen"}]},
        ]:
            with self.subTest(tool=tool):
                self.assertTrue(has_client_image_tool({"tools": [tool]}))
                body, _ = self.responses({"tools": [tool], "parallel_tool_calls": False})
                self.assertEqual([tool], body["tools"])
                self.assertFalse(body["parallel_tool_calls"])

    def test_lite_without_native_image_tool_keeps_input_and_does_not_inject(self):
        field = "internal_chat_message_metadata_passthrough"
        items = [
            {"type": "additional_tools", "role": "developer", "tools": [{"type": "function", "name": "lookup"}]},
            {
                "type": "message",
                "role": "user",
                "content": "hello",
                field: {"content_item_metadata": [{"type": "test"}], "turn_id": "turn-1"},
            },
        ]
        for headers, metadata in [
            ({LITE_HEADER: "true"}, {}),
            ({}, {"ws_request_header_x_openai_internal_codex_responses_lite": True}),
        ]:
            with self.subTest(headers=headers):
                body, sent_headers = self.responses(
                    {
                        "input": items,
                        "reasoning": {"context": "all_turns", "effort": "medium"},
                        "client_metadata": metadata,
                    },
                    headers=headers,
                )
                self.assertEqual("true", sent_headers[LITE_HEADER])
                self.assertEqual(items, body["input"])
                self.assertEqual({"context": "all_turns", "effort": "medium"}, body["reasoning"])
                self.assertEqual(metadata, body["client_metadata"])
                self.assertNotIn("tools", body)
                self.assertNotIn("instructions", body)
                self.assertFalse(body["parallel_tool_calls"])

    def test_zstd_compaction_preserves_client_tools(self):
        compact = {"id": "resp_compact", "output": [{"type": "message", "role": "user", "content": "summary"}]}
        self.post.return_value = make_response(compact)
        body = {"model": "gpt-6.3-astra", "input": "history", "tools": [EXEC_TOOL]}
        r = self.client.post(
            "/v1/responses/compact",
            data=zstd.compress(json.dumps(body).encode()),
            content_type="application/json",
            headers={"Content-Encoding": "zstd"},
        )
        self.assertEqual(200, r.status_code, r.data)
        self.assertEqual(compact, r.get_json())
        self.assertEqual(f"{BASE}/responses/compact", self.post.call_args.args[0])
        self.assertEqual([EXEC_TOOL], self.post.call_args.kwargs["json"]["tools"])

    def test_standard_responses_uses_default_image_tool_and_preserves_explicit_edits(self):
        self.oauth.set_default_image_model("gpt-image-2.6-flare")
        body, _ = self.responses({"input": "image_gen__imagegen in a user message"})
        self.assertEqual(
            [
                {
                    "type": "image_generation",
                    "action": "generate",
                    "model": "gpt-image-2.6-flare",
                    "output_format": "png",
                }
            ],
            body["tools"],
        )
        edit = {"type": "image_generation", "action": "edit", "model": "gpt-image-2", "output_format": "webp"}
        body, _ = self.responses({"tools": [edit]})
        self.assertEqual([edit], body["tools"])
        body, _ = self.responses({})
        self.assertEqual("image_generation", body["tools"][0]["type"])
        self.assertEqual("generate", body["tools"][0]["action"])

    def test_malformed_and_oversized_compressed_request_rejected_before_dispatch(self):
        frame = zstd.compress(b'{"model":"gpt-6.3-astra"}')
        for path in ["/v1/responses", "/v1/responses/compact"]:
            for raw in (b"invalid", frame[:-2], frame + frame, zstd.compress(b"not json")):
                with self.subTest(path=path, raw=raw):
                    r = self.client.post(
                        path, data=raw, content_type="application/json", headers={"Content-Encoding": "zstd"}
                    )
                    self.assertEqual(400, r.status_code)
                    self.assertEqual("invalid_request_encoding", r.get_json()["error"]["code"])
        with patch("src.presentation.codex_request.MAX_CODEX_BODY_BYTES", 64):
            r = self.client.post(
                "/v1/responses",
                data=zstd.compress(b"X" * 400),
                content_type="application/json",
                headers={"Content-Encoding": "zstd"},
            )
            self.assertEqual(413, r.status_code)
        self.post.assert_not_called()

    def test_generation_ignores_conversation_history_and_does_not_require_text_models(self):
        (self.root / "data/oauth/codex/models.json").write_text("[]", encoding="utf-8")
        self.assertEqual((), self.oauth.list_model_names())
        self.post.return_value = make_response()
        r = self.client.post(
            "/v1/images/generations",
            json={
                "prompt": "blue leaf",
                "input": [{"type": "input_image", "image_url": "data:image/png;base64,YWJj"}] * 83,
                "images": [{"file_id": "ignored"}],
                "instructions": "private",
                "tool_choice": "auto",
            },
            headers={
                "Originator": "codex_vscode",
                "User-Agent": "codex_vscode/0.177.3",
                "X-Codex-Image-Turn-Id": "turn-1",
                "X-Codex-Turn-Metadata": "test",
                "Thread-Id": "thread-1",
                "Authorization": "Bearer downstream",
                "Chatgpt-Account-Id": "spoof",
                LITE_HEADER: "true",
            },
        )
        self.assertEqual(200, r.status_code, r.data)
        self.assertEqual(UPSTREAM, r.get_json())
        self.assertEqual("inner-id", r.headers["X-Codex-Imagegen-Request-Id"])
        self.assertEqual(f"{BASE}/images/generations", self.post.call_args.args[0])
        kwargs = self.post.call_args.kwargs
        self.assertEqual(
            {"prompt": "blue leaf", "model": "gpt-image-2", "quality": "auto", "size": "auto", "background": "opaque"},
            kwargs["json"],
        )
        self.assertEqual("Bearer first", kwargs["headers"]["Authorization"])
        self.assertEqual("account-first", kwargs["headers"]["Chatgpt-Account-Id"])
        self.assertEqual("turn-1", kwargs["headers"]["X-Codex-Image-Turn-Id"])
        self.assertEqual("test", kwargs["headers"]["X-Codex-Turn-Metadata"])
        self.assertEqual("codex_vscode/0.177.3", kwargs["headers"]["User-Agent"])
        for key in (LITE_HEADER, "X-Codex-Routing-Hint", "Session-Id", "Thread-Id"):
            self.assertNotIn(key, kwargs["headers"])
        self.assertEqual("gpt-image-2-codex", self.logs.calls[-1]["response_model"])
        self.assertEqual(17, self.logs.calls[-1]["total_tokens"])

    def test_edit_only_uses_specified_images_in_order_and_preserves_metadata(self):
        refs = [{"file_id": "file-a"}, {"image_url": "data:image/png;base64,YWJj"}, {"file_id": "file-a"}]
        self.post.return_value = make_response()
        r = self.client.post(
            "/v1/images/edits",
            json={
                "prompt": "edit",
                "images": refs,
                "model": "gpt-image-2",
                "background": "transparent",
                "input": [{"type": "other"}],
            },
        )
        self.assertEqual(200, r.status_code, r.data)
        self.assertEqual(f"{BASE}/images/edits", self.post.call_args.args[0])
        self.assertEqual(
            {
                "prompt": "edit",
                "images": refs,
                "model": "gpt-image-2",
                "quality": "auto",
                "size": "auto",
                "background": "transparent",
            },
            self.post.call_args.kwargs["json"],
        )
        self.assertTrue(self.post.return_value.closed)

    def test_multipart_edit_and_stream_completion(self):
        self.post.return_value = make_response()
        r = self.client.post(
            "/v1/images/edits",
            data={
                "prompt": "edit",
                "stream": "true",
                "response_format": "url",
                "n": "1",
                "image[]": (io.BytesIO(b"abc"), "sample.png"),
                "mask": (io.BytesIO(b"mask"), "mask.png"),
            },
        )
        self.assertEqual(200, r.status_code, r.data)
        self.assertEqual("text/event-stream", r.mimetype)
        event = json.loads(r.get_data().split(b"data: ")[1])
        self.assertEqual("image_edit.completed", event["type"])
        self.assertEqual("data:image/png;base64,YWJj", event["url"])
        body = self.post.call_args.kwargs["json"]
        self.assertEqual([{"image_url": "data:image/png;base64,YWJj"}], body["images"])
        self.assertEqual({"image_url": "data:image/png;base64,bWFzaw=="}, body["mask"])
        self.assertEqual(1, body["n"])
        self.assertNotIn("stream", body)
        self.assertNotIn("response_format", body)
        self.assertEqual(1, len(self.logs.calls))
        self.assertEqual(17, self.logs.calls[0]["total_tokens"])

    def test_invalid_reference_lists_are_rejected(self):
        for refs in [[], [{}], [{"file_id": "x"}] * 6]:
            with self.subTest(refs=refs):
                r = self.client.post("/v1/images/edits", json={"prompt": "edit", "images": refs})
                self.assertEqual(400, r.status_code)
        self.post.assert_not_called()

    def test_failover_uses_same_image_turn_and_new_auth(self):
        write_auth_file(self.root, "second.json", "second", mtime=1000)
        self.post.side_effect = [make_response({"error": {"message": "overloaded"}}, 503), make_response()]
        r = self.client.post("/v1/images/generations", json={"prompt": "draw"})
        self.assertEqual(200, r.status_code, r.data)
        first, second = self.post.call_args_list
        self.assertEqual(first.kwargs["json"], second.kwargs["json"])
        self.assertEqual(
            first.kwargs["headers"]["X-Codex-Image-Turn-Id"], second.kwargs["headers"]["X-Codex-Image-Turn-Id"]
        )
        self.assertEqual("Bearer first", first.kwargs["headers"]["Authorization"])
        self.assertEqual("Bearer second", second.kwargs["headers"]["Authorization"])

    def test_free_accounts_have_no_native_images_or_hosted_fallback(self):
        path = self.root / "data/oauth/codex/first.json"
        path.write_text(
            json.dumps({**json.loads(path.read_text(encoding="utf-8")), "plan_type": "free"}), encoding="utf-8"
        )
        response = self.client.post("/v1/images/generations", json={"prompt": "draw"})
        self.assertEqual(503, response.status_code)
        self.post.assert_not_called()
        body, _ = self.responses({})
        self.assertNotIn("tools", body)

    def test_image_filter_skips_expired_free_account_before_refresh(self):
        path = self.root / "data/oauth/codex/first.json"
        auth = json.loads(path.read_text(encoding="utf-8"))
        auth.update(plan_type="Free", refresh_token="demo", expired="2000-01-01T00:00:00Z")
        path.write_text(json.dumps(auth), encoding="utf-8")
        with patch.object(self.oauth, "_refresh_auth_file") as refresh:
            self.assertEqual([], self.oauth.iter_image_auth_candidates())
            refresh.assert_not_called()

    def test_image_failure_returns_correlation_without_arbitrary_headers(self):
        self.post.return_value = make_response(
            {"error": {"type": "invalid_request_error", "message": "Invalid size"}}, 400
        )
        self.post.return_value.headers.update({"Set-Cookie": "example", "X-Other": "private"})
        r = self.client.post("/v1/images/generations", json={"prompt": "draw"})
        self.assertEqual(400, r.status_code, r.data)
        self.assertEqual("inner-id", r.headers["X-Codex-Imagegen-Request-Id"])
        self.assertNotIn("Set-Cookie", r.headers)
        self.assertNotIn("X-Other", r.headers)

    def test_invalid_upstream_image_is_not_reported_as_success(self):
        for bad in [b"not-json", b'{"data":[]}', b'{"data":[{"generation_id":"empty"}]}']:
            with self.subTest(bad=bad):
                self.post.return_value = FakeHTTPResponse(
                    status_code=200, body=bad, headers={"Content-Type": "application/json"}
                )
                r = self.client.post("/v1/images/generations", json={"prompt": "draw"})
                self.assertEqual(502, r.status_code, r.data)
                self.assertTrue(self.post.return_value.closed)

    def test_image_limits_do_not_disable_text_or_expose_private_headers(self):
        for limit in ("image_gen", "imagegen_premium"):
            with self.subTest(limit=limit):
                prefix = f"x-{limit.replace('_', '-')}-primary"
                error = {"type": "usage_limit_reached", "message": "image limit reached"}
                if limit == "image_gen":
                    error["resets_at"] = 1800000100
                self.post.return_value = make_response({"error": error}, 429)
                self.post.return_value.headers.update(
                    {
                        "x-codex-active-limit": limit,
                        f"{prefix}-used-percent": "100",
                        f"{prefix}-window-minutes": "1440",
                        f"{prefix}-reset-at": "1800000200",
                        "Set-Cookie": "private",
                    }
                )
                with (
                    patch.object(self.oauth, "mark_auth_file_quota_exhausted") as cooldown,
                    patch.object(self.oauth, "refresh_auth_file_quota_snapshot") as refresh,
                    patch("src.services.codex_proxy_service.time.time", return_value=1800000000),
                ):
                    response = self.client.post("/v1/images/generations", json={"prompt": "draw"})
                self.assertEqual(429, response.status_code, response.data)
                cooldown.assert_not_called()
                refresh.assert_not_called()
                self.assertEqual(limit, response.headers["x-codex-active-limit"])
                self.assertEqual("inner-id", response.headers["x-codex-imagegen-request-id"])
                self.assertEqual("100", response.headers[f"{prefix}-used-percent"])
                self.assertNotIn("Set-Cookie", response.headers)
                self.assertEqual("usage_limit_reached", response.get_json()["error"]["type"])
                self.assertEqual(error.get("resets_at", 1800000200), response.get_json()["error"]["resets_at"])
                self.assertEqual("100" if limit == "image_gen" else "200", response.headers["Retry-After"])
                self.assertEqual(1, len(self.oauth.iter_auth_candidates_for_model("gpt-6.3-astra")))
                self.responses({})

    def test_image_retry_after_refresh_preserves_the_request(self):
        path = self.root / "data/oauth/codex/first.json"
        auth = json.loads(path.read_text(encoding="utf-8"))
        auth["refresh_token"] = "refresh"
        path.write_text(json.dumps(auth), encoding="utf-8")
        self.post.side_effect = [
            make_response({"error": {"type": "authentication_error", "message": "expired"}}, 401),
            make_response(),
        ]
        with patch.object(
            self.oauth,
            "_request_with_proxy_warning_retry",
            return_value=make_response({"access_token": "new", "expires_in": 3600}),
        ) as refresh:
            r = self.client.post("/v1/images/edits", json={"prompt": "edit", "image": {"file_id": "file-demo"}})
        self.assertEqual(200, r.status_code, r.data)
        self.assertEqual("unauthorized_recovery", refresh.call_args.kwargs["json"]["refresh_reason"])
        first, second = self.post.call_args_list
        self.assertEqual(first.kwargs["json"], second.kwargs["json"])
        self.assertEqual(
            first.kwargs["headers"]["X-Codex-Image-Turn-Id"], second.kwargs["headers"]["X-Codex-Image-Turn-Id"]
        )
        self.assertEqual("Bearer new", second.kwargs["headers"]["Authorization"])

    def test_image_prompt_is_sanitized_without_altering_binary_input(self):
        self.post.return_value = make_response()
        with patch.object(self.config, "is_oauth_safe_desensitization_enabled", return_value=True):
            r = self.client.post(
                "/v1/images/edits", json={"prompt": "Address user@example.com", "image": "data:image/png;base64,YWJj"}
            )
        self.assertEqual(200, r.status_code, r.data)
        sent = self.post.call_args.kwargs["json"]
        self.assertNotIn("user@example.com", sent["prompt"])
        self.assertEqual([{"image_url": "data:image/png;base64,YWJj"}], sent["images"])
