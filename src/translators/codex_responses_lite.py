"""将 Codex Responses Lite 的工具声明提升到标准 Responses 请求。"""

from typing import Any

LITE_METADATA_KEY = "ws_request_header_x_openai_internal_codex_responses_lite"


def convert_lite_body(body: dict[str, Any]) -> dict[str, Any]:
    """保留历史项顺序和工具命名空间，避免修改其他路由候选共用的请求。"""
    result = body.copy()
    metadata = body.get("client_metadata")
    if isinstance(metadata, dict) and LITE_METADATA_KEY in metadata:
        result["client_metadata"] = metadata.copy()
        result["client_metadata"].pop(LITE_METADATA_KEY)

    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("context") == "all_turns":
        result["reasoning"] = reasoning.copy()
        result["reasoning"].pop("context")
        if not result["reasoning"]:
            result.pop("reasoning")

    items = body.get("input")
    if not isinstance(items, list):
        return result

    tools = list(body["tools"]) if isinstance(body.get("tools"), list) else []
    history = []
    for item in items:
        if (
            not isinstance(item, dict)
            or item.get("type") != "additional_tools"
            or not isinstance(item.get("tools"), list)
        ):
            history.append(item)
            continue
        for tool in item["tools"]:
            if tool not in tools:
                tools.append(tool)
    result["input"] = history
    if tools:
        result["tools"] = tools
    return result
