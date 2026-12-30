#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上游请求出站脱敏与响应恢复。"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from time import perf_counter
from typing import Any

from gevent.lock import BoundedSemaphore

from ..proxy_core.limits import current_proxy_request
from ..utils.blocking_io import run_blocking
from .privacy_detection import PHONE_RE, detect_spans, is_sensitive_field_name, kind_for_field
from .privacy_span_cache import SpanCache

# 正则匹配会占用 GIL。各入口在协程侧排队，给数据库、配置和 OAuth 文件操作保留线程。
_SCAN_SLOT = BoundedSemaphore(1)

# 进程内只共享随机密钥，相同历史可复用上游前缀缓存，原文映射仍由各请求独立持有。
_PLACEHOLDER_KEY = secrets.token_bytes(32)
PLACEHOLDER_PREFIX = "__LLM_PROXY_REDACTED_"
PLACEHOLDER_RE = re.compile(r"__LLM_PROXY_REDACTED_[A-Z0-9]+(?:_[A-Z0-9]+)*?_\d{4,}_[0-9a-f]{12}__")
MAX_RESTORE_PASSES = 8


@dataclass(frozen=True)
class OutboundPrivacyResult:
    """出站脱敏结果。"""

    body: dict[str, Any]
    context: "OutboundPrivacyContext"


