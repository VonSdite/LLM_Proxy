#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenAI Chat、Responses 与 Claude 的请求和响应协议转换。"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass
from typing import Any, Protocol

from ..proxy_core.contracts import DownstreamChunk, StreamEvent
from ..proxy_core.stream_text import accumulated_text, append_text_delta
from ..proxy_core.usage import claude_usage_to_openai
from .annotation_utils import copy_logprobs, responses_annotations_to_chat
from .claude_bridge import (
    convert_claude_request_to_openai_chat_request as _convert_claude_request_to_openai_chat_request,
)
from .claude_bridge import (
    convert_openai_chat_response_to_claude as _convert_openai_chat_response_to_claude,
)
from .claude_bridge import (
    translate_openai_chat_downstream_chunk_to_claude as _translate_openai_chat_downstream_chunk_to_claude,
)
from .event_chunk_utils import build_json_event_chunk
from .reasoning_utils import (
    openai_reasoning_effort_to_claude_thinking,
    openai_reasoning_effort_to_responses_reasoning,
)
from .responses_bridge import (
    convert_openai_chat_response_to_responses as _convert_openai_chat_response_to_responses,
)
from .responses_bridge import (
    convert_openai_responses_request_to_chat_request as _convert_openai_responses_request_to_chat_request,
)
from .responses_bridge import (
    translate_openai_chat_downstream_chunk_to_responses as _translate_openai_chat_downstream_chunk_to_responses,
)
from .responses_claude_bridge import (
    _openai_file_to_claude_document,
)
from .responses_claude_bridge import (
    convert_claude_request_to_openai_responses as _convert_claude_request_to_openai_responses,
)
from .responses_claude_bridge import (
    convert_claude_response_to_openai_responses as _convert_claude_response_to_openai_responses,
)
from .responses_claude_bridge import (
    convert_openai_responses_request_to_claude as _convert_openai_responses_request_to_claude,
)
from .responses_claude_bridge import (
    convert_openai_responses_response_to_claude as _convert_openai_responses_response_to_claude,
)
from .responses_claude_bridge import (
    translate_claude_stream_to_openai_responses as _translate_claude_stream_to_openai_responses,
)
from .responses_claude_bridge import (
    translate_openai_responses_stream_to_claude as _translate_openai_responses_stream_to_claude,
)
from .tool_result_utils import convert_tool_result_content


class Translator(Protocol):
    @property
    def source_format(self) -> str: ...

    @property
    def target_format(self) -> str: ...

    def translate_request(self, model_name: str, body: dict[str, Any], stream: bool) -> dict[str, Any]: ...

    def translate_stream_event(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        event: StreamEvent,
        state: dict[str, Any],
    ) -> list[DownstreamChunk]: ...

    def translate_nonstream_response(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        payload: Any,
    ) -> Any: ...


def _translate_passthrough_stream_event(
    event: StreamEvent,
    *,
    include_done_chunk: bool,
) -> list[DownstreamChunk]:
    if event.kind == "done":
        return [DownstreamChunk(kind="done")] if include_done_chunk else []
    if event.kind == "json":
        event_name = event.event
        if not event_name and isinstance(event.payload, dict):
            event_name = str(event.payload.get("type") or "").strip() or None
        return [build_json_event_chunk(event_name, event.payload)]
    return [DownstreamChunk(kind="text", payload=event.payload, event=event.event)]


