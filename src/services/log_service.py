#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""日志服务。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from ..application.app_context import AppContext
from ..proxy_core.image_calls import normalize_image_calls
from ..repositories import LogRepository
from ..utils.local_time import normalize_local_datetime_text


class LogService:
    """封装请求日志相关业务逻辑。"""

    def __init__(self, ctx: AppContext, repository: LogRepository):
        self._logger = ctx.logger
        self._repository = repository

    @staticmethod
    def _format_request_log(log: dict[str, Any]) -> dict[str, Any]:
        """统一请求时间格式，汇总各次上游尝试实际发生的图片调用。"""
        normalized = dict(log)
        normalized["start_time"] = normalize_local_datetime_text(normalized.get("start_time"))
        normalized["end_time"] = normalize_local_datetime_text(normalized.get("end_time"))
        normalized["created_at"] = normalize_local_datetime_text(normalized.get("created_at"))
        attempts = normalized.get("upstream_attempts")
        if isinstance(attempts, str) and '"image_calls"' in attempts:
            try:
                attempts = json.loads(attempts)
            except ValueError:
                attempts = None
        if isinstance(attempts, list):
            images = [
                call
                for attempt in attempts
                if isinstance(attempt, dict)
                for call in normalize_image_calls(attempt.get("image_calls"))
            ]
            if images:
                normalized["image_calls"] = images
        return normalized

    def log_request(
        self,
        request_model: str,
        response_model: str | None,
        total_tokens: int,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        usage_status: str | None = None,
        cache_read_input_tokens: int = 0,
        cache_creation_input_tokens: int = 0,
        cache_usage_status: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        ip_address: str | None = None,
        api_key_id: int | None = None,
        target_model_id: str | None = None,
        auth_file_name: str | None = None,
        auth_account_id: str | None = None,
        estimated_cost_usd: float | None = None,
        outcome: str | None = None,
        http_status: int | None = None,
        error_type: str | None = None,
        is_stream: bool | None = None,
        duration_ms: float | None = None,
        first_token_latency_ms: float | None = None,
        tps: float | None = None,
        tps_unavailable_reason: str | None = None,
        upstream_attempts: list[dict[str, Any]] | None = None,
        error_message: str | None = None,
    ) -> int | None:
        """记录一次请求日志。"""
        try:
            log_id = self._repository.insert(
                request_model=request_model,
                target_model_id=target_model_id,
                response_model=response_model,
                total_tokens=total_tokens,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                usage_status=usage_status,
                cache_read_input_tokens=cache_read_input_tokens,
                cache_creation_input_tokens=cache_creation_input_tokens,
                cache_usage_status=cache_usage_status,
                start_time=start_time,
                end_time=end_time,
                ip_address=ip_address,
                api_key_id=api_key_id,
                auth_file_name=auth_file_name,
                auth_account_id=auth_account_id,
                estimated_cost_usd=estimated_cost_usd,
                outcome=outcome,
                http_status=http_status,
                error_type=error_type,
                error_message=error_message,
                is_stream=is_stream,
                duration_ms=duration_ms,
                first_token_latency_ms=first_token_latency_ms,
                tps=tps,
                tps_unavailable_reason=tps_unavailable_reason,
                upstream_attempts=upstream_attempts,
            )
            self._logger.info(
                "Request log saved: id=%s model=%s target_model_id=%s response_model=%s total_tokens=%s "
                "ip=%s api_key_id=%s",
                log_id,
                request_model,
                target_model_id,
                response_model,
                total_tokens,
                ip_address,
                api_key_id,
            )
            return log_id
        except Exception as exc:
            self._logger.error(f"Failed to log request: {exc}")
            return None

    def get_overview(
        self,
        start_date,
        end_date,
        username=None,
        request_model=None,
        *,
        response_model=None,
        ip_address=None,
        target_model_id=None,
        interval="1d",
    ):
        """保留日聚合总量，按请求明细提供分钟与小时趋势及观测样本。"""
        return self._repository.get_overview(
            start_date,
            end_date,
            username,
            request_model,
            response_model=response_model,
            ip_address=ip_address,
            target_model_id=target_model_id,
            interval=interval,
        )

    def get_statistics(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        username: str | Sequence[str] | None = None,
        request_model: str | Sequence[str] | None = None,
        sort_key: str | None = None,
        sort_direction: str | None = None,
        response_model: str | Sequence[str] | None = None,
        ip_address: str | Sequence[str] | None = None,
        target_model_id: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """获取统计聚合数据。"""
        try:
            rows = self._repository.get_statistics(
                start_date,
                end_date,
                username=username,
                request_model=request_model,
                response_model=response_model,
                ip_address=ip_address,
                target_model_id=target_model_id,
                sort_key=sort_key,
                sort_direction=sort_direction,
            )
            result = [
                {
                    "request_model": row["request_model"],
                    **{
                        key: row[key]
                        for key in (
                            "success_count",
                            "error_count",
                            "cancelled_count",
                            "unknown_count",
                            "recorded_count",
                            "success_rate",
                        )
                    },
                    "target_model_id": row["target_model_id"],
                    "response_model": row["response_model"],
                    "ip_address": row["ip_address"],
                    "username": row["username"],
                    "request_count": row["request_count"],
                    **{key: value for key, value in row.items() if key.startswith("upstream_")},
                    "total_tokens": row["total_tokens"],
                    "prompt_tokens": row["prompt_tokens"],
                    "completion_tokens": row["completion_tokens"],
                    "usage_status": row["usage_status"],
                    "cache_read_input_tokens": row["cache_read_input_tokens"],
                    "cache_creation_input_tokens": row["cache_creation_input_tokens"],
                    "cache_known_prompt_tokens": row["cache_known_prompt_tokens"],
                    "cache_hit_rate": row["cache_hit_rate"],
                    "cache_usage_status": row["cache_usage_status"],
                }
                for row in rows
            ]
            self._logger.debug(
                "Statistics queried: start_date=%s end_date=%s username=%s request_model=%s "
                "sort_key=%s sort_direction=%s rows=%s",
                start_date,
                end_date,
                username,
                request_model,
                sort_key,
                sort_direction,
                len(result),
            )
            return result
        except Exception as exc:
            self._logger.error(f"Failed to get statistics: {exc}")
            return []

    def get_user_usage_summary(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        username: str | Sequence[str] | None = None,
        request_model: str | Sequence[str] | None = None,
        sort_key: str | None = None,
        sort_direction: str | None = None,
        response_model: str | Sequence[str] | None = None,
        ip_address: str | Sequence[str] | None = None,
        target_model_id: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """获取用户维度的用量汇总。"""
        try:
            rows = self._repository.get_user_usage_summary(
                start_date,
                end_date,
                username=username,
                request_model=request_model,
                response_model=response_model,
                ip_address=ip_address,
                target_model_id=target_model_id,
                sort_key=sort_key,
                sort_direction=sort_direction,
            )
            result = [
                {
                    "username": row["username"],
                    "request_count": row["request_count"],
                    **{key: value for key, value in row.items() if key.startswith("upstream_")},
                    "total_tokens": row["total_tokens"],
                    "prompt_tokens": row["prompt_tokens"],
                    "completion_tokens": row["completion_tokens"],
                    "usage_status": row["usage_status"],
                    "cache_read_input_tokens": row["cache_read_input_tokens"],
                    "cache_creation_input_tokens": row["cache_creation_input_tokens"],
                    "cache_known_prompt_tokens": row["cache_known_prompt_tokens"],
                    "cache_hit_rate": row["cache_hit_rate"],
                    "cache_usage_status": row["cache_usage_status"],
                    "ip_count": row["ip_count"],
                    **{
                        key: row[key]
                        for key in (
                            "success_count",
                            "error_count",
                            "cancelled_count",
                            "unknown_count",
                            "recorded_count",
                            "success_rate",
                        )
                    },
                    "last_request_date": row["last_request_date"],
                }
                for row in rows
            ]
            self._logger.debug(
                "User usage summary queried: start_date=%s end_date=%s username=%s request_model=%s "
                "sort_key=%s sort_direction=%s rows=%s",
                start_date,
                end_date,
                username,
                request_model,
                sort_key,
                sort_direction,
                len(result),
            )
            return result
        except Exception as exc:
            self._logger.error(f"Failed to get user usage summary: {exc}")
            return []

    def get_api_key_usage_summary(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        username: str | Sequence[str] | None = None,
        request_model: str | Sequence[str] | None = None,
        sort_key: str | None = None,
        sort_direction: str | None = None,
        response_model: str | Sequence[str] | None = None,
        ip_address: str | Sequence[str] | None = None,
        target_model_id: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """获取 API Key 维度的时间范围用量汇总。"""
        try:
            rows = self._repository.get_api_key_usage_summary(
                start_date,
                end_date,
                username=username,
                request_model=request_model,
                response_model=response_model,
                ip_address=ip_address,
                target_model_id=target_model_id,
                sort_key=sort_key,
                sort_direction=sort_direction,
            )
            result = [dict(row) for row in rows]
            self._logger.debug(
                "API key usage summary queried: start_date=%s end_date=%s username=%s request_model=%s "
                "sort_key=%s sort_direction=%s rows=%s",
                start_date,
                end_date,
                username,
                request_model,
                sort_key,
                sort_direction,
                len(result),
            )
            return result
        except Exception as exc:
            self._logger.error(f"Failed to get API key usage summary: {exc}")
            return []

    def get_request_logs(
        self,
        page: int = 1,
        page_size: int = 50,
        start_date: str | None = None,
        end_date: str | None = None,
        username: str | Sequence[str] | None = None,
        request_model: str | Sequence[str] | None = None,
        sort_key: str | None = None,
        sort_direction: str | None = None,
        response_model: str | Sequence[str] | None = None,
        ip_address: str | Sequence[str] | None = None,
        target_model_id: str | Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """获取请求日志分页数据。"""
        try:
            result = self._repository.get_logs(
                page,
                page_size,
                start_date,
                end_date,
                username=username,
                request_model=request_model,
                response_model=response_model,
                ip_address=ip_address,
                target_model_id=target_model_id,
                sort_key=sort_key,
                sort_direction=sort_direction,
            )
            result["logs"] = [self._format_request_log(log) for log in result.get("logs", [])]
            return result
        except Exception as exc:
            self._logger.error(f"Failed to get request logs: {exc}")
            return {
                "total": 0,
                "page": page,
                "page_size": page_size,
                "total_pages": 0,
                "logs": [],
            }

    def get_all_request_logs(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        username: str | Sequence[str] | None = None,
        request_model: str | Sequence[str] | None = None,
        sort_key: str | None = None,
        sort_direction: str | None = None,
        response_model: str | Sequence[str] | None = None,
        ip_address: str | Sequence[str] | None = None,
        target_model_id: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """获取完整请求日志列表。"""
        try:
            rows = self._repository.get_all_logs(
                start_date,
                end_date,
                username=username,
                request_model=request_model,
                response_model=response_model,
                ip_address=ip_address,
                target_model_id=target_model_id,
                sort_key=sort_key,
                sort_direction=sort_direction,
            )
            return [self._format_request_log(dict(row)) for row in rows]
        except Exception as exc:
            self._logger.error(f"Failed to get all request logs: {exc}")
            return []

    def export_daily_stats(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        username: str | Sequence[str] | None = None,
        request_model: str | Sequence[str] | None = None,
        ip_address: str | Sequence[str] | None = None,
        response_model: str | Sequence[str] | None = None,
        target_model_id: str | Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """导出统计迁移包。"""
        request_logs = self._repository.export_request_logs(
            start_date=start_date,
            end_date=end_date,
            username=username,
            request_model=request_model,
            response_model=response_model,
            ip_address=ip_address,
            target_model_id=target_model_id,
        )
        daily_stats = self._repository.export_daily_stats(
            start_date=start_date,
            end_date=end_date,
            username=username,
            request_model=request_model,
            response_model=response_model,
            ip_address=ip_address,
            target_model_id=target_model_id,
        )
        self._logger.debug(
            "Statistics package exported: start_date=%s end_date=%s username=%s request_model=%s "
            "ip_address=%s request_logs=%s daily_request_stats=%s",
            start_date,
            end_date,
            username,
            request_model,
            ip_address,
            len(request_logs),
            len(daily_stats),
        )
        return {
            "version": 6,
            "kind": "llm_proxy.statistics",
            "request_logs": request_logs,
            "daily_request_stats": daily_stats,
        }

    def import_daily_stats(self, payload: Any) -> dict[str, Any]:
        """导入统计迁移包。"""
        if not isinstance(payload, dict):
            raise ValueError("Statistics import payload must be a JSON object")

        request_logs = payload.get("request_logs", [])
        daily_stats = payload.get("daily_request_stats", [])
        if not isinstance(request_logs, list):
            raise ValueError("Statistics import payload request_logs must be a list")
        if not isinstance(daily_stats, list):
            raise ValueError("Statistics import payload daily_request_stats must be a list")
        if not request_logs and not daily_stats:
            raise ValueError("Statistics import payload must include request_logs or daily_request_stats")

        request_logs_result = (
            self._repository.import_request_logs(request_logs)
            if request_logs
            else {"count": 0, "inserted_count": 0, "skipped_count": 0, "duplicate_count": 0}
        )
        daily_stats_result = (
            self._repository.import_daily_stats(daily_stats)
            if daily_stats
            else {"count": 0, "inserted_count": 0, "updated_count": 0, "merged_count": 0}
        )
        result = {
            "count": request_logs_result.get("count", 0) + daily_stats_result.get("count", 0),
            "inserted_count": request_logs_result.get("inserted_count", 0)
            + daily_stats_result.get("inserted_count", 0),
            "updated_count": daily_stats_result.get("updated_count", 0),
            "merged_count": daily_stats_result.get("merged_count", 0),
            "skipped_count": request_logs_result.get("skipped_count", 0),
            "duplicate_count": request_logs_result.get("duplicate_count", 0),
            "request_logs_count": request_logs_result.get("count", 0),
            "request_logs_inserted_count": request_logs_result.get("inserted_count", 0),
            "request_logs_skipped_count": request_logs_result.get("skipped_count", 0),
            "request_logs_duplicate_count": request_logs_result.get("duplicate_count", 0),
            "daily_request_stats_count": daily_stats_result.get("count", 0),
            "daily_request_stats_inserted_count": daily_stats_result.get("inserted_count", 0),
            "daily_request_stats_updated_count": daily_stats_result.get("updated_count", 0),
            "daily_request_stats_merged_count": daily_stats_result.get("merged_count", 0),
        }
        self._logger.info(
            "Statistics package imported: count=%s request_logs_inserted=%s request_logs_skipped=%s "
            "daily_request_stats_inserted=%s daily_request_stats_merged=%s",
            result.get("count", 0),
            result.get("request_logs_inserted_count", 0),
            result.get("request_logs_skipped_count", 0),
            result.get("daily_request_stats_inserted_count", 0),
            result.get("daily_request_stats_merged_count", 0),
        )
        return result

    def get_filter_options(self) -> dict[str, list[str]]:
        """读取统计筛选候选。"""
        return self._repository.get_filter_options()

    def get_unique_usernames(self) -> list[str]:
        """获取有日志记录的用户名列表。"""
        try:
            usernames = self._repository.get_unique_usernames()
            self._logger.debug(f"Unique usernames queried: count={len(usernames)}")
            return usernames
        except Exception as exc:
            self._logger.error(f"Failed to get unique usernames: {exc}")
            return []

    def get_unique_request_models(self) -> list[str]:
        """获取有日志记录的请求模型列表。"""
        try:
            models = self._repository.get_unique_request_models()
            self._logger.debug(f"Unique request models queried: count={len(models)}")
            return models
        except Exception as exc:
            self._logger.error(f"Failed to get unique request models: {exc}")
            return []
