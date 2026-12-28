"""流式翻译、协议聚合与请求记录共用的增量文本缓冲。"""

from io import StringIO
from typing import Any


class _IndexedParts:
    """上游序号可能乱序或不连续，空间占用仅随实际收到的块数量增长。"""

    def __init__(self, existing: Any):
        self.items = dict(enumerate(existing)) if isinstance(existing, list) else {}
        self.next_index = len(self.items)


def indexed_part(target: dict[str, Any], field: str, raw_index: Any, *, default: int | None = 0) -> dict[str, Any]:
    """按序号合并工具或内容块，缺失序号时可指定默认位置或追加到末尾。"""
    parts = target.get(field)
    if not isinstance(parts, _IndexedParts):
        target[field] = parts = _IndexedParts(parts)
    try:
        index = int(raw_index)
    except (TypeError, ValueError, OverflowError):
        index = parts.next_index if default is None else default
    parts.next_index = max(parts.next_index, index + 1)
    part = parts.items.get(index)
    if not isinstance(part, dict):
        parts.items[index] = part = {}
    return part


def append_text_delta(target: dict[str, Any], field: str, delta: str) -> None:
    """只在字段收到第二段文本时分配缓冲，追加时避免反复复制整个前缀。"""
    current = target.get(field)
    if not current:
        target[field] = delta
        return
    if not isinstance(current, StringIO):
        buffer = StringIO()
        buffer.write(str(current))
        target[field] = current = buffer
    current.write(delta)


def accumulated_text(target: dict[str, Any], field: str) -> str:
    """读取当前文本，用于引用位置、完整事件补齐和终止事件。"""
    value = target.get(field)
    return value.getvalue() if isinstance(value, StringIO) else str(value or "")


def finish_text_fields(target: dict[str, Any]) -> None:
    """聚合结束时将本层文本缓冲还原为字符串，按序号输出实际收到的块。"""
    for field, value in target.items():
        if isinstance(value, StringIO):
            target[field] = value.getvalue()
        elif isinstance(value, _IndexedParts):
            target[field] = [value.items[index] for index in sorted(value.items)]


def finish_chat_message(message: dict[str, Any]) -> None:
    """还原 Chat 消息、音频和工具参数中的文本。"""
    finish_text_fields(message)
    for key in ("audio", "function_call"):
        if isinstance(message.get(key), dict):
            finish_text_fields(message[key])
    calls = message.get("tool_calls")
    if isinstance(calls, list):
        for tool in calls:
            if isinstance(tool, dict) and isinstance(tool.get("function"), dict):
                finish_text_fields(tool["function"])


def finish_response_item(item: dict[str, Any]) -> None:
    """还原 Responses 输出项的工具参数、正文和推理摘要。"""
    finish_text_fields(item)
    for key in ("content", "summary"):
        parts = item.get(key)
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict):
                    finish_text_fields(part)
