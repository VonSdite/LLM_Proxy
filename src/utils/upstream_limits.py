"""上游错误响应读取边界和协作重试退避。"""

import json
import math
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import gevent
import requests
from requests.structures import CaseInsensitiveDict

from ..external.stream_probe import BufferedUpstreamResponse

MAX_ERROR_BODY_BYTES = 1024 * 1024
ERROR_BODY_TIMEOUT_SECONDS = 5.0
MAX_RETRY_DELAY_SECONDS = 30.0


class _ErrorBodyTimeout(Exception):
    """只用于区分当前错误体读取截止时间与调用方的取消。"""


def buffer_error_response(response, timeout_seconds=ERROR_BODY_TIMEOUT_SECONDS):
    """限时、限量读取错误体；保留状态码与 Retry-After 并关闭上游连接。"""
    if response.status_code < 400:
        return response
    headers = CaseInsensitiveDict(getattr(response, "headers", {}) or {})
    body = bytearray()
    error_code = None
    try:
        with gevent.Timeout(min(float(timeout_seconds), ERROR_BODY_TIMEOUT_SECONDS), _ErrorBodyTimeout()):
            iterator = getattr(response, "iter_content", None)
            if callable(iterator):
                chunks = iterator(chunk_size=8192)
            else:
                chunks = (getattr(response, "content", b""),)
            for chunk in chunks:
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                if not chunk:
                    continue
                if len(body) + len(chunk) > MAX_ERROR_BODY_BYTES:
                    error_code = "upstream_error_body_too_large"
                    break
                body.extend(chunk)
    except _ErrorBodyTimeout:
        error_code = "upstream_error_body_timeout"
    except (requests.RequestException, OSError):
        error_code = "upstream_error_body_read_failed"
    finally:
        response.close()
    if error_code:
        messages = {
            "upstream_error_body_too_large": "Upstream error response body exceeds the size limit",
            "upstream_error_body_timeout": "Upstream error response body did not finish before the deadline",
            "upstream_error_body_read_failed": "Upstream error response body could not be read",
        }
        body = json.dumps(
            {"error": {"message": messages[error_code], "type": "upstream_error", "code": error_code}}
        ).encode()
        headers["Content-Type"] = "application/json"
        headers.pop("Content-Length", None)
        headers.pop("Content-Encoding", None)
    buffered = BufferedUpstreamResponse(response, bytes(body))
    buffered.headers = headers
    return buffered


def retry_after_seconds(headers):
    """解析 Retry-After 秒数或 HTTP 日期，忽略非有限或无效值。"""
    value = next((value for key, value in (headers or {}).items() if str(key).lower() == "retry-after"), None)
    if value in (None, ""):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            reset = parsedate_to_datetime(str(value))
            if reset.tzinfo is None:
                reset = reset.replace(tzinfo=timezone.utc)
            seconds = (reset - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(seconds, 0.0) if math.isfinite(seconds) else None


def retry_delay_seconds(attempt, headers=None):
    """短等待遵守 Retry-After；较长等待交还客户端，避免长期占用请求。"""
    retry_after = retry_after_seconds(headers)
    if retry_after is not None and retry_after > MAX_RETRY_DELAY_SECONDS:
        return None
    base = min(0.5 * 2 ** min(attempt, 6), MAX_RETRY_DELAY_SECONDS)
    delay = min(base + random.uniform(0, base * 0.25), MAX_RETRY_DELAY_SECONDS)
    return max(delay, retry_after or 0.0)


def sleep_before_retry(attempt, headers=None):
    """退避使用 gevent sleep 让出执行权，返回是否继续当前操作。"""
    delay = retry_delay_seconds(attempt, headers)
    if delay is None:
        return False
    gevent.sleep(delay)
    return True
