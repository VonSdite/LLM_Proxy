#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""创建 Flask 应用实例。"""

import mimetypes
from contextvars import copy_context
from itertools import islice
from pathlib import Path

from flask import Flask, Response, request
from werkzeug.wsgi import ClosingIterator

from ..utils.blocking_io import run_blocking
from .cors import register_data_plane_cors


class _ProxyFlask(Flask):
    """使用 Flask 的静态资源校验和条件请求逻辑，磁盘等待交给原生线程。"""

    def send_static_file(self, filename: str) -> Response:
        if "wsgi.file_wrapper" in request.environ:
            # 外部服务器提供文件发送能力时保留其原生传输方式。
            return super().send_static_file(filename)
        response = run_blocking(copy_context().run, super().send_static_file, filename)
        body = response.response
        if not response.direct_passthrough or not hasattr(body, "close"):
            return response
        iterator = iter(body)

        def read_batch() -> bytes:
            # 合并 Werkzeug 默认的 8 KiB 块，避免每次读取都跨线程调度。
            return b"".join(islice(iterator, 8))

        def chunks():
            while data := run_blocking(read_batch):
                yield data

        # HEAD、304 和未读取正文就断开的请求也必须释放文件句柄。
        response.response = ClosingIterator(chunks(), lambda: run_blocking(body.close))
        return response


def create_flask_app() -> Flask:
    """初始化模板目录与静态目录。"""
    # 显式覆盖系统映射，避免 Windows 注册表将模块脚本识别为纯文本。
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/javascript", ".mjs")
    templates_dir = Path(__file__).resolve().parent / "templates"
    static_dir = Path(__file__).resolve().parent / "static"

    app = _ProxyFlask(
        __name__,
        template_folder=str(templates_dir),
        static_folder=str(static_dir),
        static_url_path="/static",
    )
    app.config["JSON_AS_ASCII"] = False
    register_data_plane_cors(app)

    @app.after_request
    def cache_frontend_assets(response):
        """内容哈希资源长期缓存，构建清单每次重新校验。"""
        if request.path.startswith("/static/app/assets/") and response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif request.path in {"/static/app/manifest.json", "/static/app/importmap.json"}:
            response.headers["Cache-Control"] = "no-cache"
        return response

    return app
