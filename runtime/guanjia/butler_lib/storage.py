"""Small persistence primitives shared by the runtime and MCP entry point."""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


RESERVED_RUNS_NAMES = ("managed-sessions", "notifications", "session-gate")  # runs 根下的非 run 目录（单一事实源：inflight 扫描/reap/GC 三处共用；session-gate 是会话建立槽位锁目录）
JOURNAL_NAME = "dispatch-journal.jsonl"
STATE_FILENAME = "orchestrator-state.json"

def now_iso() -> str:
    """本地时间 ISO 戳（含时区偏移）：账本/通知/监视事件的统一时间格式。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()) + time.strftime("%z")

def sha256_file(p) -> str:
    """文件字节 sha256（产物校验/附件清单完整性）的唯一实现：分块读取。"""
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def write_json(path: Path, value: dict, *, indent: int = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=indent), encoding="utf-8")
        for delay in (0.025, 0.05, 0.1, 0.2, None):
            try:
                os.replace(tmp, path)
                break
            except OSError as error:
  # Windows readers can temporarily prevent replacement of an open file.
                if delay is None or getattr(error, "winerror", None) not in (5, 32, 33):
                    raise
                time.sleep(delay)
    finally:
        tmp.unlink(missing_ok=True)

@contextmanager
def site_lock(path: Path, *, timeout_s: float = 600.0, poll_s: float = 1.0):
    """跨进程文件互斥的唯一平台分支实现（同站派工排队 + 持久化写锁共用）。

    非阻塞抢占 + 轮询等待 + 截止时间；OS 在持锁进程退出时自动释放
    （msvcrt/fcntl 都是进程级），因此无需陈旧锁清扫。截止超时抛
    TimeoutError，由调用方转成诚实回执。timeout_s=float("inf") 即
    阻塞语义（file_lock）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_s
    lock = path.open("a+b")
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "file lock not acquired within %.0fs: %s" % (timeout_s, path))
                time.sleep(poll_s)
        try:
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        lock.close()

@contextmanager
def file_lock(path: Path):
    """持久化写锁（阻塞语义）：site_lock 的无限等待特例——平台分支只有
    site_lock 一份实现，杜绝双锁实现各自漂移。临界区都是亚秒级 JSON/账本
    写入，持锁进程退出即由 OS 释放，阻塞等待不会死等。"""
    with site_lock(path, timeout_s=float("inf")):
        yield

def journal_path(runs_root: Path) -> Path:
    return Path(runs_root) / JOURNAL_NAME

def read_journal(runs_root: Path) -> list:
    path = journal_path(runs_root)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    entries = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries
