from __future__ import annotations

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import Mock, patch

from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.application.app_context import AppContext
from src.presentation.oauth_controller import OAuthController
from src.services.codex_model_test_service import CodexModelTestService
from src.services.codex_oauth_service import CodexOAuthAuthenticationError

import test_codex_proxy_service as codex


class FakeLogger:
    def info(self, msg: str, *args: Any) -> None:
        del msg, args

    def warning(self, msg: str, *args: Any) -> None:
        del msg, args

    def error(self, msg: str, *args: Any) -> None:
        del msg, args

    def debug(self, msg: str, *args: Any) -> None:
        del msg, args


class FakeAuthService:
    def is_auth_enabled(self) -> bool:
        return False

    def validate_session(self, session_token: str | None) -> bool:
        del session_token
        return True


class FakeOAuthService:
    def __init__(self) -> None:
        self.enabled_calls: list[tuple[str, bool]] = []
        self.consume_calls: list[tuple[str, str, str]] = []
        self.error: Exception | None = None

    def get_auth_file_reset_cards(self, name: str) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        return {"status": "ok", "name": name, "reset_cards": []}

    def consume_auth_file_reset_card(
        self,
        name: str,
        credit_id: str,
        redeem_request_id: str,
    ) -> dict[str, Any]:
        self.consume_calls.append((name, credit_id, redeem_request_id))
        if self.error is not None:
            raise self.error
        return {
            "status": "ok",
            "name": name,
            "credit_id": credit_id,
            "redeem_request_id": redeem_request_id,
            "outcome": "reset",
            "quota": {"windows": []},
        }

    def set_auth_file_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        self.enabled_calls.append((name, enabled))
        if self.error is not None:
            raise self.error
        return {
            "status": "ok",
            "name": name,
            "enabled": enabled,
            "disabled": not enabled,
            "auth_file": {
                "name": name,
                "enabled": enabled,
                "disabled": not enabled,
            },
        }


class CodexModelTestRouteTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(__file__).resolve().parents[1] / "tmp"
        tmp.mkdir(exist_ok=True)
        temp = TemporaryDirectory(dir=tmp)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        codex.write_auth_file(root, "codex-test.json", "example-token", mtime=2000)
        config = codex.FakeConfigManager()
        config.is_real_client_ip_enabled = lambda: False
        config.get_real_client_ip_header = lambda: "X-Real-IP"
        ctx = codex.build_context(root, config)
        oauth = codex.CodexOAuthService(ctx)
        oauth.add_model("org/text")
        oauth.add_image_model("org/image")
        self.log = Mock()
        self.proxy = codex.CodexProxyService(ctx, oauth)
        OAuthController(ctx, oauth, FakeAuthService(), CodexModelTestService(oauth, self.proxy, self.log))
        self.client = ctx.flask_app.test_client()
        self.path = "/api/oauth/codex/test-model"

    def test_text_metrics_and_identity(self):
        upstream = codex.FakeHTTPResponse(
            status_code=200,
            chunks=[
                b'data: {"type":"response.created","response":{"id":"r1","model":"real"}}\n\n',
                b'data: {"type":"response.output_text.delta","item_id":"m1","output_index":0,"delta":"ok"}\n\n',
                b'data: {"type":"response.completed","response":{"id":"r1","model":"real","usage":{"input_tokens":1,"output_tokens":2,"total_tokens":3}}}\n\n',
            ],
        )
        with patch("src.services.codex_proxy_service.requests.post", return_value=upstream) as post:
            response = self.client.post(
                self.path,
                json={"model": "org/text", "safe_desensitization_enabled": True},
                headers={"X-Auth-Token": "client-token"},
            )
        self.assertEqual(200, response.status_code)
        result = response.get_json()
        self.assertTrue(result["available"], result)
        self.assertEqual("org/text", result["requested_model"])
        self.assertEqual("real", result["response_model"])
        self.assertIsNotNone(result["first_token_latency_ms"])
        self.assertGreater(result["tps"], 0)
        self.assertNotIn("auth_file_name", result)
        self.assertNotIn("X-Auth-Token", post.call_args.kwargs["headers"])
        self.assertEqual("org/text", post.call_args.kwargs["json"]["model"])
        self.assertTrue(upstream.closed)
        self.log.log_request.assert_called_once()
        self.assertEqual("codex-test.json", self.log.log_request.call_args.kwargs["auth_file_name"])

    def test_image_uses_generation_and_discards_data(self):
        upstream = codex.FakeHTTPResponse(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=b'{"model":"real-image","data":[{"b64_json":"aGVsbG8="}]}',
        )
        with patch("src.services.codex_proxy_service.requests.post", return_value=upstream) as post:
            result = self.client.post(self.path, json={"model": "org/image"}).get_json()
        self.assertTrue(result["available"], result)
        self.assertIn("/images/generations", post.call_args.args[0])
        self.assertEqual("low", post.call_args.kwargs["json"]["quality"])
        self.assertEqual("real-image", result["response_model"])
        self.assertIsNone(result["first_token_latency_ms"])
        self.assertNotIn("data", result)
        self.log.log_request.assert_called_once()

    def test_empty_and_interrupted_streams_are_failures(self):
        for chunk in [
            b'data: {"type":"response.completed","response":{"id":"r1","model":"real"}}\n\n',
            b'data: {"type":"response.output_text.delta","item_id":"m1","output_index":0,"delta":"partial"}\n\n',
        ]:
            upstream = codex.FakeHTTPResponse(status_code=200, chunks=[chunk])
            with patch("src.services.codex_proxy_service.requests.post", return_value=upstream):
                result = self.client.post(self.path, json={"model": "org/text"}).get_json()
            self.assertFalse(result["available"], result)
            self.assertTrue(result["error"])
            self.assertTrue(upstream.closed)
        self.log.log_request.assert_not_called()

    def test_invalid_input_does_not_contact_upstream(self):
        with patch("src.services.codex_proxy_service.requests.post") as post:
            for payload in [{}, {"model": "missing"}, {"model": "org/text", "safe_desensitization_enabled": "false"}]:
                self.assertEqual(400, self.client.post(self.path, json=payload).status_code)
        post.assert_not_called()
        self.log.log_request.assert_not_called()


class OAuthControllerAuthFileEnabledRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        app = Flask(__name__)
        ctx = AppContext(
            logger=FakeLogger(),
            config_manager=None,  # type: ignore[arg-type]
            root_path=Path(__file__).resolve().parents[1],
            flask_app=app,
        )
        self.codex_service = FakeOAuthService()
        self.controller = OAuthController(
            ctx,
            self.codex_service,  # type: ignore[arg-type]
            FakeAuthService(),  # type: ignore[arg-type]
            Mock(spec=CodexModelTestService),
        )
        self.client = app.test_client()

    def test_only_codex_management_endpoints_are_registered(self) -> None:
        endpoints = [
            rule.rule for rule in self.client.application.url_map.iter_rules() if rule.rule.startswith("/api/oauth/")
        ]
        self.assertIn("/api/oauth/codex/models", endpoints)
        self.assertIn("/api/oauth/codex/test-model", endpoints)
        self.assertTrue(all(path.startswith("/api/oauth/codex/") for path in endpoints))

    def test_codex_enable_and_disable_routes_update_auth_file_state(self) -> None:
        disable_response = self.client.post("/api/oauth/codex/auth-files/codex-demo.json/disable")
        enable_response = self.client.post("/api/oauth/codex/auth-files/codex-demo.json/enable")

        self.assertEqual(200, disable_response.status_code)
        self.assertFalse(disable_response.get_json()["enabled"])
        self.assertEqual(200, enable_response.status_code)
        self.assertTrue(enable_response.get_json()["enabled"])
        self.assertEqual(
            [("codex-demo.json", False), ("codex-demo.json", True)],
            self.codex_service.enabled_calls,
        )

    def test_enabled_route_returns_bad_request_for_unknown_auth_file(self) -> None:
        self.codex_service.error = ValueError("Auth file not found")

        response = self.client.post("/api/oauth/codex/auth-files/missing.json/disable")

        self.assertEqual(400, response.status_code)
        self.assertEqual({"error": "Auth file not found"}, response.get_json())

    def test_codex_reset_cards_route_returns_current_cards(self) -> None:
        response = self.client.get("/api/oauth/codex/auth-files/codex-demo.json/reset-cards")

        self.assertEqual(200, response.status_code)
        self.assertEqual([], response.get_json()["reset_cards"])

    def test_codex_reset_card_consume_route_forwards_selected_card(self) -> None:
        response = self.client.post(
            "/api/oauth/codex/auth-files/codex-demo.json/reset-cards/consume",
            json={"credit_id": "credit-123", "redeem_request_id": "redeem-456"},
        )

        self.assertEqual(200, response.status_code)
        self.assertEqual("reset", response.get_json()["outcome"])
        self.assertEqual(
            [("codex-demo.json", "credit-123", "redeem-456")],
            self.codex_service.consume_calls,
        )

    def test_codex_reset_card_routes_return_401_for_authentication_failure(self) -> None:
        self.codex_service.error = CodexOAuthAuthenticationError("认证失败")

        cards_response = self.client.get("/api/oauth/codex/auth-files/codex-demo.json/reset-cards")
        consume_response = self.client.post(
            "/api/oauth/codex/auth-files/codex-demo.json/reset-cards/consume",
            json={"credit_id": "credit-123"},
        )

        self.assertEqual(401, cards_response.status_code)
        self.assertEqual({"error": "认证失败", "auth_failed": True}, cards_response.get_json())
        self.assertEqual(401, consume_response.status_code)
        self.assertEqual({"error": "认证失败", "auth_failed": True}, consume_response.get_json())


if __name__ == "__main__":
    unittest.main()
