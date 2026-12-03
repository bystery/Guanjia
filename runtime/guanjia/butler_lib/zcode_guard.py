"""Admission and recovery state shared by Guanjia's ZCode worker processes."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import logging
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .dispatch_contract import CANCELLED, NOT_SENT, UNKNOWN
from .process_identity import create_time, is_alive
from .runtime_config import data_dir
from .storage import site_lock, write_json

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


def _active_hold(path: Path) -> dict | None:
    try:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        expiry = state.get("expiresAt") if isinstance(state, dict) else None
        reason = state.get("reason") if isinstance(state, dict) else None
        if reason == "model_http_405" and type(expiry) in (float, int) and math.isfinite(expiry):
            if expiry > time.time():
                return state
        elif reason == "in_flight":
            if "processes" in state:
                identities = state["processes"]
                if not isinstance(identities, list) or not all(
                    isinstance(proc, dict) and type(proc.get("pid")) is int and proc["pid"] > 0
                    and type(proc.get("created")) is int for proc in identities
                ):
                    raise ValueError("Invalid ZCode process identities")
                if any(is_alive(proc["pid"], proc["created"]) for proc in identities):
                    return {**state, "expiresAt": time.time() + _BUSY_RETRY_SECONDS}
            elif type(expiry) in (float, int) and math.isfinite(expiry) and expiry > time.time():
                return state  # A pre-upgrade worker did not record its child identities.
        else:
            raise ValueError("Invalid ZCode admission state")
    except (ValueError, UnicodeError):
        logging.getLogger(__name__).exception("Clearing damaged ZCode hold: %s", path)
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


def guarded_run_driver(
    driver: Callable[[Callable[[int], None]], dict], *, cancel_requested: Callable[[], bool], account: str
) -> dict:
    """Hold one turn per account and persist the identities of in-flight processes."""
    directory = _slot_directory(account)
    state_path = directory / "hold.json"
    storage_error = "无法读取或保存 ZCode 派工保护状态"
    with ExitStack() as guard:
        try:
            guard.enter_context(site_lock(directory / "active.lock", timeout_s=0))
        except TimeoutError:
            return _refuse("E_BACKEND_QUEUED", "ZCode 同账号正忙，释放并发槽位等待重排。",
                           isQueued=True, retryAfterSeconds=_BUSY_RETRY_SECONDS)
        except OSError as exc:
            return _refuse("E_ZCODE_GUARD_IO", f"{storage_error}: {exc}")
        if cancel_requested():
            return _refuse("E_CANCELLED_BEFORE_SEND", "排队期间收到停止请求。", dispatchState=CANCELLED)
        if hold := _active_hold(state_path):
            expiry = hold["expiresAt"]
            retry = {"retryAt": datetime.fromtimestamp(expiry, timezone.utc).isoformat(),
                     "retryAfterSeconds": max(0, expiry - time.time())}
            if hold["reason"] == "model_http_405":
                return _refuse("E_ZCODE_405_COOLDOWN", "ZCode 推理返回 HTTP 405，冷却期间未发送任务。",
                               **retry)
            return _refuse("E_BACKEND_QUEUED", "上一轮 ZCode 进程仍在运行。",
                           isQueued=True, **retry)

        processes: list[dict] = []

        def track(pid: int) -> None:
            created = create_time(pid)
            if created is None:
                if is_alive(pid):
                    raise OSError(f"Cannot identify ZCode process {pid}")
                return
            processes.append({"pid": pid, "created": created})
            write_json(state_path, {"reason": "in_flight", "processes": processes})

        track(os.getpid())
        try:
            result = driver(track)
        except BaseException:
            if not any(is_alive(proc["pid"], proc["created"]) for proc in processes[1:]):
                state_path.unlink(missing_ok=True)
            raise
        if _native_405(result):
            retry_at = time.time() + COOLDOWN_SECONDS
            write_json(state_path, {"reason": "model_http_405", "expiresAt": retry_at})
            result["zcodeCooldownUntil"] = retry_at
            return result
        teardown = result.get("teardown") or {}
        survivors = [proc for proc in processes[1:] if is_alive(proc["pid"], proc["created"])]
        processes.clear()
        if teardown.get("alive") and type(teardown.get("pid")) is int:
            processes.extend(survivors)
            track(teardown["pid"])
        elif survivors:
            processes.extend(survivors)
            write_json(state_path, {"reason": "in_flight", "processes": processes})
        if not processes:
            state_path.unlink(missing_ok=True)
        return result