def _normalize_openai_responses_payload(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    payload_type = str(payload.get("type") or "").strip().lower()
    if payload_type != "response.done":
        return payload
    normalized_payload = dict(payload)
    normalized_payload["type"] = "response.completed"
    return normalized_payload


def _normalize_openai_responses_stream_event(event: StreamEvent) -> StreamEvent:
    normalized_payload = _normalize_openai_responses_payload(event.payload)
    normalized_event = event.event
    if isinstance(normalized_payload, dict):
        payload_type = str(normalized_payload.get("type") or "").strip()
        if payload_type:
            normalized_event = payload_type
    return StreamEvent(
        kind=event.kind,
        payload=normalized_payload,
        raw=event.raw,
        event=normalized_event,
    )


@dataclass(frozen=True)
class OpenAIChatTranslator:
    source_format: str = "openai_chat"
    target_format: str = "openai_chat"

    def translate_request(self, model_name: str, body: dict[str, Any], stream: bool) -> dict[str, Any]:
        translated = dict(body)
        translated["model"] = model_name
        translated["stream"] = bool(stream)
        return translated

    def translate_stream_event(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        event: StreamEvent,
        state: dict[str, Any],
    ) -> list[DownstreamChunk]:
        del model_name, original_request, translated_request, state
        return _translate_passthrough_stream_event(event, include_done_chunk=True)

    def translate_nonstream_response(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        payload: Any,
    ) -> Any:
        del model_name, original_request, translated_request
        return payload


@dataclass(frozen=True)
class OpenAIResponsesTranslator:
    source_format: str = "openai_responses"
    target_format: str = "openai_chat"
    codex_mode: bool = False

    def translate_request(self, model_name: str, body: dict[str, Any], stream: bool) -> dict[str, Any]:
        translated: dict[str, Any] = {
            "model": model_name,
            "input": [],
            "stream": bool(stream),
        }

        instructions, input_items = _to_openai_responses_input(body.get("messages"), codex_mode=self.codex_mode)
        if instructions:
            translated["instructions"] = instructions
        if input_items:
            translated["input"] = input_items

        max_output_tokens = body.get("max_tokens")
        if max_output_tokens is None:
            max_output_tokens = body.get("max_completion_tokens")
        if max_output_tokens is not None:
            translated["max_output_tokens"] = max_output_tokens
        if body.get("temperature") is not None:
            translated["temperature"] = body.get("temperature")
        if body.get("top_p") is not None:
            translated["top_p"] = body.get("top_p")
        if body.get("user") is not None:
            translated["user"] = body.get("user")
        if body.get("metadata") is not None:
            translated["metadata"] = body.get("metadata")
        if body.get("store") is not None:
            translated["store"] = body.get("store")
        if body.get("include") is not None:
            translated["include"] = body.get("include")
        if body.get("parallel_tool_calls") is not None:
            translated["parallel_tool_calls"] = body.get("parallel_tool_calls")
        for field in ("top_logprobs", "prompt_cache_key", "safety_identifier"):
            if body.get(field) is not None:
                translated[field] = copy.deepcopy(body[field])
        reasoning = openai_reasoning_effort_to_responses_reasoning(body.get("reasoning_effort"))
        if reasoning is not None:
            translated["reasoning"] = reasoning

        text: dict[str, Any] = {}
        text_format = _to_openai_responses_text_format(body.get("response_format"))
        if text_format is not None:
            text["format"] = text_format
        if body.get("verbosity") is not None:
            text["verbosity"] = body["verbosity"]
        if text:
            translated["text"] = text

        tools = _to_openai_responses_tools(body.get("tools"))
        if tools:
            translated["tools"] = tools

        tool_choice = _to_openai_responses_tool_choice(body.get("tool_choice"))
        if tool_choice is not None:
            translated["tool_choice"] = tool_choice

        return translated

    def translate_stream_event(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        event: StreamEvent,
        state: dict[str, Any],
    ) -> list[DownstreamChunk]:
        del original_request
        if event.kind == "done":
            return [DownstreamChunk(kind="done")]
        if event.kind != "json" or not isinstance(event.payload, dict):
            return []

        payload = event.payload
        event_type = str(payload.get("type") or event.event or "").strip().lower()
        response_id = str(state.get("response_id") or f"chatcmpl_{model_name}")
        created = int(state.get("created") or 0)
        response_model = str(state.get("response_model") or translated_request.get("model") or model_name)
        outputs: list[DownstreamChunk] = []

        if event_type == "response.created":
            response = payload.get("response") or {}
            if isinstance(response, dict):
                response_id = str(response.get("id") or response_id)
                created = int(response.get("created_at") or created or 0)
                response_model = str(response.get("model") or response_model)
            state["response_id"] = response_id
            state["created"] = created
            state["response_model"] = response_model
            state.setdefault("response_items", {})
            state.setdefault("saw_text", False)
            state.setdefault("saw_tool_call", False)
            state.setdefault("next_tool_index", 0)
            return outputs

        items = state.setdefault("response_items", {})

        if event_type == "response.output_item.added":
            item = payload.get("item") or {}
            if isinstance(item, dict) and str(item.get("type") or "").strip().lower() in {
                "function_call",
                "custom_tool_call",
            }:
                item_type = str(item.get("type") or "").strip().lower()
                item_id = str(item.get("id") or payload.get("item_id") or "").strip()
                if item_id:
                    call_id = str(item.get("call_id") or "").strip()
                    if not call_id:
                        call_id = item_id[3:] if item_id.startswith("fc_") else item_id
                    accumulator = items.get(item_id)
                    if accumulator is None:
                        tool_index = int(state.get("next_tool_index") or 0)
                        state["next_tool_index"] = tool_index + 1
                        accumulator = {
                            "id": call_id,
                            "name": _qualified_responses_tool_name(item),
                            "custom": item_type == "custom_tool_call",
                            "tool_index": tool_index,
                            "delta_emitted": False,
                            "arguments": [],
                        }
                        items[item_id] = accumulator
                    else:
                        accumulator["id"] = call_id or accumulator.get("id") or item_id
                        if item.get("name") not in (None, ""):
                            accumulator["name"] = _qualified_responses_tool_name(item)
                    state["saw_tool_call"] = True
                    if not accumulator.get("delta_emitted"):
                        accumulator["delta_emitted"] = True
                        initial_arguments = (
                            json.dumps({"input": str(item.get("input") or "")}, ensure_ascii=False)
                            if item_type == "custom_tool_call" and item.get("input") not in (None, "")
                            else str(item.get("arguments") or "")
                            if item_type == "function_call"
                            else ""
                        )
                        if initial_arguments:
                            accumulator["arguments"].append(initial_arguments)
                        outputs.append(
                            DownstreamChunk(
                                kind="json",
                                payload=_build_openai_delta_chunk(
                                    response_model,
                                    0,
                                    response_id=response_id,
                                    created=created,
                                    tool_call={
                                        "index": int(accumulator.get("tool_index") or 0),
                                        "id": accumulator.get("id") or item_id,
                                        "type": "function",
                                        "function": {
                                            "name": accumulator.get("name") or "",
                                            "arguments": initial_arguments,
                                        },
                                    },
                                ),
                            )
                        )
            return outputs

        if event_type == "response.output_item.done":
            item = payload.get("item") or {}
            if not isinstance(item, dict):
                return outputs
            item_type = str(item.get("type") or "").strip().lower()
            if item_type not in {"function_call", "custom_tool_call"}:
                return outputs
            item_id = str(item.get("id") or payload.get("item_id") or "").strip()
            if not item_id:
                return outputs
            accumulator = items.get(item_id)
            if accumulator is None:
                tool_index = int(state.get("next_tool_index") or 0)
                state["next_tool_index"] = tool_index + 1
                accumulator = {
                    "id": str(item.get("call_id") or item_id),
                    "name": _qualified_responses_tool_name(item),
                    "custom": item_type == "custom_tool_call",
                    "tool_index": tool_index,
                    "delta_emitted": False,
                    "arguments": [],
                }
                items[item_id] = accumulator
            elif item.get("name") not in (None, ""):
                accumulator["name"] = _qualified_responses_tool_name(item)
            state["saw_tool_call"] = True
            arguments = (
                json.dumps({"input": str(item.get("input") or "")}, ensure_ascii=False)
                if item_type == "custom_tool_call"
                else item.get("arguments")
            )
            current_arguments = "".join(accumulator.get("arguments") or [])
            function: dict[str, Any] = {}
            if isinstance(arguments, str):
                arguments_delta = (
                    arguments[len(current_arguments) :] if arguments.startswith(current_arguments) else arguments
                )
                if arguments_delta:
                    accumulator.setdefault("arguments", []).append(arguments_delta)
                    function["arguments"] = arguments_delta
            if not accumulator.get("delta_emitted"):
                function["name"] = accumulator.get("name") or ""
                accumulator["delta_emitted"] = True
            if function:
                outputs.append(
                    DownstreamChunk(
                        kind="json",
                        payload=_build_openai_delta_chunk(
                            response_model,
                            0,
                            response_id=response_id,
                            created=created,
                            tool_call={
                                "index": int(accumulator.get("tool_index") or 0),
                                "id": accumulator.get("id") or item_id,
                                "type": "function",
                                "function": function,
                            },
                        ),
                    )
                )
            return outputs

        if event_type == "response.output_text.delta":
            delta = payload.get("delta")
            if isinstance(delta, str) and delta:
                state["saw_text"] = True
                response_text = state.setdefault("response_text", {})
                item_id = str(payload.get("item_id") or payload.get("output_index") or "0")
                append_text_delta(response_text, item_id, delta)
                outputs.append(
                    DownstreamChunk(
                        kind="json",
                        payload=_build_openai_delta_chunk(
                            response_model,
                            0,
                            response_id=response_id,
                            created=created,
                            content=delta,
                            choice_fields=_chat_choice_logprobs(payload.get("logprobs")),
                        ),
                    )
                )
            return outputs

        if event_type == "response.reasoning_summary_text.delta":
            delta = payload.get("delta")
            if isinstance(delta, str) and delta:
                outputs.append(
                    DownstreamChunk(
                        kind="json",
                        payload=_build_openai_delta_chunk(
                            response_model,
                            0,
                            response_id=response_id,
                            created=created,
                            delta_fields={"reasoning_content": delta},
                        ),
                    )
                )
            return outputs

        if event_type in {"response.function_call_arguments.delta", "response.custom_tool_call_input.delta"}:
            if event_type == "response.custom_tool_call_input.delta":
                return outputs
            item_id = str(payload.get("item_id") or "")
            accumulator = items.get(item_id)
            delta = payload.get("delta")
            if accumulator is None and item_id:
                tool_index = int(state.get("next_tool_index") or 0)
                state["next_tool_index"] = tool_index + 1
                accumulator = {
                    "id": item_id[3:] if item_id.startswith("fc_") else item_id,
                    "name": "",
                    "tool_index": tool_index,
                    "delta_emitted": False,
                }
                items[item_id] = accumulator
                state["saw_tool_call"] = True
            if accumulator is not None and isinstance(delta, str):
                accumulator.setdefault("arguments", [])
                accumulator["arguments"].append(delta)
                function: dict[str, Any] = {"arguments": delta}
                if not accumulator.get("delta_emitted"):
                    function["name"] = accumulator.get("name") or ""
                    accumulator["delta_emitted"] = True
                outputs.append(
                    DownstreamChunk(
                        kind="json",
                        payload=_build_openai_delta_chunk(
                            response_model,
                            0,
                            response_id=response_id,
                            created=created,
                            tool_call={
                                "index": int(accumulator.get("tool_index") or 0),
                                "id": accumulator.get("id") or item_id,
                                "type": "function",
                                "function": function,
                            },
                        ),
                    )
                )
            return outputs

        if event_type == "response.output_text.done":
            text = payload.get("text")
            if isinstance(text, str) and text:
                response_text = state.setdefault("response_text", {})
                item_id = str(payload.get("item_id") or payload.get("output_index") or "0")
                current = accumulated_text(response_text, item_id)
                text_delta = text[len(current) :] if text.startswith(current) else text
                if text_delta:
                    response_text[item_id] = text
                    state["saw_text"] = True
                    outputs.append(
                        DownstreamChunk(
                            kind="json",
                            payload=_build_openai_delta_chunk(
                                response_model,
                                0,
                                response_id=response_id,
                                created=created,
                                content=text_delta,
                            ),
                        )
                    )
            return outputs

        if event_type in {"response.function_call_arguments.done", "response.custom_tool_call_input.done"}:
            item_id = str(payload.get("item_id") or "")
            accumulator = items.get(item_id)
            arguments = payload.get("arguments")
            if event_type == "response.custom_tool_call_input.done":
                arguments = json.dumps({"input": str(payload.get("input") or "")}, ensure_ascii=False)
            if accumulator is not None and isinstance(arguments, str):
                current_arguments = "".join(accumulator.get("arguments") or [])
                if arguments.startswith(current_arguments):
                    arguments_delta = arguments[len(current_arguments) :]
                else:
                    arguments_delta = arguments
                if arguments_delta:
                    accumulator.setdefault("arguments", []).append(arguments_delta)
                    outputs.append(
                        DownstreamChunk(
                            kind="json",
                            payload=_build_openai_delta_chunk(
                                response_model,
                                0,
                                response_id=response_id,
                                created=created,
                                tool_call={
                                    "index": int(accumulator.get("tool_index") or 0),
                                    "id": accumulator.get("id") or item_id,
                                    "type": "function",
                                    "function": {"arguments": arguments_delta},
                                },
                            ),
                        )
                    )
            return outputs

        if event_type in {"response.completed", "response.done", "response.incomplete"}:
            response = payload.get("response") or {}
            if isinstance(response, dict):
                if response.get("model") is not None:
                    response_model = str(response.get("model"))
                    state["response_model"] = response_model
                finish_reason = _resolve_openai_responses_finish_reason(
                    saw_text=bool(state.get("saw_text")),
                    saw_tool_call=bool(state.get("saw_tool_call")),
                    response=response,
                )
                outputs.append(
                    DownstreamChunk(
                        kind="json",
                        payload=_build_openai_delta_chunk(
                            response_model,
                            0,
                            response_id=response_id,
                            created=created,
                            finish_reason=finish_reason,
                        ),
                    )
                )
                usage_chunk = _build_openai_usage_chunk_from_usage(
                    _extract_openai_responses_usage(response.get("usage")),
                    response_model,
                    response_id=response_id,
                    created=created,
                )
                if usage_chunk is not None:
                    outputs.append(usage_chunk)
            # 某些 Responses 流在 response.completed 后不会再补一个 [DONE]，这里显式触发一次内部收尾。
            # 下游响应构建层会去重重复的终止块，避免 openai_chat 出现双 [DONE]。
            outputs.append(DownstreamChunk(kind="done"))
            return outputs

        if event_type in {"response.failed", "error"}:
            response = payload.get("response") or {}
            error_payload = response.get("error") if isinstance(response, dict) else None
            if not isinstance(error_payload, dict):
                error_payload = payload.get("error")
            if not isinstance(error_payload, dict):
                error_payload = {
                    "message": payload.get("message") or "Upstream responses request failed",
                    "type": payload.get("error_type") or "upstream_error",
                    "code": payload.get("code"),
                }
            outputs.append(
                DownstreamChunk(
                    kind="json",
                    payload={
                        "error": {
                            "message": error_payload.get("message") or "Upstream responses request failed",
                            "type": error_payload.get("type") or "upstream_error",
                            "param": None,
                            "code": error_payload.get("code"),
                        }
                    },
                )
            )
            return outputs

        return outputs

    def translate_nonstream_response(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        payload: Any,
    ) -> Any:
        del original_request
        if not isinstance(payload, dict):
            return payload

        response = payload.get("response") if isinstance(payload.get("response"), dict) else payload
        if not isinstance(response, dict):
            return payload

        message, tool_calls = _extract_openai_responses_message_and_tool_calls(response.get("output"))
        if tool_calls:
            message["tool_calls"] = tool_calls
        reasoning_content = _extract_openai_responses_reasoning_content(response.get("output"))
        if reasoning_content:
            message["reasoning_content"] = reasoning_content

        response_model = str(response.get("model") or translated_request.get("model") or model_name)
        finish_reason = _resolve_openai_responses_finish_reason(
            saw_text=bool(message.get("content")),
            saw_tool_call=bool(tool_calls),
            response=response,
        )
        choice: dict[str, Any] = {
            "index": 0,
            "message": message,
            "finish_reason": finish_reason,
        }
        logprobs = _extract_openai_responses_logprobs(response.get("output"))
        if logprobs:
            choice["logprobs"] = {"content": logprobs}
        result = {
            "id": response.get("id") or f"chatcmpl_{response_model}",
            "object": "chat.completion",
            "created": int(response.get("created_at") or 0),
            "model": response_model,
            "choices": [choice],
        }
        usage = _extract_openai_responses_usage(response.get("usage"))
        if usage:
            result["usage"] = usage
        return result


@dataclass(frozen=True)
class OpenAIResponsesPassthroughTranslator:
    source_format: str = "openai_responses"
    target_format: str = "openai_responses"

    def translate_request(self, model_name: str, body: dict[str, Any], stream: bool) -> dict[str, Any]:
        translated = dict(body)
        translated["model"] = model_name
        translated["stream"] = bool(stream)
        return translated

    def translate_stream_event(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        event: StreamEvent,
        state: dict[str, Any],
    ) -> list[DownstreamChunk]:
        del model_name, original_request, translated_request, state
        return _translate_passthrough_stream_event(
            _normalize_openai_responses_stream_event(event),
            include_done_chunk=False,
        )

    def translate_nonstream_response(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        payload: Any,
    ) -> Any:
        del model_name, original_request, translated_request
        return _normalize_openai_responses_payload(payload)


@dataclass(frozen=True)
class OpenAIChatResponsesTranslator:
    source_format: str = "openai_chat"
    target_format: str = "openai_responses"

    def translate_request(self, model_name: str, body: dict[str, Any], stream: bool) -> dict[str, Any]:
        return _convert_openai_responses_request_to_chat_request(model_name, body, stream)

    def translate_stream_event(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        event: StreamEvent,
        state: dict[str, Any],
    ) -> list[DownstreamChunk]:
        return _translate_openai_chat_downstream_chunk_to_responses(
            model_name,
            original_request,
            translated_request,
            DownstreamChunk(kind=event.kind, payload=event.payload, event=event.event),
            state.setdefault("responses_bridge", {}),
        )

    def translate_nonstream_response(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        payload: Any,
    ) -> Any:
        return _convert_openai_chat_response_to_responses(
            model_name,
            original_request,
            translated_request,
            payload,
        )


@dataclass(frozen=True)
class ClaudeChatTranslator:
    source_format: str = "claude_chat"
    target_format: str = "openai_chat"

    def translate_request(self, model_name: str, body: dict[str, Any], stream: bool) -> dict[str, Any]:
        max_tokens = body.get("max_tokens")
        if max_tokens is None:
            max_tokens = body.get("max_completion_tokens")
        translated: dict[str, Any] = {
            "model": model_name,
            "max_tokens": int(max_tokens or 4096),
            "messages": [],
            "stream": bool(stream),
        }
        if body.get("temperature") is not None:
            translated["temperature"] = body.get("temperature")
        elif body.get("top_p") is not None:
            translated["top_p"] = body.get("top_p")

        stop = body.get("stop")
        if isinstance(stop, list):
            translated["stop_sequences"] = [str(item) for item in stop if str(item).strip()]
        elif stop not in (None, ""):
            translated["stop_sequences"] = [str(stop)]
        thinking = openai_reasoning_effort_to_claude_thinking(
            body.get("reasoning_effort"),
            max_tokens=translated["max_tokens"],
        )
        if thinking is not None:
            translated["thinking"] = thinking
            budget_tokens = int(thinking.get("budget_tokens") or 0)
            if budget_tokens > 0 and int(translated["max_tokens"]) <= budget_tokens:
                translated["max_tokens"] = budget_tokens + 1

        system_parts: list[dict[str, Any]] = []
        for message in body.get("messages", []) or []:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role") or "").strip().lower()
            if role in {"system", "developer"}:
                blocks = _to_claude_content_blocks(message.get("content"))
                text_blocks = [block for block in blocks if block.get("type") == "text"]
                if text_blocks:
                    _copy_cache_control(message, text_blocks[-1])
                    system_parts.extend(text_blocks)
                continue
            if role == "tool":
                tool_use_id = str(message.get("tool_call_id") or "").strip()
                if tool_use_id:
                    tool_content = convert_tool_result_content(
                        message.get("content"),
                        lambda part: next(iter(_to_claude_content_blocks([part], strict_files=True)), None),
                        text_type="text",
                        target_format="claude_chat",
                    )
                    tool_result = {"type": "tool_result", "tool_use_id": tool_use_id, "content": tool_content}
                    if isinstance(tool_content, list):
                        for part in tool_content:
                            cache_control = part.pop("cache_control", None)
                            if isinstance(cache_control, dict):
                                tool_result["cache_control"] = cache_control
                    _copy_cache_control(message, tool_result)
                    translated["messages"].append(
                        {
                            "role": "user",
                            "content": [tool_result],
                        }
                    )
                continue

            content_blocks = _to_claude_content_blocks(message.get("content"))
            if content_blocks:
                _copy_cache_control(message, content_blocks[-1])
            if role == "assistant":
                content_blocks.extend(_to_claude_tool_use_blocks(message.get("tool_calls")))
            translated["messages"].append(
                {
                    "role": "assistant" if role == "assistant" else "user",
                    "content": content_blocks or [{"type": "text", "text": ""}],
                }
            )

        if system_parts:
            if len(system_parts) == 1 and "cache_control" not in system_parts[0]:
                translated["system"] = system_parts[0]["text"]
            else:
                translated["system"] = system_parts

        if not _tool_choice_disables_tools(body.get("tool_choice")):
            tools = _to_claude_tools(body.get("tools"))
            if tools:
                translated["tools"] = tools
            tool_choice = _to_claude_tool_choice(body.get("tool_choice"))
            if body.get("parallel_tool_calls") is not None and tools:
                tool_choice = tool_choice or {"type": "auto"}
                tool_choice["disable_parallel_tool_use"] = not bool(body["parallel_tool_calls"])
            if tool_choice:
                translated["tool_choice"] = tool_choice
        return translated

    def translate_stream_event(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        event: StreamEvent,
        state: dict[str, Any],
    ) -> list[DownstreamChunk]:
        del original_request, translated_request
        if event.kind == "done":
            return [DownstreamChunk(kind="done")]
        if event.kind != "json" or not isinstance(event.payload, dict):
            return []

        payload = event.payload
        event_type = str(payload.get("type") or "").strip()
        response_id = state.get("response_id") or f"chatcmpl_{model_name}"
        created = int(state.get("created") or 0)
        response_model = str(state.get("response_model") or model_name)
        if created == 0:
            created = int(time.time())
            state["created"] = created
        outputs: list[DownstreamChunk] = []

        if event_type == "message_start":
            message = payload.get("message") or {}
            if isinstance(message, dict):
                response_id = str(message.get("id") or response_id)
                response_model = str(message.get("model") or response_model)
                state["response_id"] = response_id
                state["response_model"] = response_model
                _merge_claude_usage_state(state, message.get("usage"))
            outputs.append(
                DownstreamChunk(
                    kind="json",
                    payload=_build_openai_delta_chunk(
                        response_model,
                        0,
                        response_id=response_id,
                        created=created,
                        delta_fields={"role": "assistant"},
                    ),
                )
            )
            return outputs

        if event_type == "content_block_start":
            content_block = payload.get("content_block") or {}
            if isinstance(content_block, dict) and content_block.get("type") == "tool_use":
                tool_calls = state.setdefault("tool_calls", {})
                block_index = int(payload.get("index") or 0)
                tool_state = tool_calls.get(block_index)
                if tool_state is None:
                    initial_input = content_block.get("input")
                    initial_arguments = []
                    if isinstance(initial_input, dict) and initial_input:
                        initial_arguments.append(json.dumps(initial_input, ensure_ascii=False))
                    tool_state = {
                        "tool_index": int(state.get("next_tool_index") or 0),
                        "id": str(content_block.get("id") or ""),
                        "name": str(content_block.get("name") or ""),
                        "arguments": initial_arguments,
                    }
                    state["next_tool_index"] = tool_state["tool_index"] + 1
                    tool_calls[block_index] = tool_state
                else:
                    tool_state["id"] = str(content_block.get("id") or tool_state.get("id") or "")
                    tool_state["name"] = str(content_block.get("name") or tool_state.get("name") or "")
            return []

        if event_type == "content_block_delta":
            delta = payload.get("delta") or {}
            if not isinstance(delta, dict):
                return []
            delta_type = str(delta.get("type") or "").strip()
            if delta_type == "text_delta" and isinstance(delta.get("text"), str):
                outputs.append(
                    DownstreamChunk(
                        kind="json",
                        payload=_build_openai_delta_chunk(
                            response_model,
                            0,
                            response_id=response_id,
                            created=created,
                            content=delta["text"],
                        ),
                    )
                )
            elif delta_type == "thinking_delta" and isinstance(delta.get("thinking"), str):
                outputs.append(
                    DownstreamChunk(
                        kind="json",
                        payload=_build_openai_delta_chunk(
                            response_model,
                            0,
                            response_id=response_id,
                            created=created,
                            delta_fields={"reasoning_content": delta["thinking"]},
                        ),
                    )
                )
            elif delta_type == "input_json_delta":
                tool_calls = state.setdefault("tool_calls", {})
                accumulator = tool_calls.get(int(payload.get("index") or 0))
                if accumulator is not None and isinstance(delta.get("partial_json"), str):
                    accumulator["arguments"].append(delta["partial_json"])
            return outputs

        if event_type == "content_block_stop":
            tool_calls = state.setdefault("tool_calls", {})
            index = int(payload.get("index") or 0)
            accumulator = tool_calls.pop(index, None)
            if accumulator:
                arguments = "".join(accumulator.get("arguments", [])) or "{}"
                outputs.append(
                    DownstreamChunk(
                        kind="json",
                        payload=_build_openai_delta_chunk(
                            response_model,
                            0,
                            response_id=response_id,
                            created=created,
                            tool_call={
                                "index": int(accumulator.get("tool_index") or 0),
                                "id": accumulator.get("id") or f"toolu_{index}",
                                "type": "function",
                                "function": {
                                    "name": accumulator.get("name") or "",
                                    "arguments": arguments,
                                },
                            },
                        ),
                    )
                )
            return outputs

        if event_type == "message_delta":
            delta = payload.get("delta") or {}
            usage_chunk = None
            if isinstance(payload.get("usage"), dict):
                merged_usage = _merge_claude_usage_state(state, payload["usage"])
                usage_chunk = _build_openai_usage_chunk_from_usage(
                    _extract_claude_usage(merged_usage),
                    response_model,
                    response_id=response_id,
                    created=created,
                )
            if isinstance(delta, dict):
                finish_reason = _map_claude_stop_reason(delta.get("stop_reason"))
                if finish_reason:
                    outputs.append(
                        DownstreamChunk(
                            kind="json",
                            payload=_build_openai_delta_chunk(
                                response_model,
                                0,
                                response_id=response_id,
                                created=created,
                                finish_reason=finish_reason,
                            ),
                        )
                    )
            if usage_chunk is not None:
                outputs.append(usage_chunk)
            return outputs

        if event_type == "error":
            error_payload = payload.get("error")
            if isinstance(error_payload, dict):
                outputs.append(
                    DownstreamChunk(
                        kind="json",
                        payload={
                            "error": {
                                "message": error_payload.get("message") or "Upstream Claude error",
                                "type": error_payload.get("type") or "upstream_error",
                                "param": None,
                                "code": error_payload.get("code"),
                            }
                        },
                    )
                )
            return outputs

        return outputs

    def translate_nonstream_response(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        payload: Any,
    ) -> Any:
        del translated_request
        if not isinstance(payload, dict):
            return payload

        response_model = str(payload.get("model") or model_name)
        message: dict[str, Any] = {"role": "assistant", "content": ""}
        tool_calls = []
        custom_tool_names = _chat_custom_tool_names(original_request)
        reasoning_parts: list[str] = []
        for block in payload.get("content", []) or []:
            if not isinstance(block, dict):
                continue
            block_type = str(block.get("type") or "").strip().lower()
            if block_type == "text" and isinstance(block.get("text"), str):
                message["content"] += block["text"]
            elif block_type == "thinking" and isinstance(block.get("thinking"), str):
                reasoning_parts.append(block["thinking"])
            elif block_type == "tool_use":
                name = str(block.get("name") or "")
                if name in custom_tool_names:
                    tool_input = block.get("input")
                    if isinstance(tool_input, dict) and "input" in tool_input:
                        custom_input = tool_input["input"]
                    else:
                        custom_input = tool_input
                    tool_calls.append(
                        {
                            "id": str(block.get("id") or ""),
                            "type": "custom",
                            "custom": {
                                "name": name,
                                "input": custom_input
                                if isinstance(custom_input, str)
                                else json.dumps(custom_input, ensure_ascii=False),
                            },
                        }
                    )
                else:
                    tool_calls.append(
                        {
                            "id": str(block.get("id") or ""),
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                            },
                        }
                    )
        if tool_calls:
            message["tool_calls"] = tool_calls
        if reasoning_parts:
            message["reasoning_content"] = "".join(reasoning_parts)

        response = {
            "id": payload.get("id") or f"chatcmpl_{response_model}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": response_model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": _map_claude_stop_reason(payload.get("stop_reason")) or "stop",
                }
            ],
        }
        usage = _extract_claude_usage(payload.get("usage"))
        if usage:
            response["usage"] = usage
        return response


@dataclass(frozen=True)
class ClaudePassthroughTranslator:
    source_format: str = "claude_chat"
    target_format: str = "claude_chat"

    def translate_request(self, model_name: str, body: dict[str, Any], stream: bool) -> dict[str, Any]:
        translated = dict(body)
        translated["model"] = model_name
        translated["stream"] = bool(stream)
        return translated

    def translate_stream_event(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        event: StreamEvent,
        state: dict[str, Any],
    ) -> list[DownstreamChunk]:
        del model_name, original_request, translated_request, state
        return _translate_passthrough_stream_event(event, include_done_chunk=False)

    def translate_nonstream_response(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        payload: Any,
    ) -> Any:
        del model_name, original_request, translated_request
        return payload


@dataclass(frozen=True)
class OpenAIChatClaudeTranslator:
    source_format: str = "openai_chat"
    target_format: str = "claude_chat"

    def translate_request(self, model_name: str, body: dict[str, Any], stream: bool) -> dict[str, Any]:
        return _convert_claude_request_to_openai_chat_request(model_name, body, stream)

    def translate_stream_event(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        event: StreamEvent,
        state: dict[str, Any],
    ) -> list[DownstreamChunk]:
        return _translate_openai_chat_downstream_chunk_to_claude(
            model_name,
            original_request,
            translated_request,
            DownstreamChunk(kind=event.kind, payload=event.payload, event=event.event),
            state.setdefault("claude_bridge", {}),
        )

    def translate_nonstream_response(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        payload: Any,
    ) -> Any:
        return _convert_openai_chat_response_to_claude(
            model_name,
            original_request,
            translated_request,
            payload,
        )


