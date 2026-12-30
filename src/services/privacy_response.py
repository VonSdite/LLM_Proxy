"""按下游协议将敏感原文仅恢复到展示文本。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..proxy_core.contracts import DownstreamChunk
from .outbound_privacy import OutboundPrivacyContext

# 仅保存未完成的短尾部，不保留整段上游响应，避免结束时重复发送工具调用。
_MAX_CHANNELS = 128
_Channel = tuple[str | int, ...]


def _display_content(value: Any, restore: Callable[[str], str]) -> Any:
    """恢复消息正文和文本块，跳过工具、图片、推理和协议元数据。"""
    if isinstance(value, str):
        return restore(value)
    if isinstance(value, list):
        return [
            {**part, "text": restore(part["text"])}
            if isinstance(part, dict)
            and part.get("type") in ("text", "output_text")
            and isinstance(part.get("text"), str)
            else part
            for part in value
        ]
    return value


def _message(value: Any, restore: Callable[[str], str]) -> Any:
    if (
        not isinstance(value, dict)
        or "content" not in value
        or value.get("role", "assistant") != "assistant"
        or value.get("type", "message") != "message"
    ):
        return value
    return {**value, "content": _display_content(value["content"], restore)}


def restore_display(payload: Any, context: OutboundPrivacyContext | None) -> Any:
    """只授权普通聊天输出，完整响应和流式快照共用相同字段规则。"""
    if context is None or not context.enabled:
        return payload
    if isinstance(payload, str):
        return context.restore_text(payload)
    if not isinstance(payload, dict) or payload.get("error") or payload.get("type") == "error":
        return payload
    restore = context.restore_text
    result = dict(payload)
    if isinstance(payload.get("choices"), list):
        result["choices"] = [
            {**choice, "message": _message(choice["message"], restore)}
            if isinstance(choice, dict) and "message" in choice
            else choice
            for choice in payload["choices"]
        ]
    if isinstance(payload.get("output"), list):
        result["output"] = [_message(item, restore) for item in payload["output"]]
    if isinstance(payload.get("output_text"), str):
        result["output_text"] = restore(payload["output_text"])
    if isinstance(payload.get("data"), list):
        result["data"] = [
            {**item, "revised_prompt": restore(item["revised_prompt"])}
            if isinstance(item, dict) and isinstance(item.get("revised_prompt"), str)
            else item
            for item in payload["data"]
        ]
    if "content" in payload:
        result = _message(result, restore)
    return result


class StreamPrivacyRestorer:
    """按逻辑输出通道拼接增量，完整快照独立恢复。"""

    def __init__(self, privacy_context: OutboundPrivacyContext | None) -> None:
        self._privacy_context = privacy_context
        self._pending: dict[_Channel, tuple[str, DownstreamChunk]] = {}

    @property
    def enabled(self) -> bool:
        return self._privacy_context is not None and self._privacy_context.enabled

    def flush(self) -> list[DownstreamChunk]:
        chunks = [chunk for _, chunk in self._pending.values()]
        self._pending.clear()
        return chunks

    def _fragment(self, key: _Channel, text: str, make: Callable[[str], DownstreamChunk]) -> str:
        assert self._privacy_context is not None
        previous = self._pending.pop(key, None)
        if previous is not None:
            text = previous[0] + text
        restored, tail = self._privacy_context.restore_stream_text_fragment(text)
        if tail:
            if len(self._pending) >= _MAX_CHANNELS:
                return restored + tail
            self._pending[key] = (tail, make(tail))
        return restored

    def restore_chunk(self, chunk: DownstreamChunk) -> list[DownstreamChunk]:
        if not self.enabled:
            return [chunk]
        ctx = self._privacy_context
        assert ctx is not None
        if chunk.kind == "done":
            return [*self.flush(), chunk]
        data = chunk.payload
        if chunk.kind == "text" and isinstance(data, str):
            if chunk.event not in (None, "", "message", "response.output_text.delta"):
                return [chunk]

            def plain(text):
                return DownstreamChunk(kind="text", payload=text, event=chunk.event)

            return [plain(self._fragment(("text", chunk.event or ""), data, plain))]
        if not isinstance(data, dict):
            return [chunk]
        event = data.get("type") or chunk.event or ""
        if data.get("error") or event in ("error", "response.failed", "response.cancelled"):
            self._pending.clear()
            return [chunk]

        def emit(payload):
            return DownstreamChunk(kind="json", payload=payload, event=chunk.event)

        def finish(key):
            tail = self._pending.pop(key, None)
            if tail is not None:
                before.append(tail[1])

        before = []
        result = dict(data)
        if isinstance(data.get("choices"), list):
            choices = []
            for position, choice in enumerate(data["choices"]):
                if not isinstance(choice, dict):
                    choices.append(choice)
                    continue
                idx = choice.get("index", position)
                key = ("chat", str(idx))
                delta = choice.get("delta")
                if isinstance(delta, dict) and isinstance(delta.get("content"), str):

                    def chat_tail(text, index=idx):
                        meta = {k: data[k] for k in ("id", "object", "created", "model") if k in data}
                        return emit({**meta, "choices": [{"index": index, "delta": {"content": text}}]})

                    content = self._fragment(key, delta["content"], chat_tail)
                    if choice.get("finish_reason") is not None and key in self._pending:
                        content += self._pending.pop(key)[0]
                    choice = {**choice, "delta": {**delta, "content": content}}
                if choice.get("finish_reason") is not None:
                    finish(key)
                choices.append(choice)
            result["choices"] = choices
        elif event in ("response.output_text.delta", "response.output_text.done"):
            key = (
                "responses",
                str(data.get("item_id", "")),
                str(data.get("output_index", 0)),
                str(data.get("content_index", 0)),
            )
            if event.endswith(".done"):
                finish(key)
                if isinstance(data.get("text"), str):
                    result["text"] = ctx.restore_text(data["text"])
            elif isinstance(data.get("delta"), str):

                def response_tail(text):
                    meta = {
                        k: data[k]
                        for k in ("type", "item_id", "output_index", "content_index", "sequence_number")
                        if k in data
                    }
                    return emit({**meta, "delta": text})

                result["delta"] = self._fragment(key, data["delta"], response_tail)
        elif event in ("content_block_delta", "content_block_stop"):
            key = ("claude", str(data.get("index", 0)))
            delta = data.get("delta")
            if event == "content_block_stop":
                finish(key)
            elif isinstance(delta, dict) and delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):

                def block_tail(text):
                    return emit(
                        {
                            "type": "content_block_delta",
                            "index": data.get("index", 0),
                            "delta": {"type": "text_delta", "text": text},
                        }
                    )

                result["delta"] = {**delta, "text": self._fragment(key, delta["text"], block_tail)}
        elif event in ("response.completed", "response.done", "response.incomplete", "message_stop"):
            before.extend(self.flush())
            if "response" in data:
                result["response"] = restore_display(data["response"], ctx)
        elif event in ("response.output_item.added", "response.output_item.done") and "item" in data:
            result["item"] = _message(data["item"], ctx.restore_text)
        elif event in ("response.content_part.added", "response.content_part.done", "content_block_start"):
            name = "content_block" if event == "content_block_start" else "part"
            if name in data:
                result[name] = _display_content([data[name]], ctx.restore_text)[0]
        return [*before, emit(result)]
