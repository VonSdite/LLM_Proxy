#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Stream decoders for multiple upstream formats."""

from __future__ import annotations

import codecs
import json
import time
from collections.abc import Iterable, Iterator
from typing import TypeVar

from gevent import sleep

from .contracts import StreamEvent
from .limits import DEFAULT_LIMITS, current_proxy_request
from .stream_frames import StreamFrames

KNOWN_STREAM_FORMATS = {
    "auto",
    "sse_json",
    "sse_text",
    "ndjson",
    "raw_text",
    "nonstream",
}


def resolve_stream_format(
    preferred_format: str | None,
    content_type: str,
    transport: str,
) -> str:
    del transport
    normalized = str(preferred_format or "").strip().lower() or "auto"
    if normalized not in KNOWN_STREAM_FORMATS:
        raise ValueError(f"Unsupported stream format: {preferred_format}")
    if normalized != "auto":
        return normalized

    lowered_content_type = (content_type or "").lower()
    if "text/event-stream" in lowered_content_type:
        return "sse_json"
    if "x-ndjson" in lowered_content_type or "ndjson" in lowered_content_type or "jsonl" in lowered_content_type:
        return "ndjson"
    if lowered_content_type.startswith("text/"):
        return "raw_text"
    return "nonstream"


_T = TypeVar("_T")


def _cooperative(items: Iterable[_T]) -> Iterator[_T]:
    """密集数据每八次检查时间片，正延迟允许 Hub 轮询新的套接字事件。"""
    deadline = time.monotonic() + 0.001
    for index, item in enumerate(items, 1):
        if index % 8 == 0 and time.monotonic() >= deadline:
            sleep(0.001)
            deadline = time.monotonic() + 0.001
        yield item


def decode_stream_events(chunks: Iterable[bytes], stream_format: str) -> Iterator[StreamEvent]:
    """限制未完成事件的大小，遇到协议终止标记即停止读取。"""
    normalized = str(stream_format).strip().lower()
    if normalized == "raw_text":
        yield from _decode_raw_text_events(_cooperative(chunks))
        return
    if normalized not in {"sse_json", "sse_text", "ndjson"}:
        raise ValueError(f"Unsupported stream decoder format: {stream_format}")

    state = current_proxy_request.get()
    limits = state.limits if state else DEFAULT_LIMITS
    frames = StreamFrames(ndjson=normalized == "ndjson", max_bytes=limits.max_stream_event_bytes)
    # 分片与事件两层分别让出调度，兼顾大事件拆成大量碎片和单个块包含大量事件。
    complete = (frame for chunk in _cooperative(chunks) for frame in frames.feed(chunk))
    for frame in _cooperative(complete):
        for event in _parse_frame(frame, normalized):
            yield event
            if _is_stream_end(event, normalized):
                return
    tail = frames.finish()
    if tail.strip():
        yield from _parse_frame(tail, normalized)


def _is_stream_end(event: StreamEvent, stream_format: str) -> bool:
    """只依据上游协议终止标记停止读取，finish_reason 之后仍可能有 usage。"""
    if event.kind == "done":
        return True
    if event.kind != "json" or not isinstance(event.payload, dict):
        return False
    kind = event.payload.get("type") or event.event
    return kind in (
        "message_stop",
        "response.completed",
        "response.done",
        "response.incomplete",
        "response.failed",
        "response.cancelled",
        "response.canceled",
    ) or (stream_format == "ndjson" and event.payload.get("done") is True)


def _parse_frame(frame: str, stream_format: str) -> Iterator[StreamEvent]:
    if stream_format == "ndjson":
        if line := frame.strip():
            yield from _parse_json_line(line)
    else:
        yield from _parse_sse_event(frame, parse_json=stream_format == "sse_json")


def _parse_sse_event(event_text: str, *, parse_json: bool) -> Iterator[StreamEvent]:
    normalized = event_text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.strip():
        return

    event_name: str | None = None
    data_lines: list[str] = []
    for raw_line in normalized.split("\n"):
        if raw_line.startswith(":"):
            continue
        if raw_line.startswith("event:"):
            event_name = raw_line[6:].strip() or None
            continue
        if raw_line.startswith("data:"):
            data_lines.append(raw_line[5:].strip())
            continue

    if not data_lines:
        return

    data_text = "\n".join(data_lines).strip()
    if not data_text:
        return
    if data_text == "[DONE]":
        yield StreamEvent(kind="done", payload="[DONE]", raw=data_text, event=event_name)
        return

    if parse_json:
        try:
            payload = json.loads(data_text)
        except json.JSONDecodeError:
            yield StreamEvent(kind="text", payload=data_text, raw=normalized, event=event_name)
            return
        yield StreamEvent(kind="json", payload=payload, raw=data_text, event=event_name)
        return

    yield StreamEvent(kind="text", payload=data_text, raw=normalized, event=event_name)


def _parse_json_line(line: str) -> Iterator[StreamEvent]:
    if line == "[DONE]":
        yield StreamEvent(kind="done", payload="[DONE]", raw=line)
        return
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        yield StreamEvent(kind="text", payload=line, raw=line)
        return
    yield StreamEvent(kind="json", payload=payload, raw=line)


def _decode_raw_text_events(chunks: Iterable[bytes]) -> Iterator[StreamEvent]:
    decoder = codecs.getincrementaldecoder("utf-8")()
    for chunk in chunks:
        if not chunk:
            continue
        text = decoder.decode(chunk)
        if text:
            yield StreamEvent(kind="text", payload=text, raw=text)

    tail = decoder.decode(b"", final=True)
    if tail:
        yield StreamEvent(kind="text", payload=tail, raw=tail)