@dataclass(frozen=True)
class OpenAIResponsesClaudeTranslator:
    """上游 Responses 到下游 Claude 的直接转换器。"""

    source_format: str = "openai_responses"
    target_format: str = "claude_chat"
    reasoning_provider: str | None = None

    def translate_request(self, model_name: str, body: dict[str, Any], stream: bool) -> dict[str, Any]:
        return _convert_claude_request_to_openai_responses(model_name, body, stream)

    def translate_stream_event(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        event: StreamEvent,
        state: dict[str, Any],
    ) -> list[DownstreamChunk]:
        bridge_state = state.setdefault("responses_claude_bridge", {})
        bridge_state["reasoning_provider"] = self.reasoning_provider
        return _translate_openai_responses_stream_to_claude(
            model_name,
            original_request,
            translated_request,
            event,
            bridge_state,
        )

    def translate_nonstream_response(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        payload: Any,
    ) -> Any:
        return _convert_openai_responses_response_to_claude(
            model_name,
            original_request,
            translated_request,
            payload,
            reasoning_provider=self.reasoning_provider,
        )


@dataclass(frozen=True)
class ClaudeOpenAIResponsesTranslator:
    """上游 Claude 到下游 Responses 的直接转换器。"""

    source_format: str = "claude_chat"
    target_format: str = "openai_responses"

    def translate_request(self, model_name: str, body: dict[str, Any], stream: bool) -> dict[str, Any]:
        return _convert_openai_responses_request_to_claude(model_name, body, stream)

    def translate_stream_event(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        event: StreamEvent,
        state: dict[str, Any],
    ) -> list[DownstreamChunk]:
        return _translate_claude_stream_to_openai_responses(
            model_name,
            original_request,
            translated_request,
            event,
            state.setdefault("claude_responses_bridge", {}),
        )

    def translate_nonstream_response(
        self,
        model_name: str,
        original_request: dict[str, Any],
        translated_request: dict[str, Any],
        payload: Any,
    ) -> Any:
        return _convert_claude_response_to_openai_responses(
            model_name,
            original_request,
            translated_request,
            payload,
        )


