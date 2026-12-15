#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上游流式响应探测工具。"""

from collections.abc import Callable, Iterator
from typing import Any

import requests
from urllib3.exceptions import HTTPError, ReadTimeoutError
from urllib3.response import HTTPResponse

STREAM_READ_SIZE = 64 * 1024


def iter_stream_bytes(response: Any) -> Iterator[bytes]:
    """限制单次网络读取大小。没有 HTTP 分块的长连接也应立即交付可用字节。"""
    raw = getattr(response, "raw", None)
    if isinstance(response, requests.Response) and isinstance(raw, HTTPResponse) and not raw.chunked:
        try:
            while block := raw.read1(STREAM_READ_SIZE, decode_content=True):
                yield block
        except ReadTimeoutError as exc:
            raise requests.ReadTimeout(str(exc)) from exc
        except HTTPError as exc:
            raise requests.ConnectionError(str(exc)) from exc
        return
    yield from response.iter_content(chunk_size=STREAM_READ_SIZE)


class StaticUpstreamResponse:
    """为非 requests 响应提供统一元数据与关闭能力。"""

    def __init__(
        self,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        on_close: Callable[[], None] | None = None,
    ):
        self.status_code = status_code
        self.headers = headers or {}
        self._on_close = on_close

    def close(self) -> None:
        if self._on_close is None:
            return
        on_close = self._on_close
        self._on_close = None
        on_close()


class PrefetchedStreamResponse:
    def __init__(self, response: Any, first_chunk: bytes, chunks: Iterator[bytes] | None = None):
        self._chunks = chunks
        self._response = response
        self._first_chunk = first_chunk
        self.status_code = response.status_code
        self.headers = response.headers

    def iter_content(self, chunk_size: int | None = None) -> Iterator[bytes]:
        if self._first_chunk:
            yield self._first_chunk
            self._first_chunk = b""
        if self._chunks is not None:
            yield from self._chunks
        else:
            yield from self._response.iter_content(chunk_size=chunk_size)

    def close(self) -> None:
        self._response.close()


class BufferedUpstreamResponse:
    def __init__(self, response: Any, body: bytes):
        self._response = response
        self.content = body
        self.status_code = response.status_code
        self.headers = response.headers

    def close(self) -> None:
        self._response.close()


def looks_like_sse_chunk(chunk: bytes) -> bool:
    if not chunk:
        return False
    text = chunk.decode("utf-8", errors="ignore").lstrip()
    return text.startswith("data:") or text.startswith("event:") or text.startswith(":")


def probe_stream_response(upstream_response: Any) -> tuple[Any, bool]:
    chunks = iter_stream_bytes(upstream_response)
    try:
        # HTTP 分块边界可能落在 data: 或 event: 内，不能因此按普通 JSON 等到 EOF。
        prefix = bytearray()
        for chunk in chunks:
            if not chunk:
                continue
            prefix.extend(chunk)
            if looks_like_sse_chunk(prefix):
                return PrefetchedStreamResponse(upstream_response, bytes(prefix), chunks), True
            token = prefix.lstrip()
            if len(prefix) >= 256 or not (b"data:".startswith(token) or b"event:".startswith(token)):
                break
        return BufferedUpstreamResponse(upstream_response, bytes(prefix) + b"".join(chunks)), False
    except BaseException:
        upstream_response.close()
        raise
