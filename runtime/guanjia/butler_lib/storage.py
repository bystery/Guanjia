"""Small persistence primitives shared by the runtime and MCP entry point."""
from __future__ import annotations

import errno
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime


RESERVED_RUNS_NAMES = ("managed-sessions", "notifications", "session-gate")  # runs 根下的非 run 目录（单一事实源：inflight 扫描/reap/GC 三处共用；session-gate 是会话建立槽位锁目录）
STATE_FILENAME = "orchestrator-state.json"

def now_iso() -> str:
    """本地时间 ISO 戳（含时区偏移）：账本/通知/监视事件的统一时间格式。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()) + time.strftime("%z")

def iso_epoch(value) -> float | None:
    """落盘 ISO 时间戳（含时区，旧记录可能无时区）→ epoch 秒；坏值 → None。

    用 datetime.fromisoformat 而非 time.mktime：后者在部分平台忽略 %z 的
    tm_gmtoff，按本地时区硬转，跨时区旧记录会把宽限期算偏数小时。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def write_json(path: Path, value: dict, *, indent: int = 2) -> None:
    write_atomic_text(path, json.dumps(value, ensure_ascii=False, indent=indent))


def write_atomic_text(path: Path, text: str, *, newline: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline=newline) as fh:
            fh.write(text)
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
def site_lock(path: Path, *, timeout_s: float = 600.0, poll_s: float = 1.0, wait=time.sleep):
    """跨进程文件互斥的唯一平台分支实现（网页派工与持久化写入共用）。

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
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "file lock not acquired within %.0fs: %s" % (timeout_s, path)) from exc
                wait(poll_s)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    finally:
        lock.close()

@contextmanager
def file_lock(path: Path):
    """持久化写锁（阻塞语义）：site_lock 的无限等待特例——平台分支只有
    site_lock 一份实现，杜绝双锁实现各自漂移。临界区都是亚秒级 JSON/账本
    写入，持锁进程退出即由 OS 释放，阻塞等待不会死等。"""
    with site_lock(path, timeout_s=float("inf"), poll_s=0.02):
        yield

NATIVE_REPLY_FILENAME = "native-reply.txt"


def read_native_reply_preview(run_dir: Path) -> tuple[str, dict | None]:
    """Read optional stream evidence and report read failures separately."""
    path = Path(run_dir) / NATIVE_REPLY_FILENAME
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return "", None
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        code = "E_NATIVE_REPLY_SHARING_CONFLICT" if winerror in (32, 33) else "E_NATIVE_REPLY_READ_FAILED"
        return "", {"code": code, "path": str(path), "detail": str(exc)}

    try:
        return raw.decode("utf-8-sig"), None
    except UnicodeDecodeError as exc:
        incomplete = exc.reason == "unexpected end of data" and exc.end == len(exc.object)
        prefix = exc.object[:exc.start].decode("utf-8") if incomplete else ""
        code = "E_NATIVE_REPLY_UTF8_INCOMPLETE" if incomplete else "E_NATIVE_REPLY_UTF8_INVALID"
        return prefix, {"code": code, "path": str(path), "detail": str(exc)}
