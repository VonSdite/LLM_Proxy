#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上游 LLM 代理服务。"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import requests
from flask import Response
from gevent import sleep

from ..application.app_context import AppContext
from ..config.auth_group_manager import (
    AuthGroupManager,
    AuthGroupSelectionError,
    SelectedAuthEntry,
)
from ..executors import OpenedUpstreamResponse, build_default_executor_registry
from ..external import LLMProvider
from ..hooks import HookContext, HookErrorType
from ..proxy_core.limits import protect_proxy_cleanup
from ..translators import build_default_translator_registry
from ..translators.stream_aggregator import (
    StreamAggregationError,
    infer_stream_aggregation_status_code,
)
from ..translators.tool_result_utils import UnsupportedToolResultContent
from ..utils.http_headers import merge_http_headers
from ..utils.net import build_requests_proxy_settings, build_requests_request_proxies
from ..utils.proxy_warning import (
    PROXY_WARNING_ERROR_CODE,
    PROXY_WARNING_STATUS_CODE,
    ProxyWarningRequired,
)
from ..utils.upstream_limits import retry_delay_seconds, sleep_before_retry
from .outbound_privacy import OutboundPrivacyContext, OutboundPrivacyService
from .privacy_span_cache import privacy_scope
from .proxy_response_builder import ProxyResponseBuilder
from .proxy_trace_logger import ProxyTraceLogger
from .proxy_transport_gateway import ProxyTransportGateway
from .upstream_observation import observe_opened
from .upstream_request_builder import build_upstream_request

MAX_STREAM_TRACE_BYTES = 1024 * 1024
_TRACE_TRUNCATED = b"\n[Stream trace truncated]"


@dataclass(frozen=True)
class ProxyErrorInfo:
    """Structured failure information for locally generated proxy errors."""

    message: str
    status_code: int = 502
    error_type: str = "upstream_error"
    error_code: str | None = None
    details: dict[str, Any] | None = None
    response_headers: dict[str, Any] | None = None


