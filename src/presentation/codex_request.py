"""读取 Codex HTTP 客户端提交的 Zstandard 压缩请求。"""

from __future__ import annotations

import json
import sys
from typing import Any

from flask import request

from ..utils.blocking_io import run_blocking

MAX_CODEX_BODY_BYTES = 256 * 1024 * 1024


class CompressedRequestError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _decode_zstd_json(data: bytes) -> Any:
    # 仅处理压缩请求时加载解码器，旧部署的普通请求仍可正常使用。
    try:
        if sys.version_info >= (3, 14):
            from compression import zstd
        else:
            from backports import zstd
    except ImportError as exc:
        raise CompressedRequestError("Zstandard decoder is unavailable", 415) from exc

    try:
        decoder = zstd.ZstdDecompressor(options={zstd.DecompressionParameter.window_log_max: 27})
        raw = decoder.decompress(data, MAX_CODEX_BODY_BYTES + 1)
    except zstd.ZstdError as exc:
        raise CompressedRequestError("Invalid Zstandard frame") from exc
    if len(raw) > MAX_CODEX_BODY_BYTES:
        raise CompressedRequestError("Decoded Codex request is too large", 413)
    if not decoder.eof or decoder.unused_data:
        raise CompressedRequestError("Expected one complete Zstandard frame")
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise CompressedRequestError("Invalid Zstandard JSON request") from exc


def read_responses_json() -> Any:
    """鉴权后读取压缩体，限制传输大小、解压大小及窗口内存。"""
    encoding = request.headers.get("Content-Encoding", "").strip().lower()
    if encoding in {"", "identity"}:
        return request.get_json(silent=True)
    if encoding != "zstd" or not request.is_json:
        raise CompressedRequestError("Unsupported Responses request encoding", 415)
    if (request.content_length or 0) > MAX_CODEX_BODY_BYTES:
        raise CompressedRequestError("Compressed Codex request is too large", 413)
    data = request.stream.read(
        request.content_length if request.content_length is not None else MAX_CODEX_BODY_BYTES + 1
    )
    if len(data) > MAX_CODEX_BODY_BYTES:
        raise CompressedRequestError("Compressed Codex request is too large", 413)
    return run_blocking(_decode_zstd_json, data)