class TranslatorRegistry:
    def __init__(self) -> None:
        self._translators: dict[str, dict[str, Translator]] = {}

    def register(self, translator: Translator) -> None:
        source_key = str(translator.source_format).strip().lower()
        target_key = str(translator.target_format).strip().lower()
        self._translators.setdefault(source_key, {})[target_key] = translator

    def get(self, source_format: str, target_format: str) -> Translator:
        source_key = str(source_format or "").strip().lower()
        target_key = str(target_format or "").strip().lower()
        translator = self._translators.get(source_key, {}).get(target_key)
        if translator is None:
            raise ValueError(f"Unsupported translator pair: {source_format} -> {target_format}")
        return translator


def build_default_translator_registry() -> TranslatorRegistry:
    registry = TranslatorRegistry()

    openai_chat = OpenAIChatTranslator()
    openai_responses = OpenAIResponsesTranslator()
    openai_responses_passthrough = OpenAIResponsesPassthroughTranslator()
    openai_chat_responses = OpenAIChatResponsesTranslator()
    claude_chat = ClaudeChatTranslator()
    claude_passthrough = ClaudePassthroughTranslator()
    openai_chat_claude = OpenAIChatClaudeTranslator()
    openai_responses_claude = OpenAIResponsesClaudeTranslator()
    claude_openai_responses = ClaudeOpenAIResponsesTranslator()

    builtin_translators: tuple[Translator, ...] = (
        openai_chat,
        openai_responses,
        openai_responses_passthrough,
        openai_chat_responses,
        claude_chat,
        claude_passthrough,
        openai_chat_claude,
        openai_responses_claude,
        claude_openai_responses,
    )
    for translator in builtin_translators:
        registry.register(translator)

    return registry


