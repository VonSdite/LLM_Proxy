"""识别客户端生图工具并适配 Codex 独立 Images 接口。"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from typing import Any

MAX_EDIT_IMAGES = 5
_CODE_MODE_IMAGE_TOOL = re.compile(r"\bimage_gen__imagegen\b")


def has_client_image_tool(body: dict[str, Any]) -> bool:
    """识别原生函数、命名空间以及 Code Mode 的 exec 工具声明，忽略普通对话文本。"""

    def contains(tools: Any, namespace: str = "") -> bool:
        if not isinstance(tools, list):
            return False
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            name = str(tool.get("name") or "").strip()
            kind = tool.get("type")
            if kind == "namespace" and contains(tool.get("tools"), name.rstrip(".")):
                return True
            if kind == "function" and (
                name in {"image_gen.imagegen", "image_gen__imagegen"}
                or (name == "imagegen" and (namespace == "image_gen" or tool.get("namespace") == "image_gen"))
            ):
                return True
            if kind in ("custom", "function") and name in {"exec", "functions.exec"}:
                description = tool.get("description")
                if isinstance(description, str) and _CODE_MODE_IMAGE_TOOL.search(description):
                    return True
        return False

    if contains(body.get("tools")):
        return True
    items = body.get("input")
    return isinstance(items, list) and any(
        isinstance(item, dict) and item.get("type") == "additional_tools" and contains(item.get("tools"))
        for item in items
    )


def _image_reference(value: Any) -> dict[str, str]:
    """保留客户端显式指定的内联图片、URL 或文件 ID。"""
    if isinstance(value, dict):
        file_id = value.get("file_id")
        if isinstance(file_id, str) and file_id.strip():
            return {"file_id": file_id.strip()}
        value = value.get("image_url") or value.get("url")
    if isinstance(value, str) and value.strip():
        return {"image_url": value.strip()}
    raise ValueError("Each image must contain an image_url or file_id")


def build_image_request(body: dict[str, Any], *, action: str, model: str) -> dict[str, Any]:
    """生成只携带图片参数的请求；编辑时按原顺序保留最多五张指定参考图。"""
    result = {
        "model": model,
        "prompt": body["prompt"],
        "background": body.get("background") or "opaque",
        "quality": body.get("quality") or "auto",
        "size": body.get("size") or "auto",
    }
    for field in ("n", "output_format", "output_compression", "moderation", "frame_count", "frame_duration_ms"):
        if body.get(field) not in (None, ""):
            result[field] = body[field]

    if action == "edit":
        images = []
        for key in ("images", "image"):
            value = body.get(key)
            if value is not None:
                images.extend(value if isinstance(value, list) else [value])
        if not images:
            raise ValueError("Image edit requests require at least one input image")
        if len(images) > MAX_EDIT_IMAGES:
            raise ValueError(f"Image edit requests support at most {MAX_EDIT_IMAGES} input images")
        result["images"] = [_image_reference(image) for image in images]
        if body.get("mask") is not None:
            result["mask"] = _image_reference(body["mask"])
        if body.get("input_fidelity"):
            result["input_fidelity"] = body["input_fidelity"]
    return result


def translate_image_response(payload: Any, *, as_url: bool) -> dict[str, Any]:
    """保留上游模型、用量和图片元数据，排除账号级标识。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) or not payload["data"]:
        raise ValueError("Codex Images response has no image data")
    response = {
        key: payload[key]
        for key in ("created", "model", "background", "output_format", "quality", "size", "usage")
        if key in payload
    }
    response.setdefault("created", int(time.time()))
    images = []
    for source in payload["data"]:
        if (
            not isinstance(source, dict)
            or not isinstance(source.get("b64_json"), str)
            or not source["b64_json"].strip()
        ):
            raise ValueError("Codex Images response is missing b64_json")
        image = {k: source[k] for k in ("generation_id", "image_metadata", "revised_prompt") if k in source}
        if as_url:
            image_format = str(payload.get("output_format") or "png").lower()
            if image_format not in {"jpeg", "webp", "gif", "png", "jpg"}:
                image_format = "png"
            mime = "jpeg" if image_format == "jpg" else image_format
            image["url"] = f"data:image/{mime};base64,{source['b64_json']}"
        else:
            image["b64_json"] = source["b64_json"]
        images.append(image)
    response["data"] = images
    return response


def image_completion_events(payload: dict[str, Any], action: str) -> Iterator[bytes]:
    """官方图片端点返回完整 JSON，下游要求 SSE 时每张图片发送一个完成事件。"""
    event = "image_edit.completed" if action == "edit" else "image_generation.completed"
    fields = {k: v for k, v in payload.items() if k not in {"created", "data"}}
    for image in payload["data"]:
        data = {"type": event, "created_at": payload["created"], **fields, **image}
        yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