class ProxyService:
    """处理上游 LLM 代理请求。"""

    def __init__(self, ctx: AppContext, auth_group_manager: AuthGroupManager | None = None):
        self._config_manager = ctx.config_manager
        self._logger = ctx.logger
        self._trace_logger = logging.getLogger("llm_request_trace")
        self._root_path = ctx.root_path
        self._auth_group_manager = auth_group_manager
        self._executor_registry = build_default_executor_registry(self._logger)
        self._translator_registry = build_default_translator_registry()
        self._trace = ProxyTraceLogger(self._config_manager, self._trace_logger)
        self._transport = ProxyTransportGateway(self._executor_registry)
        self._privacy = OutboundPrivacyService()
        self._response_builder = ProxyResponseBuilder(
            logger=self._logger,
            trace=self._trace,
            filter_response_headers=self._filter_response_headers,
            extend_trace_buffer=self._extend_trace_buffer,
        )

    def log_downstream_request_trace(
        self,
        *,
        trace_id: str | None,
        start_line: str,
        headers: dict[str, Any],
        payload: Any,
        route_name: str | None = None,
        client_ip: str | None = None,
        provider_name: str | None = None,
        request_model: str | None = None,
        target_format: str | None = None,
    ) -> None:
        self._trace.log_entry(
            stage="downstream_request",
            trace_id=trace_id,
            start_line=start_line,
            headers=headers,
            payload=payload,
            route_name=route_name,
            client_ip=client_ip,
            provider_name=provider_name,
            request_model=request_model,
            target_format=target_format,
        )

    def log_downstream_response_trace(
        self,
        *,
        trace_id: str | None,
        status_code: int,
        headers: dict[str, Any],
        payload: Any,
        route_name: str | None = None,
        client_ip: str | None = None,
        provider_name: str | None = None,
        request_model: str | None = None,
        target_format: str | None = None,
        error_type: str | None = None,
    ) -> None:
        self._trace.log_entry(
            stage="downstream_response",
            trace_id=trace_id,
            start_line=self._trace.build_response_start_line(status_code),
            headers=headers,
            payload=payload,
            route_name=route_name,
            client_ip=client_ip,
            provider_name=provider_name,
            request_model=request_model,
            target_format=target_format,
            status_code=status_code,
            error_type=error_type,
        )

    def proxy_request(
        self,
        provider: LLMProvider,
        request_data: dict[str, Any],
        request_headers: dict[str, str],
        on_complete: Callable[[dict[str, Any]], None] | None = None,
        forward_stream_usage: bool = False,
        resolved_target_format: str | None = None,
        trace_id: str | None = None,
        route_name: str | None = None,
        client_ip: str | None = None,
        on_stream_failure: Callable[[dict[str, Any]], None] | None = None,
        force_safe_desensitization: bool = False,
        replay_identity: str | None = None,
    ) -> tuple[Response | None, int, ProxyErrorInfo | None]:
        """代理请求到目标 provider，并处理重试、格式转换与 guard。"""
        target_url = provider.api
        requested_model = request_data["model"]
        downstream_stream_requested = bool(request_data.get("stream", False))
        force_nonstream_response = bool(provider.force_upstream_stream and not downstream_stream_requested)
        upstream_model = self._get_upstream_model_name(provider.name, requested_model)
        timeout_seconds = provider.timeout_seconds
        max_retries = provider.max_retries
        verify_ssl = provider.verify_ssl
        proxy_settings = build_requests_proxy_settings(
            provider.proxy_mode,
            provider.proxy,
            proxy_mode_error_message="Provider proxy_mode must be one of: direct, system, custom",
            proxy_url_error_message="Provider proxy must be a valid absolute URL",
        )
        request_proxies = build_requests_request_proxies(proxy_settings)
        downstream_target_format = self._resolve_downstream_target_format(
            provider,
            resolved_target_format,
        )
        translator = self._translator_registry.get(provider.source_format, downstream_target_format)
        upstream_request_data = self._build_upstream_request_data(request_data, upstream_model)
        privacy_context: OutboundPrivacyContext | None = None
        initial_context = None
        if provider.safe_desensitization_enabled or force_safe_desensitization:
            trace_id = None
            caller = replay_identity or client_ip
            scope = privacy_scope(
                "provider",
                caller or "",
                provider.name,
                target_url,
                upstream_model,
                provider.source_format,
                downstream_target_format,
            )
            privacy_result = self._privacy.sanitize_request_body(
                upstream_request_data, scope=scope, cache_enabled=bool(caller)
            )
            upstream_request_data = privacy_result.body
            initial_context = privacy_result.context
            if initial_context.enabled or initial_context.cache_hits:
                self._logger.info(
                    "Outbound privacy scan: provider=%s replacements=%s occurrences=%s cache_hits=%s scanned_chars=%s wait_ms=%.1f scan_ms=%.1f",
                    provider.name,
                    initial_context.replacement_count,
                    initial_context.occurrences,
                    initial_context.cache_hits,
                    initial_context.scanned_chars,
                    initial_context.wait_ms,
                    initial_context.scan_ms,
                )
        last_error: ProxyErrorInfo | None = None
        previous_status_code: int | None = None
        previous_error_type: HookErrorType | None = None

        def build_request(
            attempt: int,
            selected_auth: SelectedAuthEntry | None,
        ) -> tuple[dict[str, str], dict[str, Any], dict[str, Any], HookContext]:
            headers = self._filter_upstream_request_headers(request_headers)
            if initial_context is not None:
                sanitized_headers = self._privacy.sanitize_request_headers(headers)
                if len(sanitized_headers) != len(headers):
                    self._logger.debug(
                        "Outbound privacy stripped credential headers: provider=%s",
                        provider.name,
                    )
                headers = sanitized_headers
            headers["content-type"] = "application/json"
            trusted_headers = {}
            if selected_auth is not None:
                trusted_headers = selected_auth.headers_mapping()
                headers = merge_http_headers(headers, trusted_headers)
            elif provider.api_key:
                trusted_headers = {"authorization": f"Bearer {provider.api_key}"}
                headers = merge_http_headers(headers, trusted_headers)

            def finalize_body(body):
                nonlocal privacy_context
                checked = self._privacy.sanitize_request_body(body, previous=initial_context)
                privacy_context = checked.context
                return checked.body

            built_request = build_upstream_request(
                root_path=self._root_path,
                logger=self._logger,
                provider=provider,
                request_model=requested_model,
                upstream_model=upstream_model,
                provider_target_format=downstream_target_format,
                request_data=upstream_request_data,
                request_headers=headers,
                translator=translator,
                attempt=attempt,
                previous_status_code=previous_status_code,
                previous_error_type=previous_error_type,
                auth_group_name=(selected_auth.auth_group_name if selected_auth is not None else provider.auth_group),
                auth_entry_id=(selected_auth.entry_id if selected_auth is not None else None),
                force_upstream_stream=force_nonstream_response,
                finalize_body=finalize_body if initial_context is not None else None,
            )
            final_headers = built_request.headers
            if initial_context is not None:
                final_headers = merge_http_headers(
                    self._privacy.sanitize_request_headers(final_headers), trusted_headers
                )
            return (
                final_headers,
                built_request.original_body,
                built_request.translated_body,
                built_request.request_ctx,
            )

        for attempt in range(max_retries):
            selected_auth: SelectedAuthEntry | None = None
            attempt_finalized = False

            @protect_proxy_cleanup()
            def finalize_attempt(
                *,
                status_code: int | None = None,
                error_type: HookErrorType | None = None,
                error_message: str | None = None,
                response_headers: dict[str, Any] | None = None,
                usage: dict[str, Any] | None = None,
            ) -> None:
                nonlocal attempt_finalized
                if attempt_finalized:
                    return
                attempt_finalized = True
                if selected_auth is None or self._auth_group_manager is None:
                    return
                self._auth_group_manager.finish(
                    selected_auth,
                    status_code=status_code,
                    error_type=error_type,
                    error_message=error_message,
                    response_headers=response_headers,
                    usage=usage,
                )

            try:
                if self._auth_group_manager is not None and provider.auth_group:
                    selected_auth = self._auth_group_manager.acquire(provider.auth_group)

                headers, original_body, translated_body, request_ctx = build_request(attempt, selected_auth)
                requested_stream = request_ctx.stream
                if requested_stream:
                    headers = merge_http_headers(headers, {"Accept-Encoding": "identity"})
                effective_upstream_model = request_ctx.upstream_model
                translated_upstream_model = translated_body["model"]
                self._logger.info(
                    "Proxying upstream request: provider=%s transport=%s source=%s target=%s model=%s attempt=%s/%s stream=%s auth_group=%s auth_entry=%s",
                    provider.name,
                    provider.transport,
                    provider.source_format,
                    downstream_target_format,
                    translated_upstream_model,
                    attempt + 1,
                    max_retries,
                    requested_stream,
                    request_ctx.auth_group_name or "<none>",
                    request_ctx.auth_entry_id or "<none>",
                )
                self._trace.log_entry(
                    stage="upstream_request",
                    trace_id=trace_id,
                    start_line=self._transport.build_upstream_request_start_line(
                        provider.transport,
                        target_url,
                    ),
                    headers=headers,
                    payload=translated_body,
                    route_name=route_name,
                    client_ip=client_ip,
                    provider_name=provider.name,
                    request_model=requested_model,
                    upstream_model=translated_upstream_model,
                    target_format=downstream_target_format,
                    stream=requested_stream,
                    attempt=attempt + 1,
                )
                if selected_auth is not None and self._auth_group_manager is not None:
                    self._auth_group_manager.mark_request_dispatched(selected_auth)

                opened = self._coerce_opened_response(
                    observe_opened(
                        lambda: self._open_upstream_response(
                            provider,
                            headers,
                            translated_body,
                            requested_stream,
                            target_url,
                            request_proxies,
                            timeout_seconds,
                            verify_ssl,
                        ),
                        requested_model,
                        actual_model=translated_upstream_model,
                        upstream_protocol=provider.source_format,
                    )
                )

                retry_delay = None
                if self._transport.should_retry_status_code(opened.status_code) and attempt < max_retries - 1:
                    retry_delay = retry_delay_seconds(
                        attempt, None if selected_auth is not None else getattr(opened.response, "headers", {})
                    )
                if retry_delay is not None:
                    previous_status_code = opened.status_code
                    previous_error_type = None
                    raw_response_headers = dict(getattr(opened.response, "headers", {}) or {})
                    _, _, retry_summary = self._response_builder.consume_upstream_error(
                        provider=provider,
                        opened=opened,
                        downstream_target_format=downstream_target_format,
                        trace_id=trace_id,
                        route_name=route_name,
                        client_ip=client_ip,
                        request_model=requested_model,
                        upstream_model=effective_upstream_model,
                        privacy_context=privacy_context,
                    )
                    finalize_attempt(
                        status_code=opened.status_code,
                        error_message=retry_summary,
                        response_headers=raw_response_headers,
                    )
                    self._logger.warning(
                        "Retryable upstream status (attempt %s/%s): provider=%s status=%s stream=%s, retrying",
                        attempt + 1,
                        max_retries,
                        provider.name,
                        opened.status_code,
                        opened.is_stream,
                    )
                    sleep(retry_delay)
                    continue

                if 300 <= opened.status_code < 400:
                    raw_response_headers = dict(getattr(opened.response, "headers", {}) or {})
                    location = str(
                        raw_response_headers.get("Location") or raw_response_headers.get("location") or ""
                    ).strip()
                    close = getattr(opened.response, "close", None)
                    if callable(close):
                        close()
                    message = f"Upstream returned redirect {opened.status_code}"
                    if privacy_context is not None:
                        location = ""
                    if location:
                        message = f"{message}: {location}"
                    last_error = ProxyErrorInfo(
                        message=message,
                        status_code=502,
                        error_type="upstream_error",
                        error_code="upstream_redirect",
                        details={
                            "redirect_url": location,
                            "upstream_status": opened.status_code,
                        },
                    )
                    finalize_attempt(
                        status_code=opened.status_code,
                        error_message=message,
                        response_headers=raw_response_headers,
                    )
                    return None, 502, last_error

                if requested_stream != opened.is_stream:
                    self._logger.warning(
                        "Stream mode mismatch: provider=%s requested_stream=%s upstream_stream=%s decoder=%s content_type=%s",
                        provider.name,
                        requested_stream,
                        opened.is_stream,
                        opened.stream_format,
                        opened.content_type,
                    )

                if opened.status_code >= 400:
                    raw_response_headers = dict(getattr(opened.response, "headers", {}) or {})
                    response, error_summary = self._response_builder.build_error_response(
                        provider=provider,
                        opened=opened,
                        downstream_target_format=downstream_target_format,
                        trace_id=trace_id,
                        route_name=route_name,
                        client_ip=client_ip,
                        request_model=requested_model,
                        upstream_model=effective_upstream_model,
                        privacy_context=privacy_context,
                    )
                    finalize_attempt(
                        status_code=opened.status_code,
                        error_message=error_summary,
                        response_headers=raw_response_headers,
                    )
                    return response, opened.status_code, None

                if force_nonstream_response and opened.is_stream:
                    response = self._response_builder.build_aggregated_nonstream_response(
                        provider=provider,
                        translator=translator,
                        request_ctx=request_ctx,
                        downstream_target_format=downstream_target_format,
                        original_request=original_body,
                        translated_request=translated_body,
                        opened=opened,
                        on_complete=on_complete,
                        finalize_attempt=finalize_attempt,
                        return_error_response=attempt >= max_retries - 1,
                        trace_id=trace_id,
                        route_name=route_name,
                        client_ip=client_ip,
                        privacy_context=privacy_context,
                    )
                elif opened.is_stream:
                    response = self._response_builder.build_stream_response(
                        provider=provider,
                        translator=translator,
                        request_ctx=request_ctx,
                        downstream_target_format=downstream_target_format,
                        original_request=original_body,
                        translated_request=translated_body,
                        opened=opened,
                        on_complete=on_complete,
                        forward_stream_usage=forward_stream_usage,
                        finalize_attempt=finalize_attempt,
                        trace_id=trace_id,
                        route_name=route_name,
                        client_ip=client_ip,
                        on_stream_failure=on_stream_failure,
                        privacy_context=privacy_context,
                    )
                else:
                    response = self._response_builder.build_nonstream_response(
                        provider=provider,
                        translator=translator,
                        request_ctx=request_ctx,
                        downstream_target_format=downstream_target_format,
                        original_request=original_body,
                        translated_request=translated_body,
                        opened=opened,
                        on_complete=on_complete,
                        finalize_attempt=finalize_attempt,
                        trace_id=trace_id,
                        route_name=route_name,
                        client_ip=client_ip,
                        privacy_context=privacy_context,
                    )

                log_message = "Upstream response opened" if opened.is_stream else "Upstream request completed"
                self._logger.info(
                    "%s: provider=%s transport=%s source=%s target=%s status=%s stream=%s",
                    log_message,
                    provider.name,
                    provider.transport,
                    provider.source_format,
                    downstream_target_format,
                    opened.status_code,
                    opened.is_stream,
                )
                response_status_code = int(getattr(response, "status_code", opened.status_code))
                return response, response_status_code, None
            except AuthGroupSelectionError as exc:
                last_error = ProxyErrorInfo(
                    message=exc.message,
                    status_code=exc.status_code,
                    error_type=exc.error_type,
                    error_code=exc.error_code,
                    response_headers={"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None,
                )
                self._logger.warning(
                    "Auth group unavailable: provider=%s auth_group=%s status=%s error=%s",
                    provider.name,
                    provider.auth_group or "<none>",
                    exc.status_code,
                    exc.message,
                )
                return None, exc.status_code, last_error
            except StreamAggregationError as exc:
                inferred_status_code = infer_stream_aggregation_status_code(exc)
                previous_status_code = inferred_status_code
                previous_error_type = None
                last_error = ProxyErrorInfo(
                    message=exc.message,
                    status_code=502,
                    error_type=exc.error_type,
                    error_code=str(exc.error_code) if exc.error_code not in (None, "") else None,
                )
                raw_response_headers = dict(getattr(opened.response, "headers", {}) or {})
                self._logger.warning(
                    "Upstream stream aggregation failed (attempt %s/%s): provider=%s status=%s error=%s",
                    attempt + 1,
                    max_retries,
                    provider.name,
                    inferred_status_code,
                    exc.message,
                )
                finalize_attempt(
                    status_code=inferred_status_code,
                    error_message=exc.message,
                    response_headers=raw_response_headers,
                )
                if attempt < max_retries - 1:
                    sleep_before_retry(attempt)
                    continue
            except requests.exceptions.RequestException as exc:
                previous_status_code = None
                previous_error_type = self._transport.classify_request_error(exc)
                last_error = self._build_transport_error_info("HTTP", exc, max_retries)
                self._logger.error(
                    "HTTP upstream request error (attempt %s/%s): provider=%s error=%s",
                    attempt + 1,
                    max_retries,
                    provider.name,
                    exc,
                )
                finalize_attempt(
                    error_type=previous_error_type,
                    error_message=str(exc),
                )
                if attempt < max_retries - 1:
                    sleep_before_retry(attempt)
                    continue
            except ProxyWarningRequired as exc:
                last_error = ProxyErrorInfo(
                    message=str(exc),
                    status_code=PROXY_WARNING_STATUS_CODE,
                    error_type="upstream_error",
                    error_code=PROXY_WARNING_ERROR_CODE,
                    details=exc.to_details(),
                )
                self._logger.warning(
                    "Network proxy warning required: provider=%s confirmation_url=%s error=%s",
                    provider.name,
                    exc.confirmation_url,
                    exc.auto_confirm_error or "",
                )
                finalize_attempt(
                    status_code=PROXY_WARNING_STATUS_CODE,
                    error_message=str(exc),
                )
                return None, PROXY_WARNING_STATUS_CODE, last_error
            except OSError as exc:
                previous_status_code = None
                previous_error_type = HookErrorType.TRANSPORT_ERROR
                last_error = self._build_transport_error_info("HTTP", exc, max_retries)
                self._logger.error(
                    "HTTP upstream request error (attempt %s/%s): provider=%s error=%s",
                    attempt + 1,
                    max_retries,
                    provider.name,
                    exc,
                )
                finalize_attempt(
                    error_type=previous_error_type,
                    error_message=str(exc),
                )
                if attempt < max_retries - 1:
                    sleep_before_retry(attempt)
                    continue
            except UnsupportedToolResultContent as exc:
                finalize_attempt()
                failure = ProxyErrorInfo(
                    message=str(exc),
                    status_code=400,
                    error_type="invalid_request_error",
                    error_code="unsupported_tool_result_content",
                )
                return None, failure.status_code, failure
            except BaseException:
                finalize_attempt()
                raise

        if last_error is None:
            last_error = ProxyErrorInfo(
                message="Upstream request failed after retries",
                status_code=502,
                error_type="upstream_error",
                error_code="upstream_request_failed",
            )
        return None, last_error.status_code, last_error

    def _open_upstream_response(
        self,
        provider: LLMProvider,
        headers: dict[str, str],
        body: dict[str, Any],
        requested_stream: bool,
        target_url: str,
        request_proxies: dict[str, str | None] | None,
        timeout_seconds: int,
        verify_ssl: bool,
    ) -> OpenedUpstreamResponse:
        del target_url
        return self._transport.open_upstream_response(
            provider=provider,
            headers=headers,
            body=body,
            requested_stream=requested_stream,
            timeout_seconds=timeout_seconds,
            verify_ssl=verify_ssl,
            request_proxies=request_proxies,
        )

    @staticmethod
    def _coerce_opened_response(result: Any) -> OpenedUpstreamResponse:
        return ProxyTransportGateway.coerce_opened_response(result)

    @staticmethod
    def _build_transport_error_info(
        transport: str,
        exc: Exception,
        max_retries: int,
    ) -> ProxyErrorInfo:
        _, message = ProxyTransportGateway.build_transport_error_info(
            transport,
            exc,
            max_retries,
        )
        return ProxyErrorInfo(
            message=message,
            status_code=502,
            error_type="upstream_error",
            error_code="upstream_request_failed",
        )

    @staticmethod
    def _get_upstream_model_name(provider_name: str, requested_model_name: str) -> str:
        prefix = f"{provider_name}/"
        if requested_model_name.startswith(prefix):
            return requested_model_name[len(prefix) :]
        return requested_model_name

    @staticmethod
    def _build_upstream_request_data(request_data: dict[str, Any], upstream_model: str) -> dict[str, Any]:
        upstream_request_data = dict(request_data)
        upstream_request_data["model"] = upstream_model
        return upstream_request_data

    @staticmethod
    def _filter_upstream_request_headers(headers: dict[str, str]) -> dict[str, str]:
        excluded = {"authorization"}
        return {key: value for key, value in headers.items() if key.lower() not in excluded}

    @staticmethod
    def _resolve_downstream_target_format(
        provider: LLMProvider,
        resolved_target_format: str | None = None,
    ) -> str:
        normalized_target_format = str(resolved_target_format or "").strip().lower()
        if normalized_target_format:
            return normalized_target_format

        provider_target_formats = tuple(
            str(item or "").strip().lower()
            for item in getattr(provider, "target_formats", ())
            if str(item or "").strip()
        )
        if provider_target_formats:
            return provider_target_formats[0]
        return ""

    @staticmethod
    def _should_retry_status_code(status_code: int) -> bool:
        return ProxyTransportGateway.should_retry_status_code(status_code)

    @staticmethod
    def _classify_request_error(
        exc: requests.exceptions.RequestException,
    ) -> HookErrorType:
        return ProxyTransportGateway.classify_request_error(exc)

    @staticmethod
    def _iter_stream_chunks_with_trace(
        upstream_chunks: Iterator[bytes],
        payload_buffer: bytearray | None,
    ) -> Iterator[bytes]:
        for chunk in upstream_chunks:
            if not chunk:
                continue
            ProxyService._extend_trace_buffer(payload_buffer, chunk)
            yield chunk

    def _is_trace_enabled(self, trace_id: str | None) -> bool:
        return self._trace.is_enabled(trace_id)

    @staticmethod
    def _extend_trace_buffer(payload_buffer: bytearray | None, payload: Any) -> None:
        """日志队列只限制已提交记录，长连接的上下游调试副本也需独立限长。"""
        if payload_buffer is None or len(payload_buffer) > MAX_STREAM_TRACE_BYTES:
            return
        data = ProxyService._coerce_trace_bytes(payload)
        remaining = MAX_STREAM_TRACE_BYTES - len(payload_buffer)
        if len(data) <= remaining:
            payload_buffer.extend(data)
        else:
            payload_buffer.extend(data[:remaining])
            payload_buffer.extend(_TRACE_TRUNCATED)

    @staticmethod
    def _filter_response_headers(headers: Any) -> dict[str, str]:
        excluded = {
            "transfer-encoding",
            "connection",
            "keep-alive",
            "proxy-authenticate",
            "proxy-authorization",
            "te",
            "trailers",
            "upgrade",
            "set-cookie",
            "content-length",
            "content-encoding",
            "content-type",
        }
        return {key: value for key, value in headers.items() if key.lower() not in excluded}

    @staticmethod
    def _coerce_trace_bytes(payload: Any) -> bytes:
        return ProxyTraceLogger.coerce_trace_bytes(payload)
