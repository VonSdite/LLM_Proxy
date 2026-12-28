"""使用真实业务锁验证 OAuth 配额刷新与请求准备的交错时序。"""

# ruff: noqa: E402
import sys

from gevent import monkey

if sys.argv[1] != "unpatched_preparation":
    monkey.patch_all()

import faulthandler
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gevent
import requests
from gevent.event import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.repositories import LogRepository
from src.services.codex_oauth_service import CodexOAuthService
from src.services.codex_proxy_service import CodexProxyService
from src.utils.database import create_connection_factory


def build_service(root):
    context = SimpleNamespace(root_path=root, config_manager=SimpleNamespace(), logger=logging.Logger("test"))
    repository = LogRepository(create_connection_factory(root / "requests.db"))
    service = CodexOAuthService(context, repository)
    service._auth_dir.mkdir(parents=True, exist_ok=True)
    candidates = []
    for name in ("first", "second"):
        path = service._auth_dir / f"{name}.json"
        path.write_text(
            json.dumps(
                {"access_token": name, "account_id": name, "plan_type": "plus", "expired": "2999-01-01T00:00:00Z"}
            ),
            encoding="utf-8",
            newline="\n",
        )
        candidates.append(service._build_auth_candidate(path))
    return service, CodexProxyService(context, service), candidates


def quota_response(used=0):
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(
        {"rate_limit": {"primary_window": {"used_percent": used, "reset_after_seconds": 3600}}}
    ).encode()
    return response


def quota_lock_order(root):
    service, proxy, (candidate, _) = build_service(root)
    entered, waiter_entered, release = Event(), Event(), Event()
    original_get_lock = service._get_quota_refresh_lock
    jobs = []
    prepare = None

    def network(payload):
        entered.set()
        release.wait()
        return quota_response(100)

    def get_lock(name):
        if gevent.getcurrent() is prepare:
            waiter_entered.set()
        return original_get_lock(name)

    with (
        patch.object(service, "_request_auth_file_quota", side_effect=network),
        patch.object(service, "_get_quota_refresh_lock", side_effect=get_lock),
    ):
        try:
            refresh = gevent.spawn(service.refresh_auth_file_quota_snapshot, candidate.name)
            jobs.append(refresh)
            assert entered.wait(timeout=2)
            prepare = gevent.spawn(service.prepare_auth_candidate_for_use, candidate)
            jobs.append(prepare)
            assert waiter_entered.wait(timeout=2)
            release.set()
            failure = gevent.spawn(
                proxy._record_quota_exhausted_response,
                candidate.name,
                error_message="Synthetic quota exhaustion",
                error_type="usage_limit_reached",
                retry_after_seconds=60,
            )
            jobs.append(failure)
            gevent.joinall(jobs, timeout=3, raise_error=True)
            assert all(job.ready() and job.successful() for job in jobs), "Quota refresh and preparation deadlocked"
            assert prepare.value is None
            assert failure.value > 0
        finally:
            release.set()
            gevent.killall(jobs, block=True, timeout=2)


def independent_accounts(root):
    service, _, (first, second) = build_service(root)
    entered, release = Event(), Event()
    jobs = []

    def network(payload):
        if payload["access_token"] == "first":
            entered.set()
            release.wait()
        return quota_response()

    with patch.object(service, "_request_auth_file_quota", side_effect=network):
        try:
            jobs.append(gevent.spawn(service.prepare_auth_candidate_for_use, first))
            assert entered.wait(timeout=2)
            other = gevent.spawn(service.prepare_auth_candidate_for_use, second)
            jobs.append(other)
            assert other.get(timeout=2) is second
            exhausted = gevent.spawn(service.mark_auth_file_quota_exhausted, first.name)
            jobs.append(exhausted)
            exhausted.get(timeout=2)
            assert not jobs[0].ready()
            release.set()
            assert jobs[0].get(timeout=2) is None
            assert service._is_quota_cooling_down(first.name)
            service.record_auth_file_success(first.name)
            assert service._is_quota_cooling_down(first.name)
        finally:
            release.set()
            gevent.killall(jobs, block=True, timeout=2)


def single_preparation(root):
    service, _, (candidate, _) = build_service(root)
    calls = []

    def network(payload):
        calls.append(payload["access_token"])
        gevent.sleep(0.02)
        return quota_response()

    with patch.object(service, "_request_auth_file_quota", side_effect=network):
        jobs = [gevent.spawn(service.prepare_auth_candidate_for_use, candidate) for _ in range(20)]
        try:
            gevent.joinall(jobs, timeout=3, raise_error=True)
            assert all(job.ready() and job.value is candidate for job in jobs)
            assert calls == ["first"]
        finally:
            gevent.killall(jobs, block=True, timeout=2)


if __name__ == "__main__":
    faulthandler.dump_traceback_later(10, exit=True)
    try:
        scenarios = {
            "quota_lock_order": quota_lock_order,
            "independent_accounts": independent_accounts,
            "single_preparation": single_preparation,
            "unpatched_preparation": single_preparation,
        }
        scenarios[sys.argv[1]](Path(sys.argv[2]))
        print(json.dumps({"case": sys.argv[1], "completed": True}))
    finally:
        faulthandler.cancel_dump_traceback_later()
