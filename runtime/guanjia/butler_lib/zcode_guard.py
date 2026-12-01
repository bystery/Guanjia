"""Admission and recovery state shared by Guanjia's ZCode worker processes."""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .backend_runtime import LOCAL_WAIT_UNCONFIRMED
from .dispatch_contract import CANCELLED, NOT_SENT, UNKNOWN
from .runtime_config import data_dir
from .storage import write_json

COOLDOWN_SECONDS = 300
_BUSY_RETRY_SECONDS = 5


def _slot_directory(key: str) -> Path:
    """按账号隔离的派工保护目录：active.lock/hold.json 只约束同一账号的
    并发轮次与异常退出冷却，不同账号之间互不阻塞（单号并发上限由统一队列
    的 maxAccountInFlight 负责）。"""
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    label = re.sub(r"[^A-Za-z0-9_.-]+", "_", key).strip("._")[:40] or "account"
    return data_dir() / "zcode-dispatch" / ("%s-%s" % (label, digest))


def _refuse(code: str, message: str, **evidence) -> dict:
    return {"accepted": False, "dispatchState": NOT_SENT, "error_code": code,
            "error": message, **evidence}


def _try_lock(handle) -> bool:
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            raise
        return False
    return True


def _active_hold(path: Path) -> dict | None:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    expiry = state.get("expiresAt") if isinstance(state, dict) else None
    if (type(expiry) not in (int, float) or not math.isfinite(expiry)
            or state.get("reason") not in ("in_flight", "model_http_405")):
        raise ValueError("Invalid ZCode admission state")
    if expiry > time.time():
        return state
    path.unlink(missing_ok=True)
    return None


def _native_405(result: dict) -> bool:
    if result.get("accepted") or result.get("dispatchState") != UNKNOWN:
        return False
    error = result.get("nativeError")
    data = error.get("data") if isinstance(error, dict) else None
    if not isinstance(data, dict) or data.get("code") != "model_request_failed":
        return False
    attribution = data.get("attribution")
    return (isinstance(attribution, dict) and attribution.get("statusCode") == 405
            and attribution.get("retryable") is False)


def _uncertain_teardown(result: dict) -> bool:
  # The subprocess wrapper lacks dispatchState when it times out or gets no JSON.
    if result.get("dispatchState") is None:
        return ("exit_code" in result
                or result.get("error_code") == LOCAL_WAIT_UNCONFIRMED
                or str(result.get("error", "")).startswith("timeout after "))
    teardown = result.get("teardown")
    return result.get("dispatchState") == UNKNOWN and (
        result.get("timedOut") is True or isinstance(teardown, dict) and teardown.get("alive") is True
    )


def guarded_run_driver(
    driver: Callable[[], dict], *, timeout_s: int | None, cancel_file: Path, account: str
) -> dict:
    """Keep one slot per account across the native turn, usage readback and teardown.
    同账号忙碌时立即返回 E_BACKEND_QUEUED，交由统一队列先释放全局槽位再重排，
    避免占着 active_slots 轮询 active.lock 死等。"""
    directory = _slot_directory(account)
    state_path = directory / "hold.json"
    if cancel_file.is_file():
        return _refuse("E_CANCELLED_BEFORE_SEND", "排队期间收到停止请求。", dispatchState=CANCELLED)
    storage_error = "无法读取或保存 ZCode 派工保护状态，任务尚未发送。"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handle = (directory / "active.lock").open("a+b")
    except OSError:
        return _refuse("E_ZCODE_GUARD_IO", storage_error)

    with handle:
        try:
            if not _try_lock(handle):
                return _refuse("E_BACKEND_QUEUED", "ZCode 同账号正忙，释放并发槽位等待重排。",
                               isQueued=True, retryAfterSeconds=_BUSY_RETRY_SECONDS)
            if cancel_file.is_file():
                return _refuse("E_CANCELLED_BEFORE_SEND", "排队期间收到停止请求。",
                               dispatchState=CANCELLED)
            hold = _active_hold(state_path)
            if hold:
                retry = {"retryAt": datetime.fromtimestamp(hold["expiresAt"], timezone.utc).isoformat(),
                         "retryAfterSeconds": max(0, hold["expiresAt"] - time.time())}
                if hold["reason"] == "model_http_405":
                    return _refuse("E_ZCODE_405_COOLDOWN", "ZCode 推理返回 HTTP 405，冷却期间未发送任务。",
                                   **retry)
                return _refuse("E_ZCODE_PREVIOUS_TURN_UNVERIFIED", "上一轮 ZCode 进程退出状态未核实，任务尚未发送。",
                               **retry)
  # If Python dies after spawning Node, the OS releases its lock but
  # Node may still be running. Persist the turn budget plus a grace period.
            if timeout_s is None:
                write_json(state_path, {"reason": "in_flight", "expiresAt": time.time() + COOLDOWN_SECONDS})
            else:
                write_json(state_path, {"reason": "in_flight",
                                        "expiresAt": time.time() + timeout_s + 90 + COOLDOWN_SECONDS})
        except (OSError, ValueError, OverflowError):
            return _refuse("E_ZCODE_GUARD_IO", storage_error)

        heartbeat = None
        if timeout_s is None:
            stop = threading.Event()

            def renew():
                while not stop.wait(COOLDOWN_SECONDS / 3):
                    try:
                        write_json(state_path, {"reason": "in_flight",
                                                "expiresAt": time.time() + COOLDOWN_SECONDS})
                    except OSError:
                        return

            heartbeat = threading.Thread(target=renew, daemon=True)
            heartbeat.start()
        try:
            result = driver()
        except BaseException:
            # 驱动未产出回执即异常崩溃（例如启动参数/IO 失败），清掉本次 in_flight 占位防止误锁 300s。
            state_path.unlink(missing_ok=True)
            raise
        finally:
            if heartbeat is not None:
                stop.set()
                heartbeat.join(timeout=1)
        try:
            if _native_405(result):
                retry_at = time.time() + COOLDOWN_SECONDS
                write_json(state_path, {"reason": "model_http_405", "expiresAt": retry_at})
                result["zcodeCooldownUntil"] = retry_at
            elif not _uncertain_teardown(result):
                state_path.unlink()
        except OSError:
  # Preserve the native receipt. The in-flight hold still blocks entry.
            result["zcodeGuardError"] = "E_ZCODE_GUARD_IO"
        return result
