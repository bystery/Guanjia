"""跨进程“会话建立”并发闸：基于 storage.site_lock 的 N 槽位文件锁。

仅覆盖会话建立临界区；进程退出时 OS 自动释放文件锁，TimeoutError 直接上抛。
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from pathlib import Path

from .storage import site_lock

# 并发建立会话的进程数上限。
MAX_CONCURRENT_SESSION_SETUPS = 2
# 排队等待预算（秒）：远大于单次会话建立耗时，等待者仍能在预算内递补；
# 超时如实抛 TimeoutError，由上层按现有 setup 超时语义处理。
DEFAULT_GATE_TIMEOUT_S = 600.0
# 全忙重试间隔（秒）。
POLL_S = 0.05


def slot_dir(data_dir) -> Path:
    """槽位文件目录：<data_dir>/session-gate。data_dir 由调用方传入
    （应为跨进程共享的运行数据根，如 runs_root()）。"""
    return Path(data_dir) / "session-gate"


def _slot_path(data_dir, index: int) -> Path:
    return slot_dir(data_dir) / f"slot-{index}.lock"


class SetupSlot:
    """一次成功 acquire 的持有凭据。release() 只释放自己占住的槽（记录槽号
    + 已进入的 site_lock 上下文），可重复调用（幂等），供 try/finally 安全接线。"""

    def __init__(self, data_dir, index: int, lock_cm):
        self.data_dir = Path(data_dir)
        self.index = index
        self._lock_cm = lock_cm
        self.released = False

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        self._lock_cm.__exit__(None, None, None)  # site_lock：解锁 + 关句柄

    def __enter__(self) -> "SetupSlot":
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()


def acquire(data_dir, *, timeout_s: float = DEFAULT_GATE_TIMEOUT_S,
            max_slots: int = MAX_CONCURRENT_SESSION_SETUPS,
            poll_s: float = POLL_S) -> SetupSlot:
    """跨进程抢占一个会话建立槽位；超时抛 TimeoutError，调用方须释放。"""
    if max_slots < 1:
        raise ValueError("max_slots must be >= 1")
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    slot_dir(data_dir).mkdir(parents=True, exist_ok=True)
    while True:
        for index in range(max_slots):
            lock_cm = site_lock(_slot_path(data_dir, index), timeout_s=0.0)
            try:
                lock_cm.__enter__()
            except TimeoutError:
                continue  # 该槽被他人持有，试下一槽
            except OSError:
                continue  # 槽文件暂时不可用（如安全软件独占），同按该槽不可用跳过；
                # 目录级系统性错误不进本循环——acquire 开头的 mkdir 已即时上抛。
            return SetupSlot(data_dir, index, lock_cm)
        if time.monotonic() >= deadline:
            raise TimeoutError(
                "session gate: all %d slots busy for %.0fs: %s"
                % (max_slots, float(timeout_s), slot_dir(data_dir)))
        time.sleep(poll_s)


@contextmanager
def setup_slot(data_dir, *, timeout_s: float = DEFAULT_GATE_TIMEOUT_S,
               max_slots: int = MAX_CONCURRENT_SESSION_SETUPS,
               poll_s: float = POLL_S):
    """acquire/release 的上下文管理器形态：退出（含异常）必释放。

    with session_gate.setup_slot(data_dir):
        ...会话建立临界区...
    """
    slot = acquire(data_dir, timeout_s=timeout_s, max_slots=max_slots, poll_s=poll_s)
    try:
        yield slot
    finally:
        slot.release()
