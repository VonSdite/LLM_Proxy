"""在响应转换之前观测每次上游调用，独立于客户端请求的最终结果。"""

from __future__ import annotations

import json
from contextvars import ContextVar
from dataclasses import replace

import requests

from ..external.stream_probe import iter_stream_bytes
from ..proxy_core.decoders import decode_stream_events
from ..proxy_core.image_calls import ImageCalls
from ..proxy_core.limits import ProxyInterrupted
from ..proxy_core.stream_frames import OBSERVATION_LIMIT, StreamEventTooLarge, StreamFrames
from .proxy_transport_gateway import ProxyTransportGateway

attempt_recorder = ContextVar("upstream_attempt_recorder", default=None)


class ObservedResponse:
    """透传原始响应；读取结束、错误和关闭共用幂等结果提交。"""

    def __init__(
        self,
        response,
        record,
        target_model,
        *,
        stream,
        stream_format="sse_json",
        actual_model=None,
        upstream_protocol=None,
    ):
        self.response = response
        self.record = record
        self.target_model = target_model
        self.actual_model = actual_model
        self.upstream_protocol = upstream_protocol
        self.stream = stream
        self.stream_format = stream_format
        self.done = False
        self.model = None
        self.images = ImageCalls()
        self.frames = StreamFrames(ndjson=stream_format == "ndjson", max_bytes=OBSERVATION_LIMIT, observe=True)
        if response.status_code >= 400:
            self.finish("error")
        elif response.status_code >= 300:
            self.finish("exception")

    def __getattr__(self, name):
        return getattr(self.response, name)

    def finish(self, outcome):
        if self.done:
            return
        self.done = True
        images = self.images.summary()
        self.record(
            {
                "target_model_id": self.target_model,
                "actual_request_model": self.actual_model,
                "upstream_protocol": self.upstream_protocol,
                "response_model": self.model,
                **({"image_calls": images} if images else {}),
                "outcome": outcome,
                "http_status": self.response.status_code,
            }
        )

    def payload(self, payload, event_name=None):
        if not isinstance(payload, dict):
            return
        nested = payload.get("response") or payload.get("message") or {}
        if not isinstance(nested, dict):
            nested = {}
        model = payload.get("model") or nested.get("model")
        if isinstance(model, str):
            self.model = model
        kind = payload.get("type") or event_name
        self.images.observe(payload, kind)
        if (
            payload.get("error")
            or nested.get("error")
            or kind in {"error", "response.failed"}
            or nested.get("status") == "failed"
            or payload.get("status") == "failed"
        ):
            self.finish("error")
        elif kind in {"response.cancelled", "response.canceled"}:
            self.finish("cancelled")
        elif kind in {"response.completed", "response.done", "response.incomplete", "message_stop"}:
            self.finish("success")
        elif self.stream_format == "ndjson" and payload.get("done") is True:
            self.finish("success")

    def event(self, event):
        data = (
            event.strip()
            if self.stream_format == "ndjson"
            else "\n".join(line[5:].lstrip(" ") for line in event.splitlines() if line.startswith("data:")).strip()
        )
        if data == "[DONE]":
            self.finish("success")
            return
        try:
            self.payload(json.loads(data))
        except (ValueError, TypeError):
            pass

    def feed(self, chunk):
        if self.done or self.stream_format == "raw_text":
            return
        for event in self.frames.feed(chunk):
            self.event(event)
            if self.done:
                return

    def end_stream(self):
        tail = self.frames.finish()
        if tail.strip():
            self.event(tail)
        # 纯文本以正常 EOF 为终点；事件流需要协议终止事件。
        self.finish("success" if self.stream_format == "raw_text" else "exception")

    def iter_content(self, *args, **kwargs):
        def observed_chunks():
            chunks = (
                iter_stream_bytes(self.response)
                if self.stream and not args and kwargs in ({}, {"chunk_size": None})
                else self.response.iter_content(*args, **kwargs)
            )
            for chunk in chunks:
                self.feed(chunk)
                yield chunk

        return self.track_stream(observed_chunks())

    def track_stream(self, items):
        """统一处理原始字节流和已解码事件流的结束与异常。"""
        try:
            yield from items
        except ProxyInterrupted as exc:
            self.finish("cancelled" if exc.cancelled else "exception")
            raise
        except (requests.exceptions.RequestException, OSError, StreamEventTooLarge):
            self.finish("exception")
            raise
        else:
            self.end_stream()

    @property
    def content(self):
        try:
            value = self.response.content
        except ProxyInterrupted as exc:
            self.finish("cancelled" if exc.cancelled else "exception")
            raise
        except (requests.exceptions.RequestException, OSError):
            self.finish("exception")
            raise
        if isinstance(value, (bytes, str)) and not self.done:
            if self.stream:
                self.feed(value)
                self.end_stream()
            else:
                try:
                    self.payload(json.loads(value))
                except (ValueError, TypeError):
                    self.finish("exception")
                else:
                    self.finish("success")
        return value

    @property
    def text(self):
        self.content
        return self.response.text

    def json(self, **kwargs):
        try:
            payload = self.response.json(**kwargs)
        except ProxyInterrupted as exc:
            self.finish("cancelled" if exc.cancelled else "exception")
            raise
        except (requests.exceptions.RequestException, OSError, ValueError):
            self.finish("exception")
            raise
        self.payload(payload)
        self.finish("success")
        return payload

    def close(self):
        try:
            return self.response.close()
        finally:
            # 未读完即关闭可能来自客户端或内部处理，单列中止，不计上游失败。
            self.finish("cancelled")


