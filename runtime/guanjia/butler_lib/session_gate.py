"""跨进程“会话建立”并发闸：基于 storage.site_lock 的 N 槽位文件锁信号量。
只包会话建立的短临界区，绝不包整个任务执行。

实现复用 storage.site_lock（msvcrt/fcntl 平台分支的唯一实现，file_lock 是其
无限阻塞特例）——不另写锁分支，杜绝双实现漂移。每个槽位是独立文件
<data_dir>/session-gate/slot-{i}.lock，acquire 轮询各槽 try-lock
（site_lock timeout_s=0 即非阻塞抢占：忙则立刻抛 TimeoutError，当“槽忙”
信号消费；槽文件短暂不可用的其他 OSError 同按该槽不可用跳过），全忙则
sleep 50ms 重试直至截止。持锁进程退出（含 kill -9）时
OS 自动释放该进程的字节区锁/ flock（见 storage.site_lock 文档），无需陈旧
槽清扫；TimeoutError 如实上抛，由调用方按现有 setup 超时语义落账。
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
    """抢占一个会话建立槽位（跨进程）。

    轮询 slot-0..N-1 逐槽 try-lock；全忙则 sleep poll_s 重试，直至截止。
    成功返回 SetupSlot（调用方必须 try/finally release）；全部槽位在
    timeout_s 内不可得则如实抛 TimeoutError——吞掉/改码都不做，让上层按
    现有 setup 超时语义落账。timeout_s=0 即“有空槽就占、全忙立刻超时”。
    """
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
