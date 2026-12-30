"""按可信调用范围隔离的进程内文本识别缓存。"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections import OrderedDict
from dataclasses import dataclass, field
from time import monotonic

from gevent.monkey import get_original

from .privacy_detection import SensitiveSpan

# 策略更新随进程重启清空。内容键只用于本地识别，不与上游占位符或会话共享。
_SCOPE_KEY = secrets.token_bytes(32)
_MAX_SCOPES = 32
_MAX_ENTRIES = 512
_MAX_SPANS = 4096
_TTL_SECONDS = 300
_MIN_CHARS = 256
_MAX_CHARS = 2_000_000


def privacy_scope(*parts: str) -> bytes:
    """隔离调用身份、上游、模型、协议及策略，缓存中不保存这些原始字段。"""
    return hashlib.blake2s(
        json.dumps(parts, ensure_ascii=True).encode("ascii"), key=_SCOPE_KEY, digest_size=32
    ).digest()


@dataclass
class _Bucket:
    entries: OrderedDict[bytes, tuple[float, tuple[SensitiveSpan, ...]]] = field(default_factory=OrderedDict)
    count: int = 0


class SpanCache:
    """仅缓存完整扫描后的不可变原文区间，含空结果。锁内只执行短时间的表操作。"""

    def __init__(self) -> None:
        self._buckets: OrderedDict[bytes, _Bucket] = OrderedDict()
        self._lock = get_original("_thread", "allocate_lock")()

    @staticmethod
    def key(scope: bytes, text: str) -> bytes | None:
        # 仅对独立、无需路径上下文的自由文本启用。结构化字段优先单独处理。
        if not scope or not _MIN_CHARS <= len(text) <= _MAX_CHARS:
            return None
        return hashlib.blake2s(
            text.encode("utf-8", "surrogatepass"), key=scope, person=b"span-v1", digest_size=16
        ).digest()

    def lookup(self, scope: bytes, key: bytes) -> tuple[SensitiveSpan, ...] | None:
        with self._lock:
            bucket = self._buckets.get(scope)
            if bucket is None or key not in bucket.entries:
                return None
            expiry, spans = bucket.entries[key]
            if expiry <= monotonic():
                del bucket.entries[key]
                bucket.count -= len(spans)
                return None
            bucket.entries.move_to_end(key)
            self._buckets.move_to_end(scope)
            return spans

    def store(self, scope: bytes, key: bytes, spans: tuple[SensitiveSpan, ...]) -> None:
        if len(spans) > _MAX_SPANS:
            return
        with self._lock:
            bucket = self._buckets.get(scope)
            if bucket is None:
                bucket = self._buckets[scope] = _Bucket()
                if len(self._buckets) > _MAX_SCOPES:
                    self._buckets.popitem(last=False)
            self._buckets.move_to_end(scope)
            previous = bucket.entries.pop(key, None)
            if previous:
                bucket.count -= len(previous[1])
            bucket.entries[key] = (monotonic() + _TTL_SECONDS, spans)
            bucket.count += len(spans)
            while len(bucket.entries) > _MAX_ENTRIES or bucket.count > _MAX_SPANS:
                _, (_, evicted) = bucket.entries.popitem(last=False)
                bucket.count -= len(evicted)