def iter_upstream_events(response, stream_format, on_chunk=None):
    """转发与统计复用同一次解码，保留大型终止事件中的状态和模型名。"""
    observer = response if isinstance(response, ObservedResponse) else None
    raw = observer.response if observer is not None else response

    def chunks():
        for chunk in iter_stream_bytes(raw):
            if chunk and on_chunk is not None:
                on_chunk(chunk)
            yield chunk

    def events():
        for event in decode_stream_events(chunks(), stream_format):
            if observer is not None and not observer.done:
                if event.kind == "done":
                    observer.finish("success")
                elif event.kind == "json":
                    observer.payload(event.payload, event.event)
                elif stream_format == "sse_text":
                    observer.event(event.raw)
            yield event

    return observer.track_stream(events()) if observer is not None else events()


def _open(call, target_model, *, opened, actual_model=None, upstream_protocol=None):
    record = attempt_recorder.get()
    if record is None:
        return call()
    try:
        result = call()
    except (requests.exceptions.RequestException, OSError, ProxyInterrupted) as exc:
        record(
            {
                "target_model_id": target_model,
                "actual_request_model": actual_model,
                "upstream_protocol": upstream_protocol,
                "response_model": None,
                "outcome": "cancelled" if isinstance(exc, ProxyInterrupted) and exc.cancelled else "exception",
                "http_status": None,
            }
        )
        raise
    if opened:
        result = ProxyTransportGateway.coerce_opened_response(result)
        return replace(
            result,
            response=ObservedResponse(
                result.response,
                record,
                target_model,
                stream=result.is_stream,
                stream_format=result.stream_format,
                actual_model=actual_model,
                upstream_protocol=upstream_protocol,
            ),
        )
    stream = "text/event-stream" in str(result.headers.get("Content-Type", "")).lower()
    return ObservedResponse(
        result,
        record,
        target_model,
        stream=stream,
        actual_model=actual_model,
        upstream_protocol=upstream_protocol,
    )


def observe_opened(call, target_model, *, actual_model=None, upstream_protocol=None):
    return _open(
        call,
        target_model,
        opened=True,
        actual_model=actual_model,
        upstream_protocol=upstream_protocol,
    )


def observe_response(call, target_model, *, actual_model=None, upstream_protocol=None):
    return _open(
        call,
        target_model,
        opened=False,
        actual_model=actual_model,
        upstream_protocol=upstream_protocol,
    )
