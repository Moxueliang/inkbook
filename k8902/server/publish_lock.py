#!/usr/bin/env python3
"""跨进程/线程的简单发布锁（flock + 进程内 threading.Lock）。

管理 API 的编辑/删除和 daemon 的 sync+publish 都用同一把锁
（锁文件 ``<data-dir>/love_publish.lock``），避免同时写 manifest 时
旧内容覆盖新内容。锁等待超时会抛出 TimeoutError，由调用方转成清晰错误。
"""
from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

LOCKS_GUARD = threading.Lock()
THREAD_LOCKS: dict[str, threading.Lock] = {}
DEFAULT_TIMEOUT = 30.0


def _thread_lock(path: Path) -> threading.Lock:
    key = str(path)
    with LOCKS_GUARD:
        lock = THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def publish_lock(data_dir: str | Path, *, timeout: float = DEFAULT_TIMEOUT):
    """获取发布排他锁；同进程多线程与跨进程都互斥。"""
    directory = Path(data_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / "love_publish.lock"
    tlock = _thread_lock(lock_path)
    if not tlock.acquire(timeout=timeout):
        raise TimeoutError("等待发布锁超时，请稍后重试。")
    handle = None
    try:
        handle = open(lock_path, "a+", encoding="utf-8")
        try:
            import fcntl
        except ImportError:  # pragma: no cover - 非 POSIX 平台退化为进程内锁
            fcntl = None
        if fcntl is not None:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("等待发布锁超时，请稍后重试。")
                    time.sleep(0.05)
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()) + "\n")
        handle.flush()
        yield
    finally:
        if handle is not None:
            try:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                handle.close()
            except Exception:
                pass
        tlock.release()