def _to_claude_content_blocks(content: Any, *, strict_files: bool = False) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []

    blocks: list[dict[str, Any]] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "").strip().lower()
        if item_type in {"text", "input_text", "output_text"} and isinstance(item.get("text"), str):
            block = {"type": "text", "text": item["text"]}
            _copy_cache_control(item, block)
            blocks.append(block)
        elif item_type == "image_url":
            image_url = item.get("image_url")
            if isinstance(image_url, dict) and isinstance(image_url.get("url"), str):
                block = _openai_url_to_claude_content("image", image_url["url"])
                if block is not None:
                    _copy_cache_control(item, block)
                    blocks.append(block)
        elif item_type == "input_image" and isinstance(item.get("image_url"), str):
            block = _openai_url_to_claude_content("image", item["image_url"])
            if block is not None:
                _copy_cache_control(item, block)
                blocks.append(block)
        elif item_type in {"file", "input_file"}:
            file_payload = item.get("file") if isinstance(item.get("file"), dict) else item
            if isinstance(file_payload, dict):
                block = _openai_file_to_claude_document(file_payload)
                file_data = file_payload.get("file_data")
                if block is None and not strict_files and isinstance(file_data, str):
                    block = _openai_url_to_claude_content("document", file_data)
                if block is not None:
                    _copy_cache_control(item, block)
                    blocks.append(block)
    return blocks


def _copy_cache_control(source: dict[str, Any], target: dict[str, Any]) -> None:
    if isinstance(source.get("cache_control"), dict):
        target["cache_control"] = copy.deepcopy(source["cache_control"])


def _openai_url_to_claude_content(content_type: str, value: str) -> dict[str, Any] | None:
    if not value:
        return None
    if value.startswith("data:") and ";base64," in value:
        metadata, data = value[5:].split(";base64,", 1)
        if not data:
            return None
        return {
            "type": content_type,
            "source": {
                "type": "base64",
                "media_type": metadata or "application/octet-stream",
                "data": data,
            },
        }
    if content_type == "image":
        return {"type": "image", "source": {"type": "url", "url": value}}
    return None


def _to_claude_tool_use_blocks(tool_calls: Any) -> list[dict[str, Any]]:
    if not isinstance(tool_calls, list):
        return []
    blocks = []
    for item in tool_calls:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "").strip().lower()
        if item_type == "custom":
            custom = item.get("custom")
            if not isinstance(custom, dict) or not custom.get("name"):
                continue
            blocks.append(
                {
                    "type": "tool_use",
                    "id": str(item.get("id") or f"toolu_{custom['name']}"),
                    "name": str(custom["name"]),
                    "input": {"input": str(custom.get("input") or "")},
                }
            )
            continue
        function = item.get("function")
        if not isinstance(function, dict) or not function.get("name"):
            continue
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            try:
                parsed_arguments = json.loads(arguments)
            except json.JSONDecodeError:
                parsed_arguments = {}
        elif isinstance(arguments, dict):
            parsed_arguments = arguments
        else:
            parsed_arguments = {}
        blocks.append(
            {
                "type": "tool_use",
                "id": str(item.get("id") or f"toolu_{function['name']}"),
                "name": str(function.get("name")),
                "input": parsed_arguments,
            }
        )
    return blocks


