"""为同机 Codex 客户端保存通过 Responses Lite 兼容模式生成的原图。"""

from __future__ import annotations

import base64
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from ..application.app_context import Logger
from ..utils.blocking_io import run_blocking

_IMAGE_ID = re.compile(r"ig_[a-zA-Z0-9_-]{1,128}")
_MAX_IMAGE_BYTES = 64 * 1024 * 1024


def _image_extension(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82"):
        return "png"
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return "jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and int.from_bytes(data[4:8], "little") + 8 == len(data):
        return "webp"
    if data.startswith((b"GIF87a", b"GIF89a")) and data.endswith(b";"):
        return "gif"
    raise ValueError("Invalid or unsupported image")


class CodexLocalImages:
    """从本机 Codex 会话定位项目，在项目内按线程隔离图片。"""

    def __init__(self, thread: str, installation: str, logger: Logger):
        self.thread = thread
        self.installation = installation
        self.logger = logger
        self.saved: set[str] = set()

    @classmethod
    def for_request(cls, body: dict[str, Any], thread_header: str, logger: Logger) -> CodexLocalImages | None:
        metadata = body.get("client_metadata")
        if not isinstance(metadata, dict):
            return None
        thread = metadata.get("thread_id")
        installation = metadata.get("x-codex-installation-id")
        if not isinstance(thread, str) or not isinstance(installation, str) or thread != thread_header:
            return None
        try:
            if str(UUID(thread)) != thread or str(UUID(installation)) != installation:
                return None
        except ValueError:
            return None
        return cls(thread, installation, logger)

    def _directory(self) -> Path | None:
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
        marker = home / "installation_id"
        if not marker.is_file() or marker.read_text(encoding="utf-8").strip() != self.installation:
            return None

        # 只信任本机客户端登记的工作目录，不解析请求正文或工具参数中的路径。
        databases = {
            int(match[1]): path
            for path in home.glob("state_*.sqlite")
            if (match := re.fullmatch(r"state_([0-9]+)\.sqlite", path.name)) and path.is_file()
        }
        if not databases:
            return None
        uri = databases[max(databases)].as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db:
            row = db.execute("SELECT cwd FROM threads WHERE id = ? AND archived = 0", (self.thread,)).fetchone()
        if not row or not isinstance(row[0], str):
            return None
        cwd = row[0]
        if os.name == "nt":
            # Windows 客户端保存的本地绝对路径可能带有扩展长度前缀。
            cwd = cwd.removeprefix("\\\\?\\")
        project = Path(cwd)
        if not project.is_absolute() or project.drive.startswith("\\\\") or project == project.parent:
            return None
        directory = project.resolve(strict=True)
        if not directory.is_dir() or directory == directory.parent:
            return None
        for part in (".codex", "generated_images", self.thread):
            directory /= part
            if directory.is_symlink() or directory.is_junction():
                raise ValueError("Unexpected image directory link")
        return directory

    def observe(self, payload: dict[str, Any]) -> None:
        """只接收上游的完整结果，兼容仅在终止事件中返回图片的情况。"""
        event = payload.get("type")
        if event == "response.output_item.done":
            items = [payload.get("item")]
        elif event in ("response.completed", "response.done"):
            response = payload.get("response")
            if not isinstance(response, dict) or not isinstance(response.get("output"), list):
                return
            items = response["output"]
        else:
            return
        for item in items:
            if (
                not isinstance(item, dict)
                or item.get("type") != "image_generation_call"
                or item.get("status") != "completed"
            ):
                continue
            image_id = item.get("id")
            result = item.get("result")
            if not isinstance(image_id, str) or not _IMAGE_ID.fullmatch(image_id) or image_id in self.saved:
                continue
            if not isinstance(result, str) or not result:
                continue
            try:
                if run_blocking(self._save, image_id, result):
                    self.saved.add(image_id)
                    self.logger.info("Codex image saved: thread=%s image=%s", self.thread, image_id)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                self.logger.warning("Codex image save failed: image=%s error=%s", image_id, type(exc).__name__)

    def _save(self, image_id: str, result: str) -> bool:
        directory = self._directory()
        if directory is None:
            return False
        if len(result) > 4 * ((_MAX_IMAGE_BYTES + 2) // 3):
            raise ValueError("Image exceeds local limit")
        data = base64.b64decode(result, validate=True)
        if len(data) > _MAX_IMAGE_BYTES:
            raise ValueError("Image exceeds local limit")
        path = directory / f"{image_id}.{_image_extension(data)}"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # 完整写入后才发布文件。并发重放不能覆盖已有原图。
        staging = directory / f".{uuid4().hex}.part"
        handle = staging.open("xb")
        try:
            with handle:
                handle.write(data)
            if os.name == "nt":
                staging.rename(path)
            else:
                os.link(staging, path)
        except FileExistsError:
            return False
        finally:
            staging.unlink(missing_ok=True)
        return True

    def add_history_hint(self, body: dict[str, Any]) -> None:
        """仅向后续请求提示已确认的本地文件，不把主机绝对路径发给上游。"""
        items = body.get("input")
        if not isinstance(items, list):
            return
        ids = [
            item["id"]
            for item in items
            if isinstance(item, dict)
            and item.get("type") == "image_generation_call"
            and isinstance(item.get("id"), str)
            and _IMAGE_ID.fullmatch(item["id"])
        ]
        if not ids:
            return
        try:
            names = run_blocking(self._existing, ids[-8:])
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self.logger.warning("Codex image lookup failed: error=%s", type(exc).__name__)
            return
        instructions = body.get("instructions")
        if names and (instructions is None or isinstance(instructions, str)):
            hint = f"Generated images in the current project: {', '.join(names)}"
            body["instructions"] = f"{instructions}\n{hint}" if instructions else hint

    def _existing(self, ids: list[str]) -> list[str]:
        directory = self._directory()
        if directory is None:
            return []
        return [
            f".codex/generated_images/{self.thread}/{path.name}"
            for image_id in ids
            for ext in ("png", "jpg", "webp", "gif")
            if (path := directory / f"{image_id}.{ext}").is_file() and not path.is_symlink()
        ]
