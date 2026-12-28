"""用户与 API Key 共用的模型权限解析和目录过滤。"""

import json
from collections.abc import Iterable, Sequence
from typing import Any


def dedupe_models(model_names: Iterable[Any]) -> list[str]:
    """去掉空值和重复项，保留声明顺序。"""
    names = (str(item or "").strip() for item in model_names)
    return list(dict.fromkeys(name for name in names if name))


def deserialize_model_permissions(raw_value: Any) -> tuple[str, ...] | None:
    """兼容 JSON 和按行或逗号分隔的授权列表，None 表示通配。"""
    text = str(raw_value or "").strip()
    if not text or text == "*":
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        payload = text.replace(",", "\n").splitlines()
    if isinstance(payload, str):
        payload = [payload]
    if not isinstance(payload, list):
        return ()
    names = dedupe_models(payload)
    return None if "*" in names else tuple(names)


def populate_model_permissions(record: dict[str, Any], catalog: Sequence[str] | None = None) -> None:
    """填充授权字段。仅管理端需要按目录过滤并计算展示数量。"""
    permissions = deserialize_model_permissions(record.get("model_permissions"))
    if catalog is not None:
        if catalog and permissions is not None:
            available = set(catalog)
            permissions = tuple(model for model in permissions if model in available)
        record["available_models_count"] = len(catalog)
        record["allowed_models_count"] = len(catalog) if permissions is None else len(permissions)
    record["model_permissions"] = "*" if permissions is None else list(permissions)
    record["model_permissions_mode"] = "all" if permissions is None else "selected"


def accessible_models(record: dict[str, Any], catalog: Sequence[str]) -> list[str]:
    """取当前授权和指定目录的交集，兼容已有的空目录调用。"""
    permissions = record.get("model_permissions")
    if permissions == "*" or record.get("model_permissions_mode") == "all":
        return list(catalog)
    names = dedupe_models(permissions) if isinstance(permissions, list) else deserialize_model_permissions(permissions)
    if names is None:
        return list(catalog)
    if not catalog:
        return list(names)
    available = set(catalog)
    return [name for name in names if name in available]