def _to_claude_tools(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        return []
    translated = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool_type = str(tool.get("type") or "").strip().lower()
        if tool_type == "custom":
            custom = tool.get("custom")
            if not isinstance(custom, dict) or not custom.get("name"):
                continue
            translated_tool = {
                "name": str(custom["name"]),
                "description": str(custom.get("description") or ""),
                "input_schema": {
                    "type": "object",
                    "properties": {"input": {"type": "string"}},
                    "required": ["input"],
                },
            }
            _copy_cache_control(tool, translated_tool)
            translated.append(translated_tool)
            continue
        if tool_type != "function":
            continue
        function = tool.get("function")
        if not isinstance(function, dict) or not function.get("name"):
            continue
        translated_tool = {
            "name": str(function.get("name")),
            "description": str(function.get("description") or ""),
            "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
        }
        _copy_cache_control(tool, translated_tool)
        translated.append(translated_tool)
    return translated


def _to_claude_tool_choice(tool_choice: Any) -> dict[str, Any] | None:
    if tool_choice in (None, ""):
        return None
    if isinstance(tool_choice, str):
        normalized = tool_choice.strip().lower()
        if normalized == "auto":
            return {"type": "auto"}
        if normalized in {"required", "any"}:
            return {"type": "any"}
        return None
    if isinstance(tool_choice, dict):
        custom = tool_choice.get("custom")
        if isinstance(custom, dict) and custom.get("name"):
            return {"type": "tool", "name": str(custom.get("name"))}
        function = tool_choice.get("function")
        if isinstance(function, dict) and function.get("name"):
            return {"type": "tool", "name": str(function.get("name"))}
    return None


def _extract_text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for item in content:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "\n".join(parts)


def _to_openai_responses_input(messages: Any, *, codex_mode: bool = False) -> tuple[str, list[dict[str, Any]]]:
    if not isinstance(messages, list):
        return "", []

    instructions: list[str] = []
    items: list[dict[str, Any]] = []
    custom_call_ids = {
        str(tool_call.get("id") or "")
        for message in messages
        if isinstance(message, dict)
        for tool_call in message.get("tool_calls") or []
        if isinstance(tool_call, dict)
        and str(tool_call.get("type") or "").strip().lower() == "custom"
        and str(tool_call.get("id") or "")
    }
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").strip().lower()
        if role in {"system", "developer"}:
            text = _extract_text_content(message.get("content"))
            if text:
                if codex_mode:
                    items.append(
                        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": text}]}
                    )
                else:
                    instructions.append(text)
            continue
        if role == "tool":
            tool_call_id = str(message.get("tool_call_id") or "").strip()
            if tool_call_id:
                items.append(
                    {
                        "type": "custom_tool_call_output"
                        if tool_call_id in custom_call_ids
                        else "function_call_output",
                        "call_id": tool_call_id,
                        "output": convert_tool_result_content(
                            message.get("content"),
                            lambda part: next(iter(_to_openai_responses_message_content([part], "user")), None),
                            text_type="input_text",
                            target_format="openai_responses",
                        ),
                    }
                )
            continue

        if codex_mode and role == "assistant":
            for detail in message.get("reasoning_details") or []:
                if (
                    isinstance(detail, dict)
                    and detail.get("type") == "reasoning"
                    and isinstance(detail.get("encrypted_content"), str)
                    and detail["encrypted_content"]
                ):
                    items.append(copy.deepcopy(detail))
        content = _to_openai_responses_message_content(message.get("content"), role)
        if codex_mode and role == "assistant":
            content = [part for part in content if part.get("type") != "output_text" or part.get("text")]
        if content:
            items.append(
                {
                    "type": "message",
                    "role": "assistant" if role == "assistant" else "user",
                    "content": content,
                }
            )

        if role == "assistant":
            for tool_call in message.get("tool_calls") or []:
                if not isinstance(tool_call, dict):
                    continue
                tool_type = str(tool_call.get("type") or "").strip().lower()
                if tool_type == "custom":
                    custom = tool_call.get("custom")
                    if not isinstance(custom, dict) or not custom.get("name"):
                        continue
                    items.append(
                        {
                            "type": "custom_tool_call",
                            "call_id": str(tool_call.get("id") or ""),
                            "name": str(custom.get("name")),
                            "input": str(custom.get("input") or ""),
                        }
                    )
                    continue
                function = tool_call.get("function")
                if not isinstance(function, dict) or not function.get("name"):
                    continue
                items.append(
                    {
                        "type": "function_call",
                        "call_id": str(tool_call.get("id") or ""),
                        "name": str(function.get("name")),
                        "arguments": str(function.get("arguments") or "{}"),
                    }
                )

    return "\n\n".join(part for part in instructions if part), items


def _to_openai_responses_message_content(content: Any, role: str) -> list[dict[str, Any]]:
    content_type = "output_text" if str(role).strip().lower() == "assistant" else "input_text"
    if isinstance(content, str):
        return [{"type": content_type, "text": content}]
    if not isinstance(content, list):
        return []

    translated: list[dict[str, Any]] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "").strip().lower()
        if item_type in {"text", "input_text", "output_text"} and isinstance(item.get("text"), str):
            translated.append({"type": content_type, "text": item.get("text")})
        elif item_type == "image_url":
            image_url = item.get("image_url")
            if isinstance(image_url, dict) and isinstance(image_url.get("url"), str) and image_url["url"]:
                image_part: dict[str, Any] = {"type": "input_image", "image_url": image_url["url"]}
                if image_url.get("detail") is not None:
                    image_part["detail"] = image_url["detail"]
                translated.append(image_part)
        elif item_type == "input_image":
            image_part = {
                "type": "input_image",
                **{
                    key: copy.deepcopy(item[key])
                    for key in ("image_url", "file_id", "detail")
                    if item.get(key) is not None
                },
            }
            if image_part.get("image_url") or image_part.get("file_id"):
                translated.append(image_part)
        elif item_type in {"file", "input_file"}:
            file_payload = item.get("file") if isinstance(item.get("file"), dict) else item
            if not isinstance(file_payload, dict):
                continue
            file_part = {
                "type": "input_file",
                **{
                    key: copy.deepcopy(file_payload[key])
                    for key in ("file_id", "file_data", "filename", "file_url", "detail")
                    if file_payload.get(key) is not None
                },
            }
            if any(file_part.get(key) for key in ("file_id", "file_data", "file_url")):
                translated.append(file_part)
    return translated


def _to_openai_responses_tools(tools: Any) -> list[dict[str, Any]]:
    if not isinstance(tools, list):
        return []
    translated: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool_type = str(tool.get("type") or "").strip().lower()
        if tool_type == "custom":
            custom = tool.get("custom") if isinstance(tool.get("custom"), dict) else tool
            if not custom.get("name"):
                continue
            translated_tool = {"type": "custom", "name": str(custom["name"])}
            for field in ("description", "format"):
                if custom.get(field) is not None:
                    translated_tool[field] = copy.deepcopy(custom[field])
            translated.append(translated_tool)
            continue
        if tool_type != "function":
            continue
        function = tool.get("function")
        if not isinstance(function, dict) or not function.get("name"):
            continue
        translated_tool = {
            "type": "function",
            "name": str(function.get("name")),
            "description": str(function.get("description") or ""),
            "parameters": function.get("parameters") or {"type": "object", "properties": {}},
        }
        if function.get("strict") is not None:
            translated_tool["strict"] = bool(function["strict"])
        translated.append(translated_tool)
    return translated


def _to_openai_responses_tool_choice(tool_choice: Any) -> Any:
    if tool_choice in (None, ""):
        return None
    if isinstance(tool_choice, str):
        return tool_choice
    if isinstance(tool_choice, dict):
        choice_type = str(tool_choice.get("type") or "").strip().lower()
        if choice_type == "custom":
            custom = tool_choice.get("custom")
            name = custom.get("name") if isinstance(custom, dict) else tool_choice.get("name")
            if name:
                return {"type": "custom", "name": str(name)}
        function = tool_choice.get("function")
        if isinstance(function, dict) and function.get("name"):
            return {
                "type": "function",
                "name": str(function.get("name")),
            }
    return tool_choice


def _to_openai_responses_text_format(response_format: Any) -> dict[str, Any] | None:
    if not isinstance(response_format, dict):
        return None
    format_type = str(response_format.get("type") or "").strip().lower()
    if format_type in {"text", "json_object"}:
        return {"type": format_type}
    if format_type != "json_schema":
        return None
    json_schema = response_format.get("json_schema")
    if not isinstance(json_schema, dict):
        return None
    return {
        "type": "json_schema",
        **{
            key: copy.deepcopy(json_schema[key])
            for key in ("name", "description", "strict", "schema")
            if json_schema.get(key) is not None
        },
    }


def _tool_choice_disables_tools(tool_choice: Any) -> bool:
    if isinstance(tool_choice, str):
        return tool_choice.strip().lower() == "none"
    return isinstance(tool_choice, dict) and str(tool_choice.get("type") or "").strip().lower() == "none"


def _chat_custom_tool_names(body: Any) -> set[str]:
    if not isinstance(body, dict):
        return set()
    names: set[str] = set()
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict) or str(tool.get("type") or "").strip().lower() != "custom":
            continue
        custom = tool.get("custom")
        if isinstance(custom, dict) and custom.get("name"):
            names.add(str(custom["name"]))
    return names


