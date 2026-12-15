"""按字节增量识别 SSE 事件与 NDJSON 行，完整分帧后再解码 UTF-8。"""

from __future__ import annotations

import re
from collections.abc import Iterator

_SSE_END = re.compile(rb"\n\r?\n")
_LINE_END = re.compile(rb"\n")
OBSERVATION_LIMIT = 1024 * 1024


class StreamEventTooLarge(ValueError):
    """单条上游事件超过允许的缓冲大小。"""


class StreamFrames:
    """只扫描新增字节和最多两个边界字节，按帧限制缓冲区。"""

    def __init__(self, *, ndjson: bool, max_bytes: int, observe: bool = False):
        self._separator = _LINE_END if ndjson else _SSE_END
        self._overlap = 0 if ndjson else 2
        self._partial = (b"\r",) if ndjson else (b"\n", b"\r", b"\r\n", b"\n\r", b"\r\n\r")
        self._limit = max_bytes
        self._observe = observe
        self._buffer = bytearray()
        self._discarding = False
        self.skipped = False

    def _overflow(self) -> None:
        if not self._observe:
            raise StreamEventTooLarge(f"Upstream stream event exceeds {self._limit} bytes")
        # 统计侧只跳过当前超大事件，不能把它的后半段当成新的事件。
        self.skipped = True
        self._discarding = True

    def feed(self, chunk: bytes | str) -> Iterator[str]:
        if not chunk:
            return
        data = chunk.encode("utf-8") if isinstance(chunk, str) else chunk
        # 避免为一次性返回的超大 HTTP 块再分配同样大的缓冲。
        for offset in range(0, len(data), 65536):
            block = data[offset : offset + 65536]
            buf = self._buffer
            scan = max(0, len(buf) - self._overlap)
            buf.extend(block)
            start = 0
            for match in self._separator.finditer(buf, scan):
                end = match.start()
                if end > start and buf[end - 1] == 13:
                    end -= 1
                if end - start > self._limit:
                    self._overflow()
                if not self._discarding and end > start:
                    yield buf[start:end].decode("utf-8", errors="replace" if self._observe else "strict")
                self._discarding = False
                start = match.end()
            if start:
                del buf[:start]
            # 未完整的分隔符还可能包含 CR、LF、CR 三个字节。
            excess = len(buf) - self._limit
            if excess > 0 and (excess > self._overlap + 1 or buf[self._limit :] not in self._partial):
                self._overflow()
            if self._discarding and len(buf) > self._overlap:
                del buf[: len(buf) - self._overlap]

    def finish(self) -> str:
        buf, self._buffer = self._buffer, bytearray()
        if len(buf) > self._limit:
            self._overflow()
        if self._discarding:
            return ""
        return buf.decode("utf-8", errors="replace" if self._observe else "strict")
