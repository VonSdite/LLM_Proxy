#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""请求日志仓储。"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from ..proxy_core.image_calls import normalize_image_calls
from ..utils.database import ConnectionFactory, SQLiteCursor, SQLiteRow, database_operation
from ..utils.local_time import (
    ensure_local_datetime,
    format_local_date,
    format_local_datetime,
    now_local_datetime_text,
)
from .statistics_queries import (
    OUTCOME_COUNTS_SQL,
    REQUEST_TPS_REASON_SQL,
    REQUEST_TPS_SQL,
    SUCCESS_RATE_SQL,
    overview,
    upstream_rates,
    usage_outcomes,
)

_UPDATE_OBSERVATION = """
    UPDATE request_logs SET
        outcome = :outcome, http_status = :http_status, error_type = :error_type, error_message = :error_message,
        is_stream = :is_stream, duration_ms = :duration_ms, first_token_latency_ms = :first_token_latency_ms,
        tps = :tps, tps_unavailable_reason = :tps_unavailable_reason, upstream_attempts = :upstream_attempts
    WHERE id = :id
"""


def _normalize_error_message(value: Any) -> str | None:
    """实时记录和迁移导入共用长度限制，遮盖错误文本中常见的认证信息。"""
    if not isinstance(value, str):
        return None
    text = value[:4096].strip().encode("utf-8", errors="replace").decode("utf-8")
    text = re.sub(r"(?i)(://)[^/\s@]+@", r"\1[redacted]@", text)
    text = re.sub(r"(?i)\b(cookie|set-cookie):[^\r\n]+", r"\1: [redacted]", text)
    text = re.sub(r"""(?i)\b(bearer|basic)\s+[^\s,;"']+""", r"\1 [redacted]", text)
    text = re.sub(
        r"""(?i)(\b(?:api[ _-]?key|(?:access_|refresh_|id_)?token|password|(?:client_)?secret|authorization)|[?&]key)"""
        r"""["']?\s*[:=]\s*["']?(?:bearer |basic )?[^\s,;&"']+""",
        r"\1=[redacted]",
        text,
    )
    text = re.sub(r"\bsk-[\w*-]+", "[redacted]", text)
    return text[:997] + "..." if len(text) > 1000 else text or None


