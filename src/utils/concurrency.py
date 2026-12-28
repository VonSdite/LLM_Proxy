"""实例内复合状态操作的协作锁。"""

import threading
from collections.abc import Callable
from functools import wraps
from operator import attrgetter
from typing import Any

from gevent import sleep
from gevent.lock import Semaphore


class CooperativeLock:
    """跨网络等待的非重入锁，同时支持内置 gevent 和普通线程宿主。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def acquire(self, blocking: bool = True) -> bool:
        if not blocking or isinstance(self._lock, Semaphore):
            return self._lock.acquire(blocking=blocking)
        # 未打补丁时，原生锁阻塞 Hub，跨线程的 gevent 信号量又依赖持有者的 Hub
        # 继续调度。只在这种宿主发生竞争时协作重试，内置服务直接等待信号量。
        while not self._lock.acquire(blocking=False):
            sleep(0.01)
        return True

    def release(self) -> None:
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.release()


def synchronized(lock_name: str) -> Callable:
    """在指定实例锁中执行完整方法，支持属性路径和同一协程重入。"""
    get_lock = attrgetter(lock_name)

    def decorate(function: Callable) -> Callable:
        @wraps(function)
        def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
            with get_lock(self):
                return function(self, *args, **kwargs)

        return wrapped

    return decorate
