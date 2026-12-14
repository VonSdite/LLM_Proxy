"""验证同机 Lite 图片保存、原始协议透传及会话隔离。"""

import base64
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from src.services.codex_local_images import CodexLocalImages
from src.services.codex_oauth_service import CodexOAuthService
from src.services.codex_proxy_service import CodexProxyService
from tests.test_codex_proxy_service import FakeHTTPResponse, build_context, write_auth_file

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="


class CodexLocalImageTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = root / "codex-home"
        self.home.mkdir()
        self.project = root / "示例项目 A"
        self.project.mkdir()
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(self.home)))
        self.installation = str(uuid4())
        self.thread = str(uuid4())
        (self.home / "installation_id").write_text(self.installation, encoding="utf-8")
        self.database = self.home / "state_5.sqlite"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, archived INTEGER DEFAULT 0)")
            cwd = str(self.project)
            if os.name == "nt":
                cwd = "\\\\?\\" + cwd
            db.execute("INSERT INTO threads (id, cwd) VALUES (?, ?)", (self.thread, cwd))
        self.directory = self.project / ".codex" / "generated_images" / self.thread
        self.path = self.directory / "ig_test.png"
        self.item = {"type": "image_generation_call", "status": "completed", "id": "ig_test", "result": PNG}
        self.done = {"type": "response.output_item.done", "item": self.item, "output_index": 0}
        self.completed = {"type": "response.completed", "response": {"id": "resp_test", "output": [self.item]}}
        self.body = {
            "model": "gpt-6.3-astra",
            "instructions": "Test",
            "input": "hello",
            "stream": True,
            "client_metadata": {"thread_id": self.thread, "x-codex-installation-id": self.installation},
        }
        self.headers = {"Thread-Id": self.thread, "X-OpenAI-Internal-Codex-Responses-Lite": "true"}
        write_auth_file(self.home, "codex-local.json", "test-token", mtime=2000)
        self.ctx = build_context(self.home)
        oauth = CodexOAuthService(self.ctx)
        oauth.add_model(self.body["model"])
        self.proxy = CodexProxyService(self.ctx, oauth)

    def send(self, events, *, peer="127.0.0.1", client="127.0.0.1", enabled=True):
        fake = FakeHTTPResponse(
            status_code=200, chunks=[("data: " + json.dumps(event) + "\n\n").encode() for event in events]
        )
        original = json.dumps(self.body)
        with (
            self.ctx.flask_app.test_request_context("/v1/responses", environ_base={"REMOTE_ADDR": peer}),
            patch.object(
                self.ctx.config_manager, "is_oauth_responses_lite_compatibility_enabled", return_value=enabled
            ),
            patch("src.services.codex_proxy_service.requests.post", return_value=fake) as post,
        ):
            response, status, failure = self.proxy.proxy_request(
                self.body, self.headers, client_ip=client, resolved_target_format="openai_responses"
            )
            self.assertIsNone(failure)
            self.assertEqual(200, status)
            data = response.get_data()
            self.assertEqual(original, json.dumps(self.body))
            return data, post.call_args.kwargs["json"]

    def test_stream_saves_once_and_next_request_has_portable_hint(self) -> None:
        data, sent = self.send([self.done, self.completed])
        self.assertIn(PNG.encode(), data)
        self.assertEqual("Test", sent["instructions"])
        self.assertEqual(base64.b64decode(PNG), self.path.read_bytes())
        self.assertEqual([self.path], list(self.directory.iterdir()))
        self.assertEqual(1, sum("Codex image saved" in msg for _, msg in self.ctx.logger.records))
        self.body["input"] = [self.item]
        _, sent = self.send([{"type": "response.completed", "response": {"output": []}}])
        self.assertIn(f".codex/generated_images/{self.thread}/ig_test.png", sent["instructions"])
        self.assertNotIn(str(self.project), sent["instructions"])
        self.assertNotIn("$CODEX_HOME", sent["instructions"])
        self.assertFalse((self.home / "generated_images").exists())
        self.assertNotIn(str(self.home), sent["instructions"])
        self.assertTrue(sent["instructions"].startswith("Test\n"))

    def test_terminal_only_and_nonstream_do_not_overwrite(self) -> None:
        self.body["stream"] = False
        data, _ = self.send([self.completed], peer="::1", client="::1")
        self.assertEqual(PNG, json.loads(data)["output"][0]["result"])
        self.assertEqual(base64.b64decode(PNG), self.path.read_bytes())
        self.path.write_bytes(b"existing")
        self.send([self.done, self.completed])
        self.assertEqual(b"existing", self.path.read_bytes())
        self.assertEqual([self.path], list(self.directory.iterdir()))

    def test_nonlocal_unmatched_or_non_lite_requests_never_write(self) -> None:
        self.body["input"] = [self.item]
        for args in [{"peer": "192.0.2.1"}, {"client": "192.0.2.1"}, {"enabled": False}]:
            with self.subTest(args=args):
                _, sent = self.send([self.done, self.completed], **args)
                self.assertFalse(self.directory.exists())
                self.assertEqual("Test", sent["instructions"])
        with patch.dict(self.headers, {"Thread-Id": str(uuid4())}):
            self.send([self.completed])
        with patch.dict(self.body["client_metadata"], {"x-codex-installation-id": str(uuid4())}):
            self.send([self.completed])
        self.headers.pop("X-OpenAI-Internal-Codex-Responses-Lite")
        self.send([self.completed])
        self.assertFalse(self.directory.exists())

    def test_invalid_data_and_write_failure_do_not_interrupt_stream(self) -> None:
        for fields in [{"id": "ig_../escape"}, {"status": "in_progress"}, {"result": "bad!"}, {"result": "YWJj"}]:
            with self.subTest(fields=fields):
                data, _ = self.send(
                    [
                        {**self.done, "item": {**self.item, **fields}},
                        {"type": "response.completed", "response": {"output": []}},
                    ]
                )
                self.assertIn(b"response.completed", data)
                self.assertFalse(self.directory.exists())
        with patch.object(CodexLocalImages, "_save", side_effect=PermissionError()):
            data, _ = self.send([self.done, self.completed])
            self.assertIn(PNG.encode(), data)
            self.assertFalse(self.directory.exists())
            self.assertTrue(any("Codex image save failed" in msg for _, msg in self.ctx.logger.records))

    def test_valid_images_in_one_thread_are_not_reported_to_another(self) -> None:
        self.send([self.completed])
        self.assertTrue(self.path.exists())
        new_thread = str(uuid4())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO threads (id, cwd) VALUES (?, ?)", (new_thread, str(self.project)))
        self.body["client_metadata"]["thread_id"] = new_thread
        self.headers["Thread-Id"] = new_thread
        self.body["input"] = [self.item]
        _, sent = self.send([{"type": "response.completed", "response": {"output": []}}])
        self.assertEqual("Test", sent["instructions"])
        self.assertFalse((self.directory.parent / new_thread).exists())

    def test_local_thread_selects_project_and_ignores_paths_in_requests(self) -> None:
        other = self.project.parent / "another"
        other.mkdir()
        self.body["client_metadata"]["cwd"] = str(other)
        self.body["input"] = f"<environment_context><cwd>{other}</cwd></environment_context>"
        self.send([self.completed])
        self.assertTrue(self.path.is_file())
        self.assertFalse((other / ".codex").exists())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE threads SET cwd = ? WHERE id = ?", (str(other), self.thread))
        self.body["input"] = [self.item]
        _, sent = self.send([self.completed])
        self.assertEqual("Test", sent["instructions"])
        self.assertTrue((other / ".codex" / "generated_images" / self.thread / self.path.name).is_file())

    def test_unavailable_thread_does_not_create_project_or_home_files(self) -> None:
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE threads SET archived = 1")
        self.send([self.completed])
        self.assertFalse(self.directory.exists())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM threads")
        self.send([self.completed])
        self.assertFalse(self.directory.exists())
        self.database.unlink()
        data, _ = self.send([self.completed])
        self.assertIn(PNG.encode(), data)
        self.assertFalse(self.database.exists())
        self.assertFalse((self.project / ".codex").exists())
        self.assertFalse((self.home / "generated_images").exists())

    def test_damaged_database_or_directory_link_does_not_break_response(self) -> None:
        with patch.object(Path, "is_junction", return_value=True):
            data, _ = self.send([self.completed])
            self.assertIn(PNG.encode(), data)
            self.assertFalse(self.directory.exists())
        self.database.write_bytes(b"not a database")
        data, _ = self.send([self.completed])
        self.assertIn(PNG.encode(), data)
        self.assertFalse(self.directory.exists())

    def test_client_history_alone_cannot_publish_images(self) -> None:
        self.body["input"] = [self.item]
        _, sent = self.send([{"type": "response.completed", "response": {"output": []}}])
        self.assertFalse(self.directory.exists())
        self.assertEqual("Test", sent["instructions"])
        with patch.dict(self.body["client_metadata"], {"thread_id": "../escape"}):
            self.assertIsNone(CodexLocalImages.for_request(self.body, "../escape", self.ctx.logger))