class LogRepository:
    """负责 request_logs 与 daily_request_stats 的数据访问。"""

    _STATISTICS_SORT_COLUMNS = {
        "ip_address": "COALESCE(d.ip_address, '')",
        "username": "COALESCE(u.username, '-')",
        "model_flow": "d.request_model || ' ' || COALESCE(NULLIF(d.target_model_id, ''), '')",
        "request_model": "d.request_model",
        "target_model_id": "NULLIF(d.target_model_id, '')",
        "response_model": "NULLIF(d.response_model, '')",
        "request_count": "COALESCE(SUM(d.request_count), 0)",
        "total_tokens": "COALESCE(SUM(d.total_tokens), 0)",
        "prompt_tokens": "COALESCE(SUM(d.prompt_tokens), 0)",
        "completion_tokens": "COALESCE(SUM(d.completion_tokens), 0)",
        "cache_read_input_tokens": "COALESCE(SUM(d.cache_read_input_tokens), 0)",
        "cache_creation_input_tokens": "COALESCE(SUM(d.cache_creation_input_tokens), 0)",
        "cache_hit_rate": "CASE WHEN SUM(d.cache_known_prompt_tokens) > 0 "
        "THEN SUM(d.cache_read_input_tokens) * 1.0 / SUM(d.cache_known_prompt_tokens) END",
    }

    _USER_USAGE_SORT_COLUMNS = {
        "username": "COALESCE(NULLIF(u.username, ''), d.ip_address, '-')",
        "request_count": "COALESCE(SUM(d.request_count), 0)",
        "total_tokens": "COALESCE(SUM(d.total_tokens), 0)",
        "prompt_tokens": "COALESCE(SUM(d.prompt_tokens), 0)",
        "completion_tokens": "COALESCE(SUM(d.completion_tokens), 0)",
        "cache_read_input_tokens": "COALESCE(SUM(d.cache_read_input_tokens), 0)",
        "cache_creation_input_tokens": "COALESCE(SUM(d.cache_creation_input_tokens), 0)",
        "cache_hit_rate": "CASE WHEN SUM(d.cache_known_prompt_tokens) > 0 "
        "THEN SUM(d.cache_read_input_tokens) * 1.0 / SUM(d.cache_known_prompt_tokens) END",
        "ip_count": "COUNT(DISTINCT d.ip_address)",
        "last_request_date": "MAX(d.stat_date)",
    }

    _API_KEY_USAGE_SORT_COLUMNS = {
        "success_rate": SUCCESS_RATE_SQL,
        "key_name": "COALESCE(NULLIF(k.name, ''), '已删除 KEY #' || l.api_key_id)",
        "key_preview": "COALESCE(NULLIF(k.key_prefix, '') || '...' || NULLIF(k.key_suffix, ''), '')",
        "status": "CASE WHEN k.id IS NULL THEN 2 WHEN k.enabled = 1 THEN 0 ELSE 1 END",
        "request_count": "COUNT(*)",
        "total_tokens": "COALESCE(SUM(l.total_tokens), 0)",
        "prompt_tokens": "COALESCE(SUM(l.prompt_tokens), 0)",
        "completion_tokens": "COALESCE(SUM(l.completion_tokens), 0)",
        "cache_read_input_tokens": "COALESCE(SUM(l.cache_read_input_tokens), 0)",
        "cache_creation_input_tokens": "COALESCE(SUM(l.cache_creation_input_tokens), 0)",
        "cache_hit_rate": "CASE WHEN SUM(CASE WHEN l.cache_usage_status = 'known' "
        "THEN l.prompt_tokens ELSE 0 END) > 0 THEN SUM(l.cache_read_input_tokens) * 1.0 / "
        "SUM(CASE WHEN l.cache_usage_status = 'known' THEN l.prompt_tokens ELSE 0 END) END",
    }

    _LOG_SORT_COLUMNS = {
        "ip_address": "COALESCE(l.ip_address, '')",
        "username": "COALESCE(u.username, '-')",
        "model_flow": "l.request_model || ' ' || COALESCE(l.target_model_id, '')",
        "request_model": "l.request_model",
        "target_model_id": "COALESCE(l.target_model_id, '')",
        "response_model": "COALESCE(l.response_model, '')",
        "total_tokens": "COALESCE(l.total_tokens, 0)",
        "prompt_tokens": "COALESCE(l.prompt_tokens, 0)",
        "completion_tokens": "COALESCE(l.completion_tokens, 0)",
        "cache_read_input_tokens": "COALESCE(l.cache_read_input_tokens, 0)",
        "cache_creation_input_tokens": "COALESCE(l.cache_creation_input_tokens, 0)",
        "cache_hit_rate": "CASE WHEN l.cache_usage_status = 'known' AND l.prompt_tokens > 0 "
        "THEN l.cache_read_input_tokens * 1.0 / l.prompt_tokens END",
        "outcome": "l.outcome",
        "first_token_latency_ms": "l.first_token_latency_ms",
        "tps": REQUEST_TPS_SQL,
        "duration_ms": "l.duration_ms",
        "start_time": "l.start_time",
        "end_time": "COALESCE(l.end_time, '')",
        "duration": "COALESCE(l.duration_ms / 1000.0, "
        "MAX(COALESCE((julianday(l.end_time) - julianday(l.start_time)) * 86400.0, 0), 0))",
    }

    def __init__(self, get_connection: ConnectionFactory):
        self._get_connection = get_connection
        self._ensure_table()

    @database_operation()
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
        with self._get_connection() as conn:
            conn.execute("BEGIN")
            return overview(
                conn,
                start_date,
                end_date,
                username,
                request_model,
                target_model_id=target_model_id,
                response_model=response_model,
                ip_address=ip_address,
                interval=interval,
            )

    @database_operation(write=True)
    def _ensure_table(self) -> None:
        """初始化日志相关数据表与索引。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS request_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    api_key_id INTEGER,
                    ip_address TEXT,
                    request_model TEXT NOT NULL,
                    target_model_id TEXT,
                    response_model TEXT,
                    total_tokens INTEGER,
                    prompt_tokens INTEGER DEFAULT 0,
                    completion_tokens INTEGER DEFAULT 0,
                    usage_status TEXT NOT NULL DEFAULT 'unknown',
                    cache_read_input_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_usage_status TEXT NOT NULL DEFAULT 'unknown',
                    auth_file_name TEXT,
                    auth_account_id TEXT,
                    estimated_cost_usd REAL,
                    start_time TEXT NOT NULL,
                    end_time TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            request_log_columns = {
                str(row["name"]).strip() for row in cursor.execute("PRAGMA table_info(request_logs)").fetchall()
            }
            if "api_key_id" not in request_log_columns:
                cursor.execute("ALTER TABLE request_logs ADD COLUMN api_key_id INTEGER")
            if "target_model_id" not in request_log_columns:
                cursor.execute("ALTER TABLE request_logs ADD COLUMN target_model_id TEXT")
            if "usage_status" not in request_log_columns:
                cursor.execute("ALTER TABLE request_logs ADD COLUMN usage_status TEXT NOT NULL DEFAULT 'unknown'")
                cursor.execute(
                    """
                    UPDATE request_logs
                    SET usage_status = 'known'
                    WHERE COALESCE(total_tokens, 0) > 0
                       OR COALESCE(prompt_tokens, 0) > 0
                       OR COALESCE(completion_tokens, 0) > 0
                    """
                )
            for column_name in ("cache_read_input_tokens", "cache_creation_input_tokens"):
                if column_name not in request_log_columns:
                    cursor.execute(f"ALTER TABLE request_logs ADD COLUMN {column_name} INTEGER NOT NULL DEFAULT 0")
            if "cache_usage_status" not in request_log_columns:
                cursor.execute("ALTER TABLE request_logs ADD COLUMN cache_usage_status TEXT NOT NULL DEFAULT 'unknown'")
            if "auth_file_name" not in request_log_columns:
                cursor.execute("ALTER TABLE request_logs ADD COLUMN auth_file_name TEXT")
            if "auth_account_id" not in request_log_columns:
                cursor.execute("ALTER TABLE request_logs ADD COLUMN auth_account_id TEXT")
            if "estimated_cost_usd" not in request_log_columns:
                cursor.execute("ALTER TABLE request_logs ADD COLUMN estimated_cost_usd REAL")
            for name, sql_type in {
                "outcome": "TEXT",
                "http_status": "INTEGER",
                "error_type": "TEXT",
                "error_message": "TEXT",
                "is_stream": "INTEGER",
                "duration_ms": "REAL",
                "first_token_latency_ms": "REAL",
                "tps": "REAL",
                "tps_unavailable_reason": "TEXT",
                "upstream_attempts": "TEXT",
            }.items():
                if name not in request_log_columns:
                    cursor.execute(f"ALTER TABLE request_logs ADD COLUMN {name} {sql_type}")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_start_time ON request_logs(start_time)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_ip_address ON request_logs(ip_address)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_request_logs_api_key ON request_logs(api_key_id)")
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_request_logs_auth_usage "
                "ON request_logs(auth_file_name, auth_account_id, start_time)"
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_request_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    stat_date TEXT NOT NULL,
                    ip_address TEXT,
                    request_model TEXT NOT NULL,
                    target_model_id TEXT NOT NULL DEFAULT '',
                    response_model TEXT NOT NULL DEFAULT '',
                    request_count INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    usage_status TEXT NOT NULL DEFAULT 'unknown',
                    cache_read_input_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_known_prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_usage_status TEXT NOT NULL DEFAULT 'unknown',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(stat_date, ip_address, request_model, target_model_id, response_model)
                )
                """
            )
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_daily_stats_date ON daily_request_stats(stat_date)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_daily_stats_ip ON daily_request_stats(ip_address)")
            daily_stat_columns = {
                str(row["name"]).strip() for row in cursor.execute("PRAGMA table_info(daily_request_stats)").fetchall()
            }
            if "target_model_id" not in daily_stat_columns:
                cursor.execute("ALTER TABLE daily_request_stats ADD COLUMN target_model_id TEXT NOT NULL DEFAULT ''")
                daily_stat_columns.add("target_model_id")
            if "usage_status" not in daily_stat_columns:
                cursor.execute(
                    "ALTER TABLE daily_request_stats ADD COLUMN usage_status TEXT NOT NULL DEFAULT 'unknown'"
                )
                cursor.execute(
                    """
                    UPDATE daily_request_stats
                    SET usage_status = 'known'
                    WHERE total_tokens > 0 OR prompt_tokens > 0 OR completion_tokens > 0
                    """
                )
            for column_name in (
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
                "cache_known_prompt_tokens",
            ):
                if column_name not in daily_stat_columns:
                    cursor.execute(
                        f"ALTER TABLE daily_request_stats ADD COLUMN {column_name} INTEGER NOT NULL DEFAULT 0"
                    )
            if "cache_usage_status" not in daily_stat_columns:
                cursor.execute(
                    "ALTER TABLE daily_request_stats ADD COLUMN cache_usage_status TEXT NOT NULL DEFAULT 'unknown'"
                )
            self._ensure_daily_stats_target_model_dimension(cursor)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_daily_stats_date ON daily_request_stats(stat_date)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_daily_stats_ip ON daily_request_stats(ip_address)")

    def _ensure_daily_stats_target_model_dimension(self, cursor: SQLiteCursor) -> None:
        """确保日聚合唯一维度包含映射目标模型。"""
        unique_columns: list[list[str]] = []
        for index_row in cursor.execute("PRAGMA index_list(daily_request_stats)").fetchall():
            if not int(index_row["unique"]):
                continue
            index_name = str(index_row["name"])
            quoted_index_name = self._quote_identifier(index_name)
            columns = [str(row["name"]) for row in cursor.execute(f"PRAGMA index_info({quoted_index_name})").fetchall()]
            unique_columns.append(columns)

        expected_columns = ["stat_date", "ip_address", "request_model", "target_model_id", "response_model"]
        if expected_columns in unique_columns:
            return

        self._rebuild_daily_request_stats_with_target_model(cursor)

    @staticmethod
    def _quote_identifier(value: str) -> str:
        escaped = value.replace('"', '""')
        return f'"{escaped}"'

    @staticmethod
    def _rebuild_daily_request_stats_with_target_model(cursor: SQLiteCursor) -> None:
        """重建日聚合表，保留旧统计并启用新的唯一维度。"""
        cursor.execute("ALTER TABLE daily_request_stats RENAME TO daily_request_stats_old")
        cursor.execute(
            """
            CREATE TABLE daily_request_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stat_date TEXT NOT NULL,
                ip_address TEXT,
                request_model TEXT NOT NULL,
                target_model_id TEXT NOT NULL DEFAULT '',
                response_model TEXT NOT NULL DEFAULT '',
                request_count INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                usage_status TEXT NOT NULL DEFAULT 'unknown',
                cache_read_input_tokens INTEGER NOT NULL DEFAULT 0,
                cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0,
                cache_known_prompt_tokens INTEGER NOT NULL DEFAULT 0,
                cache_usage_status TEXT NOT NULL DEFAULT 'unknown',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(stat_date, ip_address, request_model, target_model_id, response_model)
            )
            """
        )
        cursor.execute(
            """
            INSERT INTO daily_request_stats (
                id, stat_date, ip_address, request_model, target_model_id, response_model,
                request_count, total_tokens, prompt_tokens, completion_tokens, usage_status,
                cache_read_input_tokens, cache_creation_input_tokens, cache_known_prompt_tokens,
                cache_usage_status, created_at, updated_at
            )
            SELECT
                id, stat_date, ip_address, request_model, COALESCE(target_model_id, ''), response_model,
                request_count, total_tokens, prompt_tokens, completion_tokens, usage_status,
                cache_read_input_tokens, cache_creation_input_tokens, cache_known_prompt_tokens,
                cache_usage_status, created_at, updated_at
            FROM daily_request_stats_old
            """
        )
        cursor.execute("DROP TABLE daily_request_stats_old")

    @database_operation(write=True)
    def insert(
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
        start_time: object | None = None,
        end_time: object | None = None,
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
        """写入单条请求日志，并同步更新日聚合统计。"""
        start_time_value = ensure_local_datetime(start_time)
        end_time_value = ensure_local_datetime(end_time)
        now_text = now_local_datetime_text()
        safe_total_tokens = int(total_tokens or 0)
        safe_prompt_tokens = int(prompt_tokens or 0)
        safe_completion_tokens = int(completion_tokens or 0)
        safe_cache_read_tokens = max(int(cache_read_input_tokens or 0), 0)
        safe_cache_creation_tokens = max(int(cache_creation_input_tokens or 0), 0)
        safe_estimated_cost_usd = None
        if estimated_cost_usd is not None:
            safe_estimated_cost_usd = max(float(estimated_cost_usd), 0.0)
        inferred_usage_status = (
            "known" if any((safe_total_tokens, safe_prompt_tokens, safe_completion_tokens)) else "unknown"
        )
        safe_usage_status = self._normalize_usage_status(
            usage_status if usage_status is not None else inferred_usage_status
        )
        safe_cache_usage_status = self._normalize_cache_usage_status(cache_usage_status)
        cache_known_prompt_tokens = safe_prompt_tokens if safe_cache_usage_status == "known" else 0

        with self._get_connection() as conn:
            cursor = conn.cursor()
            target_model_key = target_model_id or ""
            response_model_key = response_model or ""
            cursor.execute(
                """
                INSERT INTO request_logs
                (api_key_id, ip_address, request_model, target_model_id, response_model, total_tokens,
                 prompt_tokens, completion_tokens, usage_status,
                 cache_read_input_tokens, cache_creation_input_tokens, cache_usage_status,
                 auth_file_name, auth_account_id, estimated_cost_usd,
                 start_time, end_time, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    api_key_id,
                    ip_address,
                    request_model,
                    target_model_id,
                    response_model,
                    safe_total_tokens,
                    safe_prompt_tokens,
                    safe_completion_tokens,
                    safe_usage_status,
                    safe_cache_read_tokens,
                    safe_cache_creation_tokens,
                    safe_cache_usage_status,
                    str(auth_file_name or "").strip() or None,
                    str(auth_account_id or "").strip() or None,
                    safe_estimated_cost_usd,
                    format_local_datetime(start_time_value),
                    format_local_datetime(end_time_value),
                    now_text,
                ),
            )
            log_id = cursor.lastrowid
            observation = self._normalize_observation(locals())
            cursor.execute(_UPDATE_OBSERVATION, {**observation, "id": log_id})
            stat_date = format_local_date(start_time_value)
            cursor.execute(
                """
                INSERT INTO daily_request_stats
                (
                    stat_date, ip_address, request_model, target_model_id, response_model,
                    request_count, total_tokens, prompt_tokens, completion_tokens, usage_status,
                    cache_read_input_tokens, cache_creation_input_tokens,
                    cache_known_prompt_tokens, cache_usage_status,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stat_date, ip_address, request_model, target_model_id, response_model)
                DO UPDATE SET
                    request_count = request_count + 1,
                    total_tokens = total_tokens + excluded.total_tokens,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    completion_tokens = completion_tokens + excluded.completion_tokens,
                    cache_read_input_tokens = cache_read_input_tokens + excluded.cache_read_input_tokens,
                    cache_creation_input_tokens = cache_creation_input_tokens + excluded.cache_creation_input_tokens,
                    cache_known_prompt_tokens = cache_known_prompt_tokens + excluded.cache_known_prompt_tokens,
                    usage_status = CASE
                        WHEN usage_status = 'unknown' AND excluded.usage_status = 'unknown' THEN 'unknown'
                        WHEN usage_status = 'known' AND excluded.usage_status = 'known' THEN 'known'
                        ELSE 'partial'
                    END,
                    cache_usage_status = CASE
                        WHEN cache_usage_status = 'unknown' AND excluded.cache_usage_status = 'unknown' THEN 'unknown'
                        WHEN cache_usage_status = 'known' AND excluded.cache_usage_status = 'known' THEN 'known'
                        ELSE 'partial'
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    stat_date,
                    ip_address,
                    request_model,
                    target_model_key,
                    response_model_key,
                    safe_total_tokens,
                    safe_prompt_tokens,
                    safe_completion_tokens,
                    safe_usage_status,
                    safe_cache_read_tokens,
                    safe_cache_creation_tokens,
                    cache_known_prompt_tokens,
                    safe_cache_usage_status,
                    now_text,
                    now_text,
                ),
            )
            if api_key_id is not None:
                cursor.execute(
                    """
                    UPDATE api_keys
                    SET
                        total_request_count = total_request_count + 1,
                        total_tokens = total_tokens + ?,
                        prompt_tokens = prompt_tokens + ?,
                        completion_tokens = completion_tokens + ?,
                        last_used_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        safe_total_tokens,
                        safe_prompt_tokens,
                        safe_completion_tokens,
                        now_text,
                        now_text,
                        int(api_key_id),
                    ),
                )
            return log_id

    @database_operation()
    def get_auth_file_usage(
        self,
        auth_file_name: str,
        auth_account_id: str,
        start_time: str,
        end_time: str | None = None,
    ) -> dict[str, Any]:
        """按认证文件、账号和时间窗口聚合请求量、Token 与已保存费用。"""
        conditions = [
            "auth_file_name = ?",
            "auth_account_id = ?",
            "start_time >= ?",
        ]
        params: list[Any] = [auth_file_name, auth_account_id, start_time]
        if end_time:
            conditions.append("start_time < ?")
            params.append(end_time)
        with self._get_connection() as conn:
            row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS request_count,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    SUM(CASE WHEN usage_status = 'known' THEN 1 ELSE 0 END) AS known_usage_count,
                    COUNT(estimated_cost_usd) AS known_cost_count,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd
                FROM request_logs
                WHERE {" AND ".join(conditions)}
                """,
                params,
            ).fetchone()
        request_count = int(row["request_count"] or 0)
        known_usage_count = int(row["known_usage_count"] or 0)
        known_cost_count = int(row["known_cost_count"] or 0)
        usage_status = "known"
        if request_count and known_usage_count == 0:
            usage_status = "unknown"
        elif known_usage_count < request_count:
            usage_status = "partial"
        cost_status = "known"
        if known_cost_count == 0 and request_count > 0:
            cost_status = "unknown"
        elif known_cost_count < request_count:
            cost_status = "partial"
        return {
            "request_count": request_count,
            "total_tokens": int(row["total_tokens"] or 0),
            "usage_status": usage_status,
            "estimated_cost_usd": (float(row["estimated_cost_usd"] or 0.0) if cost_status != "unknown" else None),
            "cost_status": cost_status,
        }

    @staticmethod
    def _normalize_filter_values(values: str | Sequence[str] | None) -> list[str]:
        if values is None:
            return []

        candidates = [values] if isinstance(values, str) else list(values)
        normalized: list[str] = []
        for value in candidates:
            text = str(value or "").strip()
            if text:
                normalized.append(text)
        return normalized

    @classmethod
    def _append_text_filter(
        cls,
        conditions: list[str],
        params: list[Any],
        column_name: str,
        values: str | Sequence[str] | None,
    ) -> None:
        normalized_values = cls._normalize_filter_values(values)
        if not normalized_values:
            return

        if len(normalized_values) == 1:
            conditions.append(f"{column_name} = ?")
            params.append(normalized_values[0])
            return

        placeholders = ", ".join("?" for _ in normalized_values)
        conditions.append(f"{column_name} IN ({placeholders})")
        params.extend(normalized_values)

    @staticmethod
    def _normalize_sort_direction(
        sort_direction: str | None,
        default_direction: str = "desc",
    ) -> str:
        """标准化排序方向，仅允许 asc/desc。"""
        normalized = str(sort_direction or default_direction).strip().lower()
        if normalized not in {"asc", "desc"}:
            normalized = default_direction
        return normalized.upper()

    @classmethod
    def _build_order_clause(
        cls,
        sort_columns: dict[str, str],
        sort_key: str | None,
        sort_direction: str | None,
        default_key: str,
        tie_breaker: str,
    ) -> str:
        """基于白名单字段构造 ORDER BY 子句。"""
        normalized_key = str(sort_key or default_key).strip()
        if normalized_key not in sort_columns:
            normalized_key = default_key

        direction = cls._normalize_sort_direction(sort_direction)
        return f"ORDER BY {sort_columns[normalized_key]} {direction}, {tie_breaker}"

    @database_operation()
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
        """按条件查询聚合统计。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()

            conditions = []
            params = []

            if start_date:
                conditions.append("d.stat_date >= ?")
                params.append(start_date)
            if end_date:
                conditions.append("d.stat_date <= ?")
                params.append(end_date)
            self._append_text_filter(conditions, params, "u.username", username)
            self._append_text_filter(conditions, params, "d.request_model", request_model)
            self._append_text_filter(conditions, params, "d.ip_address", ip_address)
            self._append_text_filter(conditions, params, "d.response_model", response_model)
            self._append_text_filter(conditions, params, "d.target_model_id", target_model_id)

            where_clause = " AND ".join(conditions) if conditions else "1=1"
            order_clause = self._build_order_clause(
                self._STATISTICS_SORT_COLUMNS,
                sort_key,
                sort_direction,
                "total_tokens",
                "COALESCE(d.ip_address, '') ASC, d.request_model ASC, "
                "NULLIF(d.target_model_id, '') ASC, NULLIF(d.response_model, '') ASC",
            )
            query = f"""
                SELECT
                    d.ip_address,
                    COALESCE(u.username, '-') as username,
                    d.request_model,
                    NULLIF(d.target_model_id, '') as target_model_id,
                    NULLIF(d.response_model, '') as response_model,
                    COALESCE(SUM(d.request_count), 0) as request_count,
                    COALESCE(SUM(d.total_tokens), 0) as total_tokens,
                    COALESCE(SUM(d.prompt_tokens), 0) as prompt_tokens,
                    COALESCE(SUM(d.completion_tokens), 0) as completion_tokens,
                    COALESCE(SUM(d.cache_read_input_tokens), 0) as cache_read_input_tokens,
                    COALESCE(SUM(d.cache_creation_input_tokens), 0) as cache_creation_input_tokens,
                    COALESCE(SUM(d.cache_known_prompt_tokens), 0) as cache_known_prompt_tokens,
                    CASE
                        WHEN SUM(d.cache_known_prompt_tokens) > 0
                        THEN SUM(d.cache_read_input_tokens) * 1.0 / SUM(d.cache_known_prompt_tokens)
                        ELSE NULL
                    END as cache_hit_rate,
                    CASE
                        WHEN SUM(CASE WHEN d.usage_status = 'unknown' THEN 1 ELSE 0 END) = COUNT(*) THEN 'unknown'
                        WHEN SUM(CASE WHEN d.usage_status = 'unknown' THEN 1 ELSE 0 END) > 0 THEN 'partial'
                        WHEN MIN(d.usage_status) = 'known' AND MAX(d.usage_status) = 'known' THEN 'known'
                        ELSE 'partial'
                    END as usage_status,
                    CASE
                        WHEN SUM(CASE WHEN d.cache_usage_status = 'unknown' THEN 1 ELSE 0 END) = COUNT(*)
                            THEN 'unknown'
                        WHEN MIN(d.cache_usage_status) = 'known' AND MAX(d.cache_usage_status) = 'known'
                            THEN 'known'
                        ELSE 'partial'
                    END as cache_usage_status
                FROM daily_request_stats d
                LEFT JOIN users u ON d.ip_address = u.ip_address
                WHERE {where_clause}
                GROUP BY d.ip_address, u.username, d.request_model, d.target_model_id, d.response_model
                {order_clause}
            """
            cursor.execute(query, params)
            return usage_outcomes(
                conn,
                cursor.fetchall(),
                "stats",
                start_date,
                end_date,
                username,
                request_model,
                sort_key=sort_key,
                sort_direction=sort_direction,
                target_model_id=target_model_id,
                response_model=response_model,
                ip_address=ip_address,
            )

    @database_operation()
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
        """按用户名查询用量汇总。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()

            conditions = []
            params = []

            if start_date:
                conditions.append("d.stat_date >= ?")
                params.append(start_date)
            if end_date:
                conditions.append("d.stat_date <= ?")
                params.append(end_date)
            self._append_text_filter(conditions, params, "u.username", username)
            self._append_text_filter(conditions, params, "d.request_model", request_model)
            self._append_text_filter(conditions, params, "d.ip_address", ip_address)
            self._append_text_filter(conditions, params, "d.response_model", response_model)
            self._append_text_filter(conditions, params, "d.target_model_id", target_model_id)

            where_clause = " AND ".join(conditions) if conditions else "1=1"
            order_clause = self._build_order_clause(
                self._USER_USAGE_SORT_COLUMNS,
                sort_key,
                sort_direction,
                "total_tokens",
                "COALESCE(NULLIF(u.username, ''), d.ip_address, '-') ASC",
            )
            query = f"""
                SELECT
                    COALESCE(NULLIF(u.username, ''), d.ip_address, '-') as username,
                    COALESCE(SUM(d.request_count), 0) as request_count,
                    COALESCE(SUM(d.total_tokens), 0) as total_tokens,
                    COALESCE(SUM(d.prompt_tokens), 0) as prompt_tokens,
                    COALESCE(SUM(d.completion_tokens), 0) as completion_tokens,
                    COALESCE(SUM(d.cache_read_input_tokens), 0) as cache_read_input_tokens,
                    COALESCE(SUM(d.cache_creation_input_tokens), 0) as cache_creation_input_tokens,
                    COALESCE(SUM(d.cache_known_prompt_tokens), 0) as cache_known_prompt_tokens,
                    CASE
                        WHEN SUM(d.cache_known_prompt_tokens) > 0
                        THEN SUM(d.cache_read_input_tokens) * 1.0 / SUM(d.cache_known_prompt_tokens)
                        ELSE NULL
                    END as cache_hit_rate,
                    CASE
                        WHEN SUM(CASE WHEN d.usage_status = 'unknown' THEN 1 ELSE 0 END) = COUNT(*) THEN 'unknown'
                        WHEN SUM(CASE WHEN d.usage_status = 'unknown' THEN 1 ELSE 0 END) > 0 THEN 'partial'
                        WHEN MIN(d.usage_status) = 'known' AND MAX(d.usage_status) = 'known' THEN 'known'
                        ELSE 'partial'
                    END as usage_status,
                    CASE
                        WHEN SUM(CASE WHEN d.cache_usage_status = 'unknown' THEN 1 ELSE 0 END) = COUNT(*)
                            THEN 'unknown'
                        WHEN MIN(d.cache_usage_status) = 'known' AND MAX(d.cache_usage_status) = 'known'
                            THEN 'known'
                        ELSE 'partial'
                    END as cache_usage_status,
                    COUNT(DISTINCT d.ip_address) as ip_count,
                    MAX(d.stat_date) as last_request_date
                FROM daily_request_stats d
                LEFT JOIN users u ON d.ip_address = u.ip_address
                WHERE {where_clause}
                GROUP BY COALESCE(NULLIF(u.username, ''), d.ip_address, '-')
                {order_clause}
            """
            cursor.execute(query, params)
            return usage_outcomes(
                conn,
                cursor.fetchall(),
                "user_usage",
                start_date,
                end_date,
                username,
                request_model,
                sort_key=sort_key,
                sort_direction=sort_direction,
                target_model_id=target_model_id,
                response_model=response_model,
                ip_address=ip_address,
            )

    @database_operation()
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
        """按 API Key 查询指定时间范围内的用量汇总。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            conditions = ["l.api_key_id IS NOT NULL"]
            params: list[Any] = []

            if start_date:
                conditions.append("l.start_time >= ?")
                params.append(f"{start_date} 00:00:00.000000")
            if end_date:
                conditions.append('l.start_time < DATE(?, "+1 day")')
                params.append(end_date)
            self._append_text_filter(conditions, params, "u.username", username)
            self._append_text_filter(conditions, params, "l.request_model", request_model)
            self._append_text_filter(conditions, params, "l.ip_address", ip_address)
            self._append_text_filter(conditions, params, "l.response_model", response_model)
            self._append_text_filter(conditions, params, "l.target_model_id", target_model_id)

            where_clause = " AND ".join(conditions)
            order_clause = self._build_order_clause(
                self._API_KEY_USAGE_SORT_COLUMNS,
                sort_key,
                sort_direction,
                "total_tokens",
                "l.api_key_id ASC",
            )
            query = f"""
                SELECT
                    l.api_key_id,
                    {OUTCOME_COUNTS_SQL},
                    {SUCCESS_RATE_SQL} AS success_rate,
                    COALESCE(NULLIF(k.name, ''), '已删除 KEY #' || l.api_key_id) as key_name,
                    CASE
                        WHEN NULLIF(k.key_prefix, '') IS NOT NULL AND NULLIF(k.key_suffix, '') IS NOT NULL
                        THEN k.key_prefix || '...' || k.key_suffix
                        ELSE '-'
                    END as key_preview,
                    CASE
                        WHEN k.id IS NULL THEN 'deleted'
                        WHEN k.enabled = 1 THEN 'enabled'
                        ELSE 'disabled'
                    END as status,
                    COUNT(*) as request_count,
                    COALESCE(SUM(l.total_tokens), 0) as total_tokens,
                    COALESCE(SUM(l.prompt_tokens), 0) as prompt_tokens,
                    COALESCE(SUM(l.completion_tokens), 0) as completion_tokens,
                    COALESCE(SUM(l.cache_read_input_tokens), 0) as cache_read_input_tokens,
                    COALESCE(SUM(l.cache_creation_input_tokens), 0) as cache_creation_input_tokens,
                    COALESCE(SUM(
                        CASE WHEN l.cache_usage_status = 'known' THEN l.prompt_tokens ELSE 0 END
                    ), 0) as cache_known_prompt_tokens,
                    CASE
                        WHEN SUM(CASE WHEN l.cache_usage_status = 'known' THEN l.prompt_tokens ELSE 0 END) > 0
                        THEN SUM(l.cache_read_input_tokens) * 1.0
                            / SUM(CASE WHEN l.cache_usage_status = 'known' THEN l.prompt_tokens ELSE 0 END)
                        ELSE NULL
                    END as cache_hit_rate,
                    CASE
                        WHEN SUM(CASE WHEN l.usage_status = 'unknown' THEN 1 ELSE 0 END) = COUNT(*) THEN 'unknown'
                        WHEN SUM(CASE WHEN l.usage_status = 'unknown' THEN 1 ELSE 0 END) > 0 THEN 'partial'
                        WHEN MIN(l.usage_status) = 'known' AND MAX(l.usage_status) = 'known' THEN 'known'
                        ELSE 'partial'
                    END as usage_status,
                    CASE
                        WHEN SUM(CASE WHEN l.cache_usage_status = 'unknown' THEN 1 ELSE 0 END) = COUNT(*)
                            THEN 'unknown'
                        WHEN MIN(l.cache_usage_status) = 'known' AND MAX(l.cache_usage_status) = 'known'
                            THEN 'known'
                        ELSE 'partial'
                    END as cache_usage_status
                FROM request_logs l
                LEFT JOIN api_keys k ON l.api_key_id = k.id
                LEFT JOIN users u ON l.ip_address = u.ip_address
                WHERE {where_clause}
                GROUP BY l.api_key_id, k.id, k.name, k.key_prefix, k.key_suffix, k.enabled
                {order_clause}
            """
            cursor.execute(query, params)
            return upstream_rates(
                conn,
                cursor.fetchall(),
                "api_key_usage",
                start_date,
                end_date,
                username,
                request_model,
                sort_key=sort_key,
                sort_direction=sort_direction,
                target_model_id=target_model_id,
                response_model=response_model,
                ip_address=ip_address,
            )

    @database_operation()
    def get_logs(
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
        """按条件分页查询原始请求日志。"""
        offset = (page - 1) * page_size

        with self._get_connection() as conn:
            conn.execute("BEGIN")
            cursor = conn.cursor()
            conditions = []
            params = []

            if start_date:
                conditions.append("l.start_time >= ?")
                params.append(f"{start_date} 00:00:00.000000")
            if end_date:
                conditions.append('l.start_time < DATE(?, "+1 day")')
                params.append(end_date)
            self._append_text_filter(conditions, params, "u.username", username)
            self._append_text_filter(conditions, params, "l.request_model", request_model)
            self._append_text_filter(conditions, params, "l.ip_address", ip_address)
            self._append_text_filter(conditions, params, "l.response_model", response_model)
            self._append_text_filter(conditions, params, "l.target_model_id", target_model_id)

            where_clause = " AND ".join(conditions) if conditions else "1=1"

            count_query = (
                "SELECT COUNT(*) as total FROM request_logs l "
                "LEFT JOIN users u ON l.ip_address = u.ip_address "
                f"WHERE {where_clause}"
            )
            cursor.execute(count_query, params)
            total = cursor.fetchone()["total"]

            order_clause = self._build_order_clause(
                self._LOG_SORT_COLUMNS,
                sort_key,
                sort_direction,
                "start_time",
                "l.id DESC",
            )
            data_query = f"""
                SELECT l.id, l.ip_address, COALESCE(u.username, '-') as username,
                       l.request_model, l.target_model_id, l.response_model,
                       l.total_tokens, l.prompt_tokens, l.completion_tokens, l.usage_status,
                       l.cache_read_input_tokens, l.cache_creation_input_tokens, l.cache_usage_status,
                       l.auth_file_name, l.auth_account_id, l.estimated_cost_usd,
                       l.outcome, l.http_status, l.error_type, l.error_message, l.is_stream, l.duration_ms, l.first_token_latency_ms, {REQUEST_TPS_SQL} AS tps, {REQUEST_TPS_REASON_SQL} AS tps_unavailable_reason, l.upstream_attempts,
                       CASE WHEN l.cache_usage_status = 'known' THEN l.prompt_tokens ELSE 0 END
                           as cache_known_prompt_tokens,
                       CASE
                           WHEN l.cache_usage_status = 'known' AND l.prompt_tokens > 0
                           THEN l.cache_read_input_tokens * 1.0 / l.prompt_tokens
                           ELSE NULL
                       END as cache_hit_rate,
                       l.start_time, l.end_time, l.created_at
                FROM request_logs l
                LEFT JOIN users u ON l.ip_address = u.ip_address
                WHERE {where_clause}
                {order_clause}
                LIMIT ? OFFSET ?
            """
            cursor.execute(data_query, params + [page_size, offset])
            logs = cursor.fetchall()

            return {
                "total": total,
                "page": page,
                "page_size": page_size,
                "total_pages": (total + page_size - 1) // page_size,
                "logs": [dict(log) for log in logs],
            }

    @database_operation()
    def get_all_logs(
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
    ) -> list[SQLiteRow]:
        """按条件查询完整请求日志列表。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            conditions = []
            params = []

            if start_date:
                conditions.append("l.start_time >= ?")
                params.append(f"{start_date} 00:00:00.000000")
            if end_date:
                conditions.append('l.start_time < DATE(?, "+1 day")')
                params.append(end_date)
            self._append_text_filter(conditions, params, "u.username", username)
            self._append_text_filter(conditions, params, "l.request_model", request_model)
            self._append_text_filter(conditions, params, "l.ip_address", ip_address)
            self._append_text_filter(conditions, params, "l.response_model", response_model)
            self._append_text_filter(conditions, params, "l.target_model_id", target_model_id)

            where_clause = " AND ".join(conditions) if conditions else "1=1"
            order_clause = self._build_order_clause(
                self._LOG_SORT_COLUMNS,
                sort_key,
                sort_direction,
                "start_time",
                "l.id DESC",
            )
            query = f"""
                SELECT l.id, l.ip_address, COALESCE(u.username, '-') as username,
                       l.request_model, l.target_model_id, l.response_model,
                       l.total_tokens, l.prompt_tokens, l.completion_tokens, l.usage_status,
                       l.cache_read_input_tokens, l.cache_creation_input_tokens, l.cache_usage_status,
                       l.auth_file_name, l.auth_account_id, l.estimated_cost_usd,
                       l.outcome, l.http_status, l.error_type, l.error_message, l.is_stream, l.duration_ms, l.first_token_latency_ms, {REQUEST_TPS_SQL} AS tps, {REQUEST_TPS_REASON_SQL} AS tps_unavailable_reason, l.upstream_attempts,
                       CASE WHEN l.cache_usage_status = 'known' THEN l.prompt_tokens ELSE 0 END
                           as cache_known_prompt_tokens,
                       CASE
                           WHEN l.cache_usage_status = 'known' AND l.prompt_tokens > 0
                           THEN l.cache_read_input_tokens * 1.0 / l.prompt_tokens
                           ELSE NULL
                       END as cache_hit_rate,
                       l.start_time, l.end_time, l.created_at
                FROM request_logs l
                LEFT JOIN users u ON l.ip_address = u.ip_address
                WHERE {where_clause}
                {order_clause}
            """
            cursor.execute(query, params)
            return cursor.fetchall()

    @database_operation()
    def export_statistics_package(self, **filters: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """明细和日汇总共享同一 WAL 读快照，导出期间允许其他连接写入。"""
        with self._get_connection() as conn:
            conn.execute("BEGIN")
            cursor = conn.cursor()
            return self._export_request_logs(cursor, **filters), self._export_daily_stats(cursor, **filters)

    @database_operation()
    def export_request_logs(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        username: str | Sequence[str] | None = None,
        request_model: str | Sequence[str] | None = None,
        response_model: str | Sequence[str] | None = None,
        ip_address: str | Sequence[str] | None = None,
        target_model_id: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """按条件导出请求明细原始行。"""
        with self._get_connection() as conn:
            return self._export_request_logs(
                conn.cursor(),
                start_date,
                end_date,
                username,
                request_model,
                response_model,
                ip_address,
                target_model_id,
            )

    def _export_request_logs(
        self,
        cursor: SQLiteCursor,
        start_date: str | None = None,
        end_date: str | None = None,
        username: str | Sequence[str] | None = None,
        request_model: str | Sequence[str] | None = None,
        response_model: str | Sequence[str] | None = None,
        ip_address: str | Sequence[str] | None = None,
        target_model_id: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """按条件导出请求明细原始行。"""
        conditions = []
        params: list[Any] = []

        if start_date:
            conditions.append("l.start_time >= ?")
            params.append(f"{start_date} 00:00:00.000000")
        if end_date:
            conditions.append('l.start_time < DATE(?, "+1 day")')
            params.append(end_date)
        self._append_text_filter(conditions, params, "u.username", username)
        self._append_text_filter(conditions, params, "l.request_model", request_model)
        self._append_text_filter(conditions, params, "l.ip_address", ip_address)
        self._append_text_filter(conditions, params, "l.response_model", response_model)
        self._append_text_filter(conditions, params, "l.target_model_id", target_model_id)

        where_clause = " AND ".join(conditions) if conditions else "1=1"
        cursor.execute(
            f"""
            SELECT
                l.id,
                l.api_key_id,
                l.ip_address,
                l.request_model,
                l.target_model_id,
                l.response_model,
                l.total_tokens,
                l.prompt_tokens,
                l.completion_tokens,
                l.usage_status,
                l.cache_read_input_tokens,
                l.cache_creation_input_tokens,
                l.cache_usage_status,
                l.auth_file_name,
                l.auth_account_id,
                l.estimated_cost_usd,
                l.outcome, l.http_status, l.error_type, l.error_message, l.is_stream, l.duration_ms, l.first_token_latency_ms, {REQUEST_TPS_SQL} AS tps, {REQUEST_TPS_REASON_SQL} AS tps_unavailable_reason, l.upstream_attempts,
                l.start_time,
                l.end_time,
                l.created_at
            FROM request_logs l
            LEFT JOIN users u ON l.ip_address = u.ip_address
            WHERE {where_clause}
            ORDER BY l.start_time ASC, l.id ASC
            """,
            params,
        )
        return [dict(row) for row in cursor]

    @database_operation()
    def export_daily_stats(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        username: str | Sequence[str] | None = None,
        request_model: str | Sequence[str] | None = None,
        ip_address: str | Sequence[str] | None = None,
        response_model: str | Sequence[str] | None = None,
        target_model_id: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """按条件导出日聚合统计原始行。"""
        with self._get_connection() as conn:
            return self._export_daily_stats(
                conn.cursor(),
                start_date,
                end_date,
                username,
                request_model,
                ip_address,
                response_model,
                target_model_id,
            )

    def _export_daily_stats(
        self,
        cursor: SQLiteCursor,
        start_date: str | None = None,
        end_date: str | None = None,
        username: str | Sequence[str] | None = None,
        request_model: str | Sequence[str] | None = None,
        ip_address: str | Sequence[str] | None = None,
        response_model: str | Sequence[str] | None = None,
        target_model_id: str | Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """按条件导出日聚合统计原始行。"""
        conditions = []
        params: list[Any] = []

        if start_date:
            conditions.append("d.stat_date >= ?")
            params.append(start_date)
        if end_date:
            conditions.append("d.stat_date <= ?")
            params.append(end_date)
        self._append_text_filter(conditions, params, "u.username", username)
        self._append_text_filter(conditions, params, "d.request_model", request_model)
        self._append_text_filter(conditions, params, "d.response_model", response_model)
        self._append_text_filter(conditions, params, "d.target_model_id", target_model_id)
        self._append_text_filter(conditions, params, "d.ip_address", ip_address)

        where_clause = " AND ".join(conditions) if conditions else "1=1"
        cursor.execute(
            f"""
            SELECT
                d.stat_date,
                d.ip_address,
                d.request_model,
                d.target_model_id,
                d.response_model,
                d.request_count,
                d.total_tokens,
                d.prompt_tokens,
                d.completion_tokens,
                d.usage_status,
                d.cache_read_input_tokens,
                d.cache_creation_input_tokens,
                d.cache_known_prompt_tokens,
                d.cache_usage_status
            FROM daily_request_stats d
            LEFT JOIN users u ON d.ip_address = u.ip_address
            WHERE {where_clause}
            ORDER BY d.stat_date ASC, COALESCE(d.ip_address, '') ASC,
                d.request_model ASC, d.target_model_id ASC, d.response_model ASC
            """,
            params,
        )
        return [dict(row) for row in cursor]

    @database_operation(write=True)
    def import_statistics_package(
        self, request_logs: list[dict[str, Any]], daily_stats: list[dict[str, Any]]
    ) -> tuple[dict[str, int], dict[str, int]]:
        """同一写事务逐行校验与导入，任一明细或日汇总失败时整包回滚。"""
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            return self._import_request_logs(cursor, request_logs), self._import_daily_stats(cursor, daily_stats)

    def import_daily_stats(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        """单独导入日聚合统计。"""
        return self.import_statistics_package([], rows)[1]

    def _import_daily_stats(self, cursor: SQLiteCursor, rows: list[dict[str, Any]]) -> dict[str, int]:
        """按日聚合维度累加。"""
        now_text = now_local_datetime_text()
        inserted_count = 0
        updated_count = 0
        for raw in rows:
            row = self._normalize_daily_stat_row(raw)
            if self._daily_stat_exists(cursor, row):
                updated_count += 1
                self._update_daily_stat(cursor, row, now_text)
                continue
            else:
                inserted_count += 1

            cursor.execute(
                """
                INSERT INTO daily_request_stats
                (
                    stat_date, ip_address, request_model, target_model_id, response_model,
                    request_count, total_tokens, prompt_tokens, completion_tokens, usage_status,
                    cache_read_input_tokens, cache_creation_input_tokens,
                    cache_known_prompt_tokens, cache_usage_status,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stat_date, ip_address, request_model, target_model_id, response_model)
                DO UPDATE SET
                    request_count = request_count + excluded.request_count,
                    total_tokens = total_tokens + excluded.total_tokens,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    completion_tokens = completion_tokens + excluded.completion_tokens,
                    cache_read_input_tokens = cache_read_input_tokens + excluded.cache_read_input_tokens,
                    cache_creation_input_tokens = cache_creation_input_tokens + excluded.cache_creation_input_tokens,
                    cache_known_prompt_tokens = cache_known_prompt_tokens + excluded.cache_known_prompt_tokens,
                    usage_status = CASE
                        WHEN usage_status = 'unknown' AND excluded.usage_status = 'unknown' THEN 'unknown'
                        WHEN usage_status = 'known' AND excluded.usage_status = 'known' THEN 'known'
                        ELSE 'partial'
                    END,
                    cache_usage_status = CASE
                        WHEN cache_usage_status = 'unknown' AND excluded.cache_usage_status = 'unknown'
                            THEN 'unknown'
                        WHEN cache_usage_status = 'known' AND excluded.cache_usage_status = 'known'
                            THEN 'known'
                        ELSE 'partial'
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    row["stat_date"],
                    row["ip_address"],
                    row["request_model"],
                    row["target_model_id"],
                    row["response_model"],
                    row["request_count"],
                    row["total_tokens"],
                    row["prompt_tokens"],
                    row["completion_tokens"],
                    row["usage_status"],
                    row["cache_read_input_tokens"],
                    row["cache_creation_input_tokens"],
                    row["cache_known_prompt_tokens"],
                    row["cache_usage_status"],
                    now_text,
                    now_text,
                ),
            )

        return {
            "count": len(rows),
            "inserted_count": inserted_count,
            "updated_count": updated_count,
            "merged_count": updated_count,
        }

    def import_request_logs(self, rows: list[dict[str, Any]]) -> dict[str, int]:
        """单独导入请求明细。"""
        return self.import_statistics_package(rows, [])[0]

    def _import_request_logs(self, cursor: SQLiteCursor, rows: list[dict[str, Any]]) -> dict[str, int]:
        """按请求业务字段去重。"""
        now_text = now_local_datetime_text()
        inserted_count = 0
        skipped_count = 0
        for raw in rows:
            row = self._normalize_request_log_row(raw, default_created_at=now_text)
            if self._request_log_exists(cursor, row):
                skipped_count += 1
                continue

            cursor.execute(
                """
                INSERT INTO request_logs
                (
                    api_key_id, ip_address, request_model, target_model_id, response_model, total_tokens,
                    prompt_tokens, completion_tokens, usage_status,
                    cache_read_input_tokens, cache_creation_input_tokens, cache_usage_status,
                    auth_file_name, auth_account_id, estimated_cost_usd,
                    start_time, end_time, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["api_key_id"],
                    row["ip_address"],
                    row["request_model"],
                    row["target_model_id"],
                    row["response_model"],
                    row["total_tokens"],
                    row["prompt_tokens"],
                    row["completion_tokens"],
                    row["usage_status"],
                    row["cache_read_input_tokens"],
                    row["cache_creation_input_tokens"],
                    row["cache_usage_status"],
                    row["auth_file_name"],
                    row["auth_account_id"],
                    row["estimated_cost_usd"],
                    row["start_time"],
                    row["end_time"],
                    row["created_at"],
                ),
            )
            cursor.execute(_UPDATE_OBSERVATION, {**row, "id": cursor.lastrowid})
            inserted_count += 1

        return {
            "count": len(rows),
            "inserted_count": inserted_count,
            "skipped_count": skipped_count,
            "duplicate_count": skipped_count,
        }

    @database_operation()
    def get_filter_options(self) -> dict[str, list[str]]:
        """提供请求明细与历史日聚合中的筛选候选。"""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                WITH sources AS (
                    SELECT ip_address, request_model, target_model_id, response_model FROM request_logs
                    UNION
                    SELECT ip_address, request_model, target_model_id, response_model FROM daily_request_stats
                )
                SELECT s.*, u.username FROM sources s
                LEFT JOIN users u ON u.ip_address = s.ip_address
                """
            ).fetchall()
        return {
            key: sorted({row[column] for row in rows if row[column] and row[column].strip()})
            for key, column in (
                ("users", "username"),
                ("models", "request_model"),
                ("target_models", "target_model_id"),
                ("response_models", "response_model"),
                ("ip_addresses", "ip_address"),
            )
        }

    @database_operation()
    def get_unique_request_models(self) -> list[str]:
        """查询有日志记录的请求模型列表。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT DISTINCT request_model
                FROM request_logs
                WHERE request_model IS NOT NULL AND request_model != ''
                ORDER BY request_model
                """
            )
            return [row["request_model"] for row in cursor.fetchall()]

    @database_operation()
    def get_unique_usernames(self) -> list[str]:
        """查询有日志记录的用户名列表。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT DISTINCT u.username
                FROM users u
                INNER JOIN request_logs l ON l.ip_address = u.ip_address
                ORDER BY u.username
                """
            )
            return [row["username"] for row in cursor.fetchall()]

    @staticmethod
    def _normalize_stat_date(value: Any) -> str:
        text = str(value or "").strip()
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError("daily stat stat_date must use YYYY-MM-DD") from exc
        return text

    @staticmethod
    def _normalize_stat_text(value: Any, *, field_name: str, required: bool) -> str | None:
        if value is None:
            if required:
                raise ValueError(f"daily stat {field_name} is required")
            return None
        text = str(value).strip()
        if not text and required:
            raise ValueError(f"daily stat {field_name} is required")
        return text or None

    @staticmethod
    def _normalize_stat_int(value: Any, *, field_name: str) -> int:
        try:
            parsed = int(value or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"daily stat {field_name} must be an integer") from exc
        if parsed < 0:
            raise ValueError(f"daily stat {field_name} must be greater than or equal to 0")
        return parsed

    @classmethod
    def _normalize_daily_stat_row(cls, row: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(row, dict):
            raise ValueError("Each daily stat row must be an object")
        response_model = cls._normalize_stat_text(
            row.get("response_model"), field_name="response_model", required=False
        )
        total_tokens = cls._normalize_stat_int(row.get("total_tokens"), field_name="total_tokens")
        prompt_tokens = cls._normalize_stat_int(row.get("prompt_tokens"), field_name="prompt_tokens")
        completion_tokens = cls._normalize_stat_int(row.get("completion_tokens"), field_name="completion_tokens")
        cache_read_tokens = cls._normalize_stat_int(
            row.get("cache_read_input_tokens"), field_name="cache_read_input_tokens"
        )
        cache_creation_tokens = cls._normalize_stat_int(
            row.get("cache_creation_input_tokens"), field_name="cache_creation_input_tokens"
        )
        cache_usage_status = cls._normalize_cache_usage_status(row.get("cache_usage_status"))
        cache_known_prompt_tokens = cls._normalize_stat_int(
            row.get("cache_known_prompt_tokens"), field_name="cache_known_prompt_tokens"
        )
        if "cache_known_prompt_tokens" not in row and cache_usage_status == "known":
            cache_known_prompt_tokens = prompt_tokens
        return {
            "stat_date": cls._normalize_stat_date(row.get("stat_date")),
            "ip_address": cls._normalize_stat_text(row.get("ip_address"), field_name="ip_address", required=False),
            "request_model": cls._normalize_stat_text(
                row.get("request_model"), field_name="request_model", required=True
            ),
            "target_model_id": cls._normalize_stat_text(
                row.get("target_model_id"), field_name="target_model_id", required=False
            )
            or "",
            "response_model": response_model or "",
            "request_count": cls._normalize_stat_int(row.get("request_count"), field_name="request_count"),
            "total_tokens": total_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "usage_status": cls._normalize_import_usage_status(
                row.get("usage_status"), total_tokens, prompt_tokens, completion_tokens
            ),
            "cache_read_input_tokens": cache_read_tokens,
            "cache_creation_input_tokens": cache_creation_tokens,
            "cache_known_prompt_tokens": cache_known_prompt_tokens,
            "cache_usage_status": cache_usage_status,
        }

    @classmethod
    def _normalize_request_log_row(cls, row: dict[str, Any], *, default_created_at: str) -> dict[str, Any]:
        if not isinstance(row, dict):
            raise ValueError("Each request log row must be an object")
        total_tokens = cls._normalize_optional_stat_int(row.get("total_tokens"), field_name="total_tokens")
        prompt_tokens = cls._normalize_optional_stat_int(row.get("prompt_tokens"), field_name="prompt_tokens")
        completion_tokens = cls._normalize_optional_stat_int(
            row.get("completion_tokens"), field_name="completion_tokens"
        )
        cache_read_tokens = cls._normalize_stat_int(
            row.get("cache_read_input_tokens"), field_name="cache_read_input_tokens"
        )
        cache_creation_tokens = cls._normalize_stat_int(
            row.get("cache_creation_input_tokens"), field_name="cache_creation_input_tokens"
        )
        return {
            **cls._normalize_observation(row),
            "api_key_id": cls._normalize_optional_positive_int(row.get("api_key_id"), field_name="api_key_id"),
            "ip_address": cls._normalize_stat_text(row.get("ip_address"), field_name="ip_address", required=False),
            "request_model": cls._normalize_stat_text(
                row.get("request_model"), field_name="request_model", required=True
            ),
            "target_model_id": cls._normalize_stat_text(
                row.get("target_model_id"), field_name="target_model_id", required=False
            ),
            "response_model": cls._normalize_stat_text(
                row.get("response_model"), field_name="response_model", required=False
            ),
            "total_tokens": total_tokens,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "usage_status": cls._normalize_import_usage_status(
                row.get("usage_status"), total_tokens, prompt_tokens, completion_tokens
            ),
            "cache_read_input_tokens": cache_read_tokens,
            "cache_creation_input_tokens": cache_creation_tokens,
            "cache_usage_status": cls._normalize_cache_usage_status(row.get("cache_usage_status")),
            "auth_file_name": cls._normalize_stat_text(
                row.get("auth_file_name"), field_name="auth_file_name", required=False
            ),
            "auth_account_id": cls._normalize_stat_text(
                row.get("auth_account_id"), field_name="auth_account_id", required=False
            ),
            "estimated_cost_usd": cls._normalize_optional_stat_float(
                row.get("estimated_cost_usd"), field_name="estimated_cost_usd"
            ),
            "start_time": cls._normalize_stat_text(row.get("start_time"), field_name="start_time", required=True),
            "end_time": cls._normalize_stat_text(row.get("end_time"), field_name="end_time", required=False),
            "created_at": cls._normalize_stat_text(row.get("created_at"), field_name="created_at", required=False)
            or default_created_at,
        }

    @classmethod
    def _normalize_observation(cls, row):
        """导入和实时写入共用观测字段校验，缺失值保持未知。"""
        outcome = row.get("outcome")
        if outcome not in (None, "success", "error", "cancelled"):
            raise ValueError("Invalid request outcome")
        status = cls._normalize_optional_positive_int(row.get("http_status"), field_name="http_status")
        if status is not None and not 100 <= status <= 599:
            raise ValueError("Invalid HTTP status")
        stream = row.get("is_stream")
        if stream is not None and (type(stream) not in (int, bool) or stream not in (0, 1)):
            raise ValueError("Invalid streaming flag")
        values = {
            "outcome": outcome,
            "http_status": status,
            "error_type": str(row.get("error_type") or "")[:120] or None,
            "error_message": _normalize_error_message(row.get("error_message")) if outcome == "error" else None,
            "is_stream": int(stream) if stream is not None else None,
        }
        for key in ("duration_ms", "first_token_latency_ms", "tps"):
            value = cls._normalize_optional_stat_float(row.get(key), field_name=key)
            if value is not None and not math.isfinite(value):
                raise ValueError("Request metrics must be finite")
            values[key] = value
        values["tps_unavailable_reason"] = (
            (str(row.get("tps_unavailable_reason") or "")[:120] or None) if values["tps"] is None else None
        )
        attempts = row.get("upstream_attempts")
        if isinstance(attempts, str):
            attempts = json.loads(attempts)
        if attempts is not None:
            if not isinstance(attempts, list) or len(attempts) > 10000:
                raise ValueError("Invalid upstream attempts")
            normalized = []
            for attempt in attempts:
                if not isinstance(attempt, dict) or attempt.get("outcome") not in {
                    "success",
                    "error",
                    "exception",
                    "cancelled",
                }:
                    raise ValueError("Invalid upstream attempt outcome")
                status = cls._normalize_optional_positive_int(attempt.get("http_status"), field_name="http_status")
                if status is not None and not 100 <= status <= 599:
                    raise ValueError("Invalid upstream attempt HTTP status")
                normalized.append(
                    {
                        "outcome": attempt["outcome"],
                        "http_status": status,
                        "target_model_id": cls._normalize_stat_text(
                            attempt.get("target_model_id"), field_name="target_model_id", required=False
                        ),
                        "response_model": cls._normalize_stat_text(
                            attempt.get("response_model"), field_name="response_model", required=False
                        ),
                    }
                )
                if images := normalize_image_calls(attempt.get("image_calls")):
                    normalized[-1]["image_calls"] = images
            attempts = json.dumps(normalized, ensure_ascii=False)
        values["upstream_attempts"] = attempts
        return values

    @classmethod
    def _normalize_optional_stat_int(cls, value: Any, *, field_name: str) -> int | None:
        if value is None or str(value).strip() == "":
            return None
        return cls._normalize_stat_int(value, field_name=field_name)

    @staticmethod
    def _normalize_optional_stat_float(value: Any, *, field_name: str) -> float | None:
        if value is None or str(value).strip() == "":
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"request log {field_name} must be a number") from exc
        if parsed < 0:
            raise ValueError(f"request log {field_name} must be greater than or equal to 0")
        return parsed

    @classmethod
    def _normalize_optional_positive_int(cls, value: Any, *, field_name: str) -> int | None:
        if value is None or str(value).strip() == "":
            return None
        return cls._normalize_positive_int(value, field_name=field_name)

    @staticmethod
    def _normalize_positive_int(value: Any, *, field_name: str) -> int:
        try:
            parsed = int(value or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"request log {field_name} must be an integer") from exc
        if parsed <= 0:
            raise ValueError(f"request log {field_name} must be greater than 0")
        return parsed

    @staticmethod
    def _normalize_usage_status(value: Any) -> str:
        normalized = str(value or "unknown").strip().lower()
        if normalized not in {"unknown", "partial", "known"}:
            return "unknown"
        return normalized

    @staticmethod
    def _normalize_cache_usage_status(value: Any) -> str:
        normalized = str(value or "unknown").strip().lower()
        if normalized not in {"unknown", "partial", "known"}:
            return "unknown"
        return normalized

    @classmethod
    def _normalize_import_usage_status(cls, value: Any, *token_values: int | None) -> str:
        if value is None or str(value).strip() == "":
            return "known" if any(int(token or 0) > 0 for token in token_values) else "unknown"
        return cls._normalize_usage_status(value)

    @staticmethod
    def _daily_stat_exists(cursor: SQLiteCursor, row: dict[str, Any]) -> bool:
        if row["ip_address"] is None:
            cursor.execute(
                """
                SELECT 1 FROM daily_request_stats
                WHERE stat_date = ? AND ip_address IS NULL AND request_model = ?
                  AND target_model_id = ? AND response_model = ?
                LIMIT 1
                """,
                (row["stat_date"], row["request_model"], row["target_model_id"], row["response_model"]),
            )
        else:
            cursor.execute(
                """
                SELECT 1 FROM daily_request_stats
                WHERE stat_date = ? AND ip_address = ? AND request_model = ?
                  AND target_model_id = ? AND response_model = ?
                LIMIT 1
                """,
                (
                    row["stat_date"],
                    row["ip_address"],
                    row["request_model"],
                    row["target_model_id"],
                    row["response_model"],
                ),
            )
        return cursor.fetchone() is not None

    @staticmethod
    def _request_log_exists(cursor: SQLiteCursor, row: dict[str, Any]) -> bool:
        cursor.execute(
            """
            SELECT 1 FROM request_logs
            WHERE ip_address IS ?
              AND request_model IS ?
              AND target_model_id IS ?
              AND response_model IS ?
              AND total_tokens IS ?
              AND prompt_tokens IS ?
              AND completion_tokens IS ?
              AND usage_status IS ?
              AND cache_read_input_tokens IS ?
              AND cache_creation_input_tokens IS ?
              AND cache_usage_status IS ?
              AND auth_file_name IS ?
              AND auth_account_id IS ?
              AND estimated_cost_usd IS ?
              AND start_time IS ?
              AND end_time IS ?
            LIMIT 1
            """,
            (
                row["ip_address"],
                row["request_model"],
                row["target_model_id"],
                row["response_model"],
                row["total_tokens"],
                row["prompt_tokens"],
                row["completion_tokens"],
                row["usage_status"],
                row["cache_read_input_tokens"],
                row["cache_creation_input_tokens"],
                row["cache_usage_status"],
                row["auth_file_name"],
                row["auth_account_id"],
                row["estimated_cost_usd"],
                row["start_time"],
                row["end_time"],
            ),
        )
        return cursor.fetchone() is not None

    @staticmethod
    def _update_daily_stat(cursor: SQLiteCursor, row: dict[str, Any], now_text: str) -> None:
        params: tuple[Any, ...]
        if row["ip_address"] is None:
            where_clause = (
                "stat_date = ? AND ip_address IS NULL AND request_model = ? "
                "AND target_model_id = ? AND response_model = ?"
            )
            params = (
                row["request_count"],
                row["total_tokens"],
                row["prompt_tokens"],
                row["completion_tokens"],
                row["cache_read_input_tokens"],
                row["cache_creation_input_tokens"],
                row["cache_known_prompt_tokens"],
                row["usage_status"],
                row["usage_status"],
                row["cache_usage_status"],
                row["cache_usage_status"],
                now_text,
                row["stat_date"],
                row["request_model"],
                row["target_model_id"],
                row["response_model"],
            )
        else:
            where_clause = (
                "stat_date = ? AND ip_address = ? AND request_model = ? AND target_model_id = ? AND response_model = ?"
            )
            params = (
                row["request_count"],
                row["total_tokens"],
                row["prompt_tokens"],
                row["completion_tokens"],
                row["cache_read_input_tokens"],
                row["cache_creation_input_tokens"],
                row["cache_known_prompt_tokens"],
                row["usage_status"],
                row["usage_status"],
                row["cache_usage_status"],
                row["cache_usage_status"],
                now_text,
                row["stat_date"],
                row["ip_address"],
                row["request_model"],
                row["target_model_id"],
                row["response_model"],
            )

        cursor.execute(
            f"""
            UPDATE daily_request_stats
            SET
                request_count = request_count + ?,
                total_tokens = total_tokens + ?,
                prompt_tokens = prompt_tokens + ?,
                completion_tokens = completion_tokens + ?,
                cache_read_input_tokens = cache_read_input_tokens + ?,
                cache_creation_input_tokens = cache_creation_input_tokens + ?,
                cache_known_prompt_tokens = cache_known_prompt_tokens + ?,
                usage_status = CASE
                    WHEN usage_status = 'unknown' AND ? = 'unknown' THEN 'unknown'
                    WHEN usage_status = 'known' AND ? = 'known' THEN 'known'
                    ELSE 'partial'
                END,
                cache_usage_status = CASE
                    WHEN cache_usage_status = 'unknown' AND ? = 'unknown' THEN 'unknown'
                    WHEN cache_usage_status = 'known' AND ? = 'known' THEN 'known'
                    ELSE 'partial'
                END,
                updated_at = ?
            WHERE {where_clause}
            """,
            params,
        )