def _extract_openai_responses_usage(usage: Any) -> dict[str, Any]:
    if not isinstance(usage, dict):
        return {}

    usage_present = any(
        key in usage
        for key in (
            "input_tokens",
            "prompt_tokens",
            "output_tokens",
            "completion_tokens",
            "total_tokens",
            "input_tokens_details",
            "prompt_tokens_details",
        )
    )
    if not usage_present:
        return {}
    prompt_tokens = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    result: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }
    input_details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details")
    if isinstance(input_details, dict):
        cached_present, cached_tokens = _first_present_usage_int(input_details, "cached_tokens")
        cache_creation_present, cache_creation_tokens = _first_present_usage_int(
            input_details,
            "cache_write_tokens",
            "cache_creation_tokens",
            "cache_creation_input_tokens",
            "cached_creation_tokens",
        )
        if cached_present or cache_creation_present:
            prompt_details: dict[str, Any] = {}
            if cached_present:
                prompt_details["cached_tokens"] = cached_tokens
            if cache_creation_present:
                prompt_details["cache_write_tokens"] = cache_creation_tokens
            result["prompt_tokens_details"] = prompt_details
    output_details = usage.get("output_tokens_details") or usage.get("completion_tokens_details")
    if isinstance(output_details, dict):
        reasoning_tokens = int(output_details.get("reasoning_tokens") or 0)
        if reasoning_tokens > 0:
            result["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    return result


def _first_present_usage_int(payload: dict[str, Any], *keys: str) -> tuple[bool, int]:
    for key in keys:
        if key not in payload:
            continue
        try:
            return True, max(int(payload[key] or 0), 0)
        except (TypeError, ValueError):
            return True, 0
    return False, 0


def _extract_openai_responses_message_and_tool_calls(outputs: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    message: dict[str, Any] = {"role": "assistant", "content": ""}
    tool_calls: list[dict[str, Any]] = []

    if not isinstance(outputs, list):
        return message, tool_calls

    for item in outputs:
        if not isinstance(item, dict):
            continue
        item_type = str(item.get("type") or "").strip().lower()
        if item_type == "message":
            for part in item.get("content") or []:
                if not isinstance(part, dict):
                    continue
                part_type = str(part.get("type") or "").strip().lower()
                if part_type in {"output_text", "text"} and isinstance(part.get("text"), str):
                    message["content"] += part["text"]
                    annotations = responses_annotations_to_chat(part.get("annotations"))
                    if annotations:
                        message.setdefault("annotations", []).extend(annotations)
                elif part_type == "refusal" and isinstance(part.get("refusal"), str):
                    message["refusal"] = str(message.get("refusal") or "") + part["refusal"]
        elif item_type in {"function_call", "custom_tool_call"}:
            if item_type == "custom_tool_call":
                tool_calls.append(
                    {
                        "id": str(item.get("call_id") or item.get("id") or ""),
                        "type": "custom",
                        "custom": {
                            "name": _qualified_responses_tool_name(item),
                            "input": str(item.get("input") or ""),
                        },
                    }
                )
            else:
                tool_calls.append(
                    {
                        "id": str(item.get("call_id") or item.get("id") or ""),
                        "type": "function",
                        "function": {
                            "name": _qualified_responses_tool_name(item),
                            "arguments": str(item.get("arguments") or "{}"),
                        },
                    }
                )

    return message, tool_calls


def _extract_openai_responses_logprobs(outputs: Any) -> list[dict[str, Any]]:
    if not isinstance(outputs, list):
        return []
    logprobs: list[dict[str, Any]] = []
    for item in outputs:
        if not isinstance(item, dict) or str(item.get("type") or "").strip().lower() != "message":
            continue
        for part in item.get("content") or []:
            if isinstance(part, dict):
                logprobs.extend(copy_logprobs(part.get("logprobs")))
    return logprobs


def _qualified_responses_tool_name(item: dict[str, Any]) -> str:
    name = str(item.get("name") or "").strip()
    namespace = str(item.get("namespace") or "").strip()
    if not namespace or name.startswith("mcp__") or name.startswith(namespace):
        return name
    separator = "" if namespace.endswith("__") else "__"
    return f"{namespace}{separator}{name}"


def _extract_openai_responses_reasoning_content(outputs: Any) -> str:
    if not isinstance(outputs, list):
        return ""

    parts: list[str] = []
    for item in outputs:
        if not isinstance(item, dict) or str(item.get("type") or "").strip().lower() != "reasoning":
            continue
        for summary in item.get("summary") or []:
            if isinstance(summary, dict) and isinstance(summary.get("text"), str):
                parts.append(summary["text"])
    return "".join(parts)


def _resolve_openai_responses_finish_reason(
    *,
    saw_text: bool,
    saw_tool_call: bool,
    response: Any = None,
) -> str:
    if isinstance(response, dict):
        incomplete = response.get("incomplete_details")
        reason = str(incomplete.get("reason") or "").strip().lower() if isinstance(incomplete, dict) else ""
        if reason == "max_output_tokens":
            return "length"
        if reason == "content_filter":
            return "content_filter"
    if saw_tool_call and not saw_text:
        return "tool_calls"
    return "stop"


def _chat_choice_logprobs(value: Any) -> dict[str, Any]:
    logprobs = copy_logprobs(value)
    return {"logprobs": {"content": logprobs}} if logprobs else {}


def _build_openai_delta_chunk(
    model: str,
    index: int,
    *,
    content: str | None = None,
    tool_call: dict[str, Any] | None = None,
    finish_reason: str | None = None,
    response_id: str | None = None,
    created: int = 0,
    delta_fields: dict[str, Any] | None = None,
    choice_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    delta: dict[str, Any] = {}
    if content is not None:
        delta["content"] = content
    if tool_call is not None:
        delta["tool_calls"] = [tool_call]
    if delta_fields:
        delta.update(delta_fields)
    choice = {
        "index": index,
        "delta": delta,
        "finish_reason": finish_reason,
    }
    if choice_fields:
        choice.update(choice_fields)
    return {
        "id": response_id or f"chatcmpl_{model}",
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [choice],
    }


def _build_openai_usage_chunk_from_usage(
    usage: dict[str, Any],
    model: str,
    *,
    response_id: str | None = None,
    created: int = 0,
) -> DownstreamChunk | None:
    if not usage:
        return None
    return DownstreamChunk(
        kind="json",
        payload={
            "id": response_id or f"chatcmpl_{model}",
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [],
            "usage": usage,
        },
    )


def _extract_claude_usage(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    return claude_usage_to_openai(payload)


def _merge_claude_usage_state(state: dict[str, Any], payload: Any) -> dict[str, Any]:
    usage = state.setdefault("claude_usage", {})
    if not isinstance(usage, dict):
        usage = {}
        state["claude_usage"] = usage
    if not isinstance(payload, dict):
        return usage
    for field, value in payload.items():
        if value is not None:
            usage[field] = copy.deepcopy(value)
    return usage


def _map_claude_stop_reason(reason: Any) -> str | None:
    if reason in (None, ""):
        return None
    normalized = str(reason).strip().lower()
    if normalized == "end_turn":
        return "stop"
    if normalized == "tool_use":
        return "tool_calls"
    if normalized == "max_tokens":
        return "length"
    if normalized == "stop_sequence":
        return "stop"
    return "stop"