def _literal_placeholders(value: Any) -> Iterator[str]:
    """预留原始请求中已有的占位符，避免回显时把引用文本还原成敏感值。"""
    if isinstance(value, str):
        if PLACEHOLDER_PREFIX in value:
            yield from PLACEHOLDER_RE.findall(value)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _literal_placeholders(key)
            yield from _literal_placeholders(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _literal_placeholders(item)


class OutboundPrivacyContext:
    """单次请求内的占位符映射。"""

    def __init__(self, *, reserved: set[str] | None = None, scope: bytes = b"", cache: SpanCache | None = None) -> None:
        self._reserved = reserved or set()
        self._scope = scope
        self._cache = cache
        self._checked: set[str] = set()
        self._recheck = False
        self.wait_ms = self.scan_ms = 0.0
        self.scanned_chars = self.cache_hits = self.occurrences = 0
        self._original_to_placeholder: dict[str, str] = {}
        self._placeholder_to_original: dict[str, str] = {}
        self._placeholder_kind: dict[str, str] = {}
        self._max_placeholder_length = 0

    def fork(self) -> OutboundPrivacyContext:
        """Hook 重试间隔离新增占位符，避免错误尝试的内容参与恢复。"""
        child = OutboundPrivacyContext(reserved=self._reserved.copy(), scope=self._scope, cache=self._cache)
        child._original_to_placeholder = self._original_to_placeholder.copy()
        child._placeholder_to_original = self._placeholder_to_original.copy()
        child._placeholder_kind = self._placeholder_kind.copy()
        child._max_placeholder_length = self._max_placeholder_length
        child._recheck = True
        child._checked = self._checked
        return child

    @property
    def enabled(self) -> bool:
        return bool(self._placeholder_to_original)

    @property
    def replacement_count(self) -> int:
        return len(self._placeholder_to_original)

    def placeholder_for(self, original: str, kind: str) -> str:
        """为原文分配本次请求内稳定的占位符。"""
        if not original:
            return original
        if self._recheck and original in self._placeholder_to_original:
            return original
        self.occurrences += 1
        existing = self._original_to_placeholder.get(original)
        if existing is not None:
            return existing

        normalized_kind = _normalize_kind(kind)
        prefix = f"{PLACEHOLDER_PREFIX}{normalized_kind}_{len(self._placeholder_to_original) + 1:04d}_"
        # 绑定原文，避免不同请求中同类型、同序号的不同值共用占位符。
        digest = hashlib.blake2s(
            prefix.encode("ascii"), key=self._scope or _PLACEHOLDER_KEY, person=b"mask-v1", digest_size=6
        )
        digest.update(original.encode("utf-8", errors="surrogatepass"))
        # 后续手机号规则也会扫描占位符，冲突时按固定顺序派生下一个后缀。
        while True:
            suffix = digest.hexdigest()
            placeholder = f"{prefix}{suffix}__"
            if not PHONE_RE.search(suffix) and placeholder not in self._reserved:
                break
            digest.update(b"\xff")  # UTF-8 原文中不会出现该字节。

        self._original_to_placeholder[original] = placeholder
        self._placeholder_to_original[placeholder] = original
        self._placeholder_kind[placeholder] = normalized_kind
        self._max_placeholder_length = max(self._max_placeholder_length, len(placeholder))
        return placeholder

    def restore_text(self, text: str) -> str:
        """把下游响应文本中的占位符恢复为原文，嵌套占位符迭代恢复到稳定。"""
        if not self._placeholder_to_original or PLACEHOLDER_PREFIX not in text:
            return text
        restored = text
        for _ in range(MAX_RESTORE_PASSES):
            updated = PLACEHOLDER_RE.sub(lambda match: self._placeholder_to_original.get(match[0], match[0]), restored)
            if updated == restored:
                break
            restored = updated
        return restored

    def restore_stream_text_fragment(self, text: str) -> tuple[str, str]:
        """恢复流式文本片段，并返回需要等待下一片段的尾部。"""
        if not self._placeholder_to_original:
            return text, ""

        pending_start = _find_pending_placeholder_start(text, self._max_placeholder_length)
        if pending_start is None:
            return self.restore_text(text), ""

        restored = self.restore_text(text[:pending_start])
        return restored, text[pending_start:]

    def restore_payload(self, payload: Any) -> Any:
        """递归恢复 JSON 结构中的占位符。"""
        return _restore_value(payload, self)

    def restore_bytes(self, payload: bytes) -> bytes:
        """恢复 UTF-8 字节响应中的占位符，非文本响应保持原样。"""
        if not self._placeholder_to_original or PLACEHOLDER_PREFIX.encode("ascii") not in payload:
            return payload
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            return payload
        restored = self.restore_text(text)
        if restored == text:
            return payload
        return restored.encode("utf-8")


class OutboundPrivacyService:
    """共享识别区间，原文映射只在本次请求或重试副本中保留。"""

    def __init__(self) -> None:
        self._cache = SpanCache()

    def sanitize_request_body(
        self,
        body: dict[str, Any],
        *,
        scope: bytes = b"",
        cache_enabled: bool = False,
        previous: OutboundPrivacyContext | None = None,
    ) -> OutboundPrivacyResult:
        """首次检查和最终报文复核共用扫描名额，复核从独立的映射副本开始。"""
        ctx = (
            previous.fork()
            if previous is not None
            else OutboundPrivacyContext(scope=scope, cache=self._cache if cache_enabled and scope else None)
        )
        if current_proxy_request.get() is None:
            return self._sanitize_body(body, ctx)
        started = perf_counter()
        with _SCAN_SLOT:
            ctx.wait_ms = (perf_counter() - started) * 1000
            return run_blocking(self._sanitize_body, body, ctx)

    @staticmethod
    def _sanitize_body(body: dict[str, Any], context: OutboundPrivacyContext) -> OutboundPrivacyResult:
        started = perf_counter()
        context._reserved.update(_literal_placeholders(body))
        sanitized = _sanitize_value(body, context, path=())
        if context._recheck:
            context._checked = set()
        context.scan_ms = (perf_counter() - started) * 1000
        return OutboundPrivacyResult(body=sanitized, context=context)

    @staticmethod
    def sanitize_request_headers(headers: Mapping[str, str]) -> dict[str, str]:
        """仅透传必要的协议头，认证由服务端另行注入。"""
        allowed = {"accept", "content-type", "user-agent", "anthropic-version", "anthropic-beta", "openai-beta"}
        return {
            k: v
            for k, v in headers.items()
            if k.lower() in allowed and isinstance(v, str) and len(v) <= 512 and not detect_spans(v)
        }


def _sanitize_value(value: Any, context: OutboundPrivacyContext, *, path: tuple[str, ...]) -> Any:
    if isinstance(value, Mapping):
        result = {}
        changed = False
        # 已签名推理内容只在协议指定的载体中豁免，不能通过任意同名业务字段跳过扫描。
        opaque = ()
        if (
            len(path) == 2
            and path[0] == "input"
            and path[1].isdigit()
            and value.get("type") == "reasoning"
            and value.get("encrypted_content")
        ):
            opaque = ("id", "encrypted_content")
        elif (
            len(path) == 4
            and path[0] == "messages"
            and path[2] == "content"
            and value.get("type") in ("thinking", "redacted_thinking")
        ):
            opaque = ("signature", "data")
        for key, item in value.items():
            child = item if key in opaque else _sanitize_value(item, context, path=(*path, str(key)))
            result[key] = child
            changed |= child is not item
        return result if changed else value
    if isinstance(value, (tuple, list)):
        items = [_sanitize_value(item, context, path=(*path, str(i))) for i, item in enumerate(value)]
        if all(a is b for a, b in zip(value, items, strict=True)):
            return value
        return tuple(items) if isinstance(value, tuple) else items
    if not path or path == ("model",) or value is None or isinstance(value, bool):
        return value
    name = path[-2] if len(path) > 1 and path[-1].isdigit() else path[-1]
    if is_sensitive_field_name(name) and isinstance(value, (str, float, int)):
        return context.placeholder_for(str(value), kind_for_field(name))
    if not isinstance(value, str) or not value:
        return value
    if _is_media(value, path):
        return value
    # 仅在协议的参数和工具输出位置解析 JSON。未修改的序列化参数原样透传。
    structured = name in {"arguments", "output"} or (name == "input" and len(path) > 1)
    if structured and value.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            pass
        else:
            sanitized = _sanitize_value(parsed, context, path=(*path, "$json"))
            if sanitized is parsed:
                return value
            return json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"))
    return _sanitize_text(value, context)


def _is_media(text: str, path: tuple[str, ...]) -> bool:
    """只在媒体槽位跳过显式的内嵌数据，普通长文本始终扫描。"""
    media = path[-1] in {"image_url", "image", "audio", "video", "file_data", "mask"} or path[-2:] in {
        ("image_url", "url"),
        ("input_audio", "data"),
        ("source", "data"),
        ("file", "data"),
    }
    if not media:
        return False
    if re.fullmatch(r"(?i)data:(?:image|audio|video|application)/[a-z0-9.+-]+;base64,[a-z0-9+/=_\r\n-]+", text):
        return True
    return len(text) > 4096 and re.fullmatch(r"[A-Za-z0-9+/=\r\n]+", text) is not None


def _sanitize_text(text: str, context: OutboundPrivacyContext) -> str:
    """使用原文坐标渲染，命中缓存时也重新从本次输入取值。"""
    if context._recheck and text in context._checked:
        return text
    cache = context._cache
    key = cache.key(context._scope, text) if cache is not None else None
    spans = cache.lookup(context._scope, key) if key is not None else None
    if spans is None:
        spans = detect_spans(text)
        context.scanned_chars += len(text)
        if key is not None:
            cache.store(context._scope, key, spans)
    else:
        context.cache_hits += 1
    if not spans:
        result = text
    else:
        parts = []
        cursor = 0
        for span in spans:
            parts.append(text[cursor : span.start])
            parts.append(context.placeholder_for(text[span.start : span.end], span.kind))
            cursor = span.end
        parts.append(text[cursor:])
        result = "".join(parts)
    if not context._recheck:
        context._checked.add(result)
    return result


def _restore_value(value: Any, context: OutboundPrivacyContext) -> Any:
    if isinstance(value, str):
        return context.restore_text(value)

    if isinstance(value, Mapping):
        if value.get("type") in (
            "tool_use",
            "server_tool_use",
            "tool_result",
            "function_call",
            "mcp_call",
            "error",
            "thinking",
            "redacted_thinking",
        ):
            return value
        changed = False
        result: dict[Any, Any] = {}
        for key, item in value.items():
            restored_item = (
                item
                if key
                in {
                    "tool_calls",
                    "tool_use",
                    "function_call",
                    "arguments",
                    "partial_json",
                    "error",
                    "url",
                    "signature",
                    "encrypted_content",
                }
                else _restore_value(item, context)
            )
            result[key] = restored_item
            changed = changed or restored_item is not item
        return result if changed else value

    if isinstance(value, list):
        changed = False
        items: list[Any] = []
        for item in value:
            restored_item = _restore_value(item, context)
            items.append(restored_item)
            changed = changed or restored_item is not item
        return items if changed else value

    if isinstance(value, tuple):
        changed = False
        items = []
        for item in value:
            restored_item = _restore_value(item, context)
            items.append(restored_item)
            changed = changed or restored_item is not item
        return tuple(items) if changed else value

    return value


def _find_pending_placeholder_start(text: str, max_length: int) -> int | None:
    search_pos = 0
    last_complete_end = 0
    while True:
        prefix_index = text.find(PLACEHOLDER_PREFIX, search_pos)
        if prefix_index < 0:
            break
        match = PLACEHOLDER_RE.match(text, prefix_index)
        if match is None:
            # 长度已超过本次请求可能产生的占位符，原样输出并继续寻找下一段。
            if len(text) - prefix_index < max_length:
                return prefix_index
            search_pos = prefix_index + len(PLACEHOLDER_PREFIX)
            continue
        last_complete_end = match.end()
        search_pos = match.end()

    max_suffix_length = min(len(PLACEHOLDER_PREFIX) - 1, len(text))
    for suffix_length in range(max_suffix_length, 0, -1):
        suffix_start = len(text) - suffix_length
        if suffix_start >= last_complete_end and PLACEHOLDER_PREFIX.startswith(text[-suffix_length:]):
            return suffix_start
    return None


def _normalize_kind(kind: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9]+", "_", kind).strip("_").upper()
    return normalized or "SECRET"
