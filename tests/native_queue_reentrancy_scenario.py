"""在独立 gevent 进程中复核 GC 重入和日志反向加锁。"""

# ruff: noqa: E402
from gevent import monkey

monkey.patch_all()

import faulthandler
import gc
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import gevent
from gevent.monkey import get_original

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.services import llm_recording
from src.utils.async_logging import AsyncLogHandler, LogQueue
from src.utils.blocking_io import run_blocking


class FinalizedRequest:
    """模拟待 GC 回收的请求对象在清理时输出日志或结束采集。"""

    def __init__(self, callback):
        self.callback = callback
        self.cycle = self

    def __del__(self):
        self.callback()


def build_logger():
    queue = LogQueue()
    handler = AsyncLogHandler(queue)
    logger = logging.Logger("app", logging.INFO)
    logger.addHandler(handler)
    return logger, handler, queue


def build_recording(root, logger):
    config = SimpleNamespace(
        is_llm_recording_enabled=lambda: True,
        get_llm_recording_directory=lambda: str(root / "records"),
    )
    service = llm_recording.LLMRecordingService(config, root, logger)
    body = {"model": "example/model", "messages": [{"role": "user", "content": "synthetic"}]}
    return service, body


def logging_gc(root):
    """原生队列入队分配期间发生 GC；嵌套日志仍遵守容量预算。"""
    del root
    for capacity in (1, 2):
        logger, handler, queue = build_logger()
        queue._max_records = capacity
        original = queue._queue

        class CollectingQueue:
            collected = False

            def put(self, item):
                if not self.collected:
                    self.collected = True
                    gc.collect()
                original.put(item)

            def get(self, block=True):
                return original.get(block)

        queue._queue = CollectingQueue()
        FinalizedRequest(lambda: logger.warning("Finalized request cleanup"))
        logger.warning("Synthetic upstream 429")
        records = [queue.get(False).getMessage() for _ in range(capacity)]
        assert "Synthetic upstream 429" in records
        assert ("Finalized request cleanup" in records) == (capacity == 2)
        assert queue.take_dropped() == 2 - capacity
        assert queue._records == queue._bytes == 0
        handler.close()


def recording_gc(root):
    """采集快照分配期间 GC 结束另一个请求的采集。"""
    logger, handler, _ = build_logger()
    service, body = build_recording(root, logger)
    first = service.start_request(body, "openai_chat")
    second = service.start_request(body, "openai_chat")
    factory = llm_recording._CaptureJob
    collected = False

    def collect_then_create(*args, **kwargs):
        nonlocal collected
        if not collected:
            collected = True
            gc.collect()
        return factory(*args, **kwargs)

    try:
        FinalizedRequest(lambda: second.finish("cancelled"))
        with patch.object(llm_recording, "_CaptureJob", collect_then_create):
            first.finish("error")
        service.close()
        assert service._active_bytes == service._queued_records == service._queued_bytes == 0
        lines = [
            line for path in (root / "records" / "records").glob("*.jsonl") for line in path.read_bytes().splitlines()
        ]
        assert len(lines) == 2
    finally:
        service.close()
        handler.close()


def recording_log_inversion(root):
    """记录线程输出丢弃日志时，请求侧持有日志 handler 锁并由 GC 结束采集。"""
    logger, handler, _ = build_logger()
    queue_type = get_original("queue", "SimpleQueue")
    get_ident = get_original("_thread", "get_ident")
    caller = get_ident()
    start_drop, about_to_log, done = queue_type(), queue_type(), queue_type()

    class RecordingLogger:
        def log(self, level, message, *args):
            if get_ident() != caller:
                about_to_log.put(True)
            logger.log(level, message, *args)

        def error(self, message, *args):
            logger.error(message, *args)

    service, body = build_recording(root, RecordingLogger())
    capture = service.start_request(body, "openai_chat")
    original_prepare = handler.prepare

    def prepare(record):
        if get_ident() == caller and record.msg == "Synthetic upstream 429":
            start_drop.put(True)
            about_to_log.get(timeout=2)
            gc.collect()
        return original_prepare(record)

    def writer_failure():
        start_drop.get()
        service._drop("write_failure")
        done.put(True)

    handler.prepare = prepare
    get_original("_thread", "start_new_thread")(writer_failure, ())
    try:
        FinalizedRequest(lambda: capture.finish("cancelled"))
        logger.warning("Synthetic upstream 429")
        assert done.get(timeout=2)
        service.close()
        assert service._dropped == 1
        assert service._active_bytes == service._queued_records == service._queued_bytes == 0
    finally:
        service.close()
        handler.close()


def recording_startup_gc(root):
    """首次创建写入线程时重入提交，保持单消费者和队列预算。"""
    for capacity in (1, 2):
        logger, handler, _ = build_logger()
        service, body = build_recording(root / str(capacity), logger)
        first = service.start_request(body, "openai_chat")
        second = service.start_request(body, "openai_chat")
        factory = llm_recording.ThreadPool
        created = []

        def collect_then_start(*args, **kwargs):
            created.append(True)
            if len(created) == 1:
                gc.collect()
            return factory(*args, **kwargs)

        try:
            FinalizedRequest(lambda: second.finish("cancelled"))
            with (
                patch.object(llm_recording, "ThreadPool", collect_then_start),
                patch.object(llm_recording, "MAX_QUEUE_RECORDS", capacity),
            ):
                first.finish("error")
            assert len(created) == 1
            service.close()
            assert service._dropped == 2 - capacity
            assert service._active_bytes == service._queued_records == service._queued_bytes == 0
        finally:
            service.close()
            handler.close()


def logging_worker_reentrancy(root):
    """格式化时的清理回调等待原生 I/O，该 I/O 也需要输出日志。"""
    del root
    logger, handler, queue = build_logger()
    original_prepare = handler.prepare

    def prepare(record):
        if record.msg == "Synthetic upstream 429":
            gc.collect()
        return original_prepare(record)

    handler.prepare = prepare
    try:
        FinalizedRequest(lambda: run_blocking(logger.warning, "Native I/O completed"))
        logger.warning("Synthetic upstream 429")
        assert {queue.get(False).getMessage() for _ in range(2)} == {"Native I/O completed", "Synthetic upstream 429"}
    finally:
        handler.close()


def main():
    gc.collect()
    gc.disable()
    # 原生锁卡住时 gevent Timeout 无法运行，使用独立看门狗输出线程栈。
    faulthandler.dump_traceback_later(4, exit=True)
    ticks = []
    heartbeat = gevent.spawn_later(0.01, ticks.append, True)
    try:
        scenario = {
            "logging_gc": logging_gc,
            "recording_gc": recording_gc,
            "recording_log_inversion": recording_log_inversion,
            "recording_startup_gc": recording_startup_gc,
            "logging_worker_reentrancy": logging_worker_reentrancy,
        }
        scenario[sys.argv[1]](Path(sys.argv[2]))
        heartbeat.get(timeout=1)
        assert ticks
        print(json.dumps({"case": sys.argv[1], "heartbeat_ran": True}))
    finally:
        faulthandler.cancel_dump_traceback_later()
        gc.enable()


if __name__ == "__main__":
    main()
