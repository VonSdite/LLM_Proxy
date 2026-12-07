"""OAuth 文件操作的协作等待、事务串行化与原子 JSON 写入。"""

import json
import os
import stat
import tempfile
from functools import wraps
from pathlib import Path
from typing import Any

from ..utils.blocking_io import blocking_io, in_io_worker, run_blocking


def oauth_file_operation(function):
    """在调用协程中串行准入，完整文件操作在一个原生线程执行。"""

    @wraps(function)
    def wrapped(self, *args, **kwargs):
        if in_io_worker():
            return function(self, *args, **kwargs)
        with self._file_lock:
            return run_blocking(function, self, *args, **kwargs)

    return wrapped


@blocking_io
def write_json_file(path: Path, payload: Any) -> None:
    """同目录原子替换完整 JSON，读者只会看到写入前或写入后的快照。"""
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o600
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="\n", prefix=f".{path.name}.", suffix=".tmp", dir=path.parent, delete=False
        ) as handle:
            temporary_path = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.chmod(temporary_path, mode)
        os.replace(temporary_path, path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
