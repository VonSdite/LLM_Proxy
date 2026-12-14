from __future__ import annotations

from typing import Any

from src.hooks import HookContext

from claude_responses_to_chat_compat_common import (
    OPENAI_REASONING_FALLBACK_EFFORT,
    SingleVendorReasoningHook,
    VendorReasoningAdapter,
    downgrade_chat_custom_tools,
    is_openai_chat_upstream,
    remove_generic_reasoning_fields,
)


class DeepSeekReasoningAdapter(VendorReasoningAdapter):
    """DeepSeek OpenAI Chat 兼容参数适配。"""

    match_terms = ("deepseek",)
    thinking_control_terms = ("deepseek-v4",)

    def request_guard(self, ctx: HookContext, body: dict[str, Any]) -> dict[str, Any]:
        updated = super().request_guard(ctx, body)
        if not _is_responses_to_openai_chat(ctx):
            return updated
        return downgrade_chat_custom_tools(updated)

    def apply(
        self,
        ctx: HookContext,
        body: dict[str, Any],
        effort: str | None,
    ) -> dict[str, Any]:
        if effort is None:
            return body

        if not self.supports_thinking_control(ctx, body):
            remove_generic_reasoning_fields(body)
            return body

        remove_generic_reasoning_fields(body, keep_reasoning_effort=True, keep_thinking=True)
        if effort == "none":
            body["thinking"] = {"type": "disabled"}
            body.pop("reasoning_effort", None)
        else:
            body["thinking"] = {"type": "enabled"}
            body["reasoning_effort"] = "max" if effort == OPENAI_REASONING_FALLBACK_EFFORT else "high"
        return body


class DeepSeekHook(SingleVendorReasoningHook):
    def __init__(self) -> None:
        super().__init__(DeepSeekReasoningAdapter())


class Hook(DeepSeekHook):
    """DeepSeek OpenAI Chat 兼容参数 Hook。"""


def _is_responses_to_openai_chat(ctx: HookContext) -> bool:
    target_format = str(ctx.provider_target_format or "").strip().lower()
    return is_openai_chat_upstream(ctx) and target_format == "openai_responses"
