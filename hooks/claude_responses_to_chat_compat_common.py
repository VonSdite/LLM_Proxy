from __future__ import annotations

import json
from typing import Any

from src.hooks import BaseHook, HookContext
from src.translators.reasoning_utils import (
    OPENAI_REASONING_FALLBACK_EFFORT,
    normalize_openai_reasoning_effort,
    openai_reasoning_effort_from_claude_thinking,
    openai_reasoning_effort_from_responses_reasoning,
)


class VendorReasoningAdapter:
    """适配单个厂商的 OpenAI Chat 请求字段。"""

    # 子类填写上游模型关键词，汇总 Hook 用这些关键词选择对应处理器。
    match_terms: tuple[str, ...] = ()
    # 子类填写支持 thinking 控制参数的模型关键词；匹配前统一转小写。
    thinking_control_terms: tuple[str, ...] = ()

    def matches(self, ctx: HookContext, body: dict[str, Any]) -> bool:
        if not is_openai_chat_upstream(ctx):
            return False
        # 自动识别只看模型信号，避免 Provider 命名或下游路由别名把匹配范围放大；匹配前统一转小写。
        # upstream_model：进入 hook 前由路由 key 解析出的真实上游模型名。
        # body["model"]：当前请求体里的上游模型字段，可能已被 translator 或前置 hook 改写。
        candidate_values = (
            ctx.upstream_model,
            body.get("model"),
        )
        return _matches_any(candidate_values, self.match_terms)

    def supports_thinking_control(self, ctx: HookContext, body: dict[str, Any]) -> bool:
        # thinking 控制只看模型信号，不看 provider 名，避免整家厂商被误判为支持。
        # upstream_model：进入 hook 前由路由 key 解析出的真实上游模型名。
        # body["model"]：当前请求体里的上游模型字段，可能已被 translator 或前置 hook 改写。
        candidate_values = (
            ctx.upstream_model,
            body.get("model"),
        )
        return _matches_any(candidate_values, self.thinking_control_terms)

    def request_guard(self, ctx: HookContext, body: dict[str, Any]) -> dict[str, Any]:
        updated = normalize_openai_chat_message_roles(ctx, body)
        if not should_apply_cross_protocol_reasoning_adapter(ctx):
            return updated
        effort = extract_reasoning_effort(updated)
        return self.apply(ctx, updated, effort)

    def apply(
        self,
        ctx: HookContext,
        body: dict[str, Any],
        effort: str | None,
    ) -> dict[str, Any]:
        del ctx, effort
        return body


class SingleVendorReasoningHook(BaseHook):
    """只应用一个厂商处理器的 Hook 基类。"""

    def __init__(self, adapter: VendorReasoningAdapter):
        self._adapter = adapter

    def request_guard(self, ctx: HookContext, body: dict[str, Any]) -> dict[str, Any]:
        return self._adapter.request_guard(ctx, body)


def is_openai_chat_upstream(ctx: HookContext) -> bool:
    source_format = str(ctx.provider_source_format or "").strip().lower()
    return source_format == "openai_chat"


def should_apply_cross_protocol_reasoning_adapter(ctx: HookContext) -> bool:
    """判断当前请求是否需要跨协议适配厂商 reasoning 参数。"""
    target_format = str(ctx.provider_target_format or "").strip().lower()
    return is_openai_chat_upstream(ctx) and target_format in {"openai_responses", "claude_chat"}


def normalize_openai_chat_message_roles(ctx: HookContext, body: dict[str, Any]) -> dict[str, Any]:
    """归一化 OpenAI Chat 兼容上游不支持的消息角色。"""
    if not is_openai_chat_upstream(ctx):
        return body
    updated = dict(body)
    normalize_developer_messages(updated)
    return updated


def normalize_developer_messages(body: dict[str, Any]) -> None:
    """把厂商不支持的 developer 消息映射为 system 消息。"""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return

    normalized_messages: list[Any] = []
    changed = False
    for message in messages:
        if not isinstance(message, dict) or str(message.get("role") or "").strip().lower() != "developer":
            normalized_messages.append(message)
            continue
        normalized_message = dict(message)
        normalized_message["role"] = "system"
        normalized_messages.append(normalized_message)
        changed = True

    if changed:
        body["messages"] = normalized_messages


def _matches_any(values: tuple[Any, ...], terms: tuple[str, ...]) -> bool:
    text = " ".join(str(value or "").lower() for value in values)
    return any(term in text for term in terms)


