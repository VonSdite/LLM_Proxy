"""从 Responses 的工具声明和实际输出中提取有界的图片调用摘要。"""

import re
from typing import Any

_MAX_CALLS = 128
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
_SIZE = re.compile(r"[1-9]\d{0,4}x[1-9]\d{0,4}")
_STATUS = {"completed", "failed", "cancelled", "incomplete"}
_QUALITY = {"low", "medium", "high", "standard", "hd"}


def _field(pattern: re.Pattern, value: Any) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def normalize_image_calls(calls: Any) -> list[dict]:
    """导入和实时写入共用白名单，禁止保存图片、提示词和任意附加字段。"""
    if not isinstance(calls, list):
        return []
    result = []
    for item in calls[:_MAX_CALLS]:
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        quality = item.get("quality")
        result.append(
            {
                "model": _field(_MODEL, item.get("model")),
                "quality": quality if isinstance(quality, str) and quality in _QUALITY else None,
                "size": _field(_SIZE, item.get("size")),
                "status": status if isinstance(status, str) and status in _STATUS else "incomplete",
            }
        )
    return result


class ImageCalls:
    """每次上游尝试独立收集。同一输出项在增量和最终列表中只算一次。"""

    def __init__(self):
        self._models: set[str] = set()
        self._calls: dict[str, dict] = {}
        self._indexes: dict[int, str] = {}

    def observe(self, payload: dict, kind: str | None) -> None:
        response = payload.get("response")
        if not isinstance(response, dict):
            response = payload
        tools = response.get("tools")
        if isinstance(tools, list):
            for tool in tools:
                if isinstance(tool, dict) and tool.get("type") == "image_generation":
                    model = _field(_MODEL, tool.get("model"))
                    if model and len(self._models) < 2:
                        self._models.add(model)
        output = response.get("output")
        if isinstance(output, list):
            for index, item in enumerate(output):
                self._observe_item(item, index)
        if kind in ("response.output_item.added", "response.output_item.done"):
            self._observe_item(payload.get("item"), payload.get("output_index"))
        elif isinstance(kind, str) and kind.startswith("response.image_generation_call."):
            self._observe_item(
                {"type": "image_generation_call", "id": payload.get("item_id"), "status": kind.rsplit(".", 1)[-1]},
                payload.get("output_index"),
            )

    def _observe_item(self, item: Any, index: Any) -> None:
        if not isinstance(item, dict) or item.get("type") != "image_generation_call":
            return
        item_id = _field(_MODEL, item.get("id"))
        valid_index = type(index) is int and index >= 0
        previous = self._indexes.get(index) if valid_index else None
        key = item_id or previous or f"#{index if valid_index else 0}"
        if previous and previous.startswith("#") and item_id:
            pending = self._calls.pop(previous, {})
            self._calls.setdefault(key, pending)
        if key not in self._calls and len(self._calls) >= _MAX_CALLS:
            return
        if valid_index and len(self._indexes) < _MAX_CALLS:
            self._indexes[index] = key
        call = self._calls.setdefault(key, {})
        for field in ("model", "quality", "size", "status"):
            value = item.get(field)
            if isinstance(value, str) and len(value) <= 128 and value not in ("", "auto"):
                call[field] = value

    def summary(self) -> list[dict]:
        # 仅有工具声明不能推断发生过生图，多个候选型号也不能猜测使用了哪一个。
        model = next(iter(self._models)) if len(self._models) == 1 else None
        return normalize_image_calls([{"model": model, **call} for call in self._calls.values()])