def extract_reasoning_effort(body: dict[str, Any]) -> str | None:
    effort = normalize_openai_reasoning_effort(body.get("reasoning_effort"))
    if effort is not None:
        return effort

    effort = openai_reasoning_effort_from_responses_reasoning(body.get("reasoning"))
    if effort is not None:
        return effort

    effort = extract_reasoning_effort_from_thinking(body.get("thinking"))
    if effort is not None:
        return effort

    if "enable_thinking" in body:
        return OPENAI_REASONING_FALLBACK_EFFORT if bool(body.get("enable_thinking")) else "none"
    return None


def extract_reasoning_effort_from_thinking(thinking: Any) -> str | None:
    if isinstance(thinking, dict):
        effort = openai_reasoning_effort_from_claude_thinking(thinking)
        if effort is not None:
            return effort
        return normalize_openai_reasoning_effort(thinking.get("type"))
    return normalize_openai_reasoning_effort(thinking)


def remove_generic_reasoning_fields(
    body: dict[str, Any],
    *,
    keep_reasoning_effort: bool = False,
    keep_thinking: bool = False,
) -> None:
    body.pop("reasoning", None)
    if not keep_reasoning_effort:
        body.pop("reasoning_effort", None)
    if not keep_thinking:
        body.pop("thinking", None)


def has_assistant_reasoning_content(body: dict[str, Any]) -> bool:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").strip().lower() != "assistant":
            continue
        if has_reasoning_text(message.get("reasoning_content")):
            return True
        if has_reasoning_text(message.get("reasoning_details")):
            return True
    return False


def has_reasoning_text(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(has_reasoning_text(item) for item in value)
    if isinstance(value, dict):
        return any(has_reasoning_text(item) for item in value.values())
    return False


def downgrade_chat_custom_tools(body: dict[str, Any]) -> dict[str, Any]:
    """将 Chat custom 工具声明、历史调用和工具选择统一转换为 function。"""
    updated = dict(body)

    tools = body.get("tools")
    if isinstance(tools, list):
        updated["tools"] = [_downgrade_custom_tool(tool) for tool in tools]

    messages = body.get("messages")
    if isinstance(messages, list):
        updated["messages"] = [_downgrade_message_custom_calls(message) for message in messages]

    tool_choice = body.get("tool_choice")
    downgraded_tool_choice = _downgrade_custom_tool_choice(tool_choice)
    if downgraded_tool_choice is not tool_choice:
        updated["tool_choice"] = downgraded_tool_choice

    return updated


def _downgrade_custom_tool(tool: Any) -> Any:
    if not isinstance(tool, dict) or str(tool.get("type") or "").strip().lower() != "custom":
        return tool
    custom = tool.get("custom") if isinstance(tool.get("custom"), dict) else tool
    name = str(custom.get("name") or "").strip()
    if not name:
        return tool

    function: dict[str, Any] = {
        "name": name,
        "parameters": {
            "type": "object",
            "properties": {"input": {"type": "string"}},
            "required": ["input"],
        },
    }
    if custom.get("description") is not None:
        function["description"] = str(custom["description"])
    return {"type": "function", "function": function}


def _downgrade_message_custom_calls(message: Any) -> Any:
    if not isinstance(message, dict) or not isinstance(message.get("tool_calls"), list):
        return message

    changed = False
    tool_calls = []
    for tool_call in message["tool_calls"]:
        downgraded = _downgrade_custom_tool_call(tool_call)
        tool_calls.append(downgraded)
        changed = changed or downgraded is not tool_call
    if not changed:
        return message

    updated = dict(message)
    updated["tool_calls"] = tool_calls
    return updated


def _downgrade_custom_tool_call(tool_call: Any) -> Any:
    if not isinstance(tool_call, dict) or str(tool_call.get("type") or "").strip().lower() != "custom":
        return tool_call
    custom = tool_call.get("custom")
    if not isinstance(custom, dict):
        return tool_call
    name = str(custom.get("name") or "").strip()
    if not name:
        return tool_call

    input_value = custom.get("input")
    if input_value is None:
        input_text = ""
    elif isinstance(input_value, str):
        input_text = input_value
    else:
        input_text = json.dumps(input_value, ensure_ascii=False, separators=(",", ":"))

    updated = {key: value for key, value in tool_call.items() if key not in {"type", "custom", "function"}}
    updated["type"] = "function"
    updated["function"] = {
        "name": name,
        "arguments": json.dumps({"input": input_text}, ensure_ascii=False, separators=(",", ":")),
    }
    return updated


def _downgrade_custom_tool_choice(tool_choice: Any) -> Any:
    if not isinstance(tool_choice, dict) or str(tool_choice.get("type") or "").strip().lower() != "custom":
        return tool_choice
    custom = tool_choice.get("custom")
    if not isinstance(custom, dict):
        return tool_choice
    name = str(custom.get("name") or "").strip()
    if not name:
        return tool_choice
    return {"type": "function", "function": {"name": name}}
