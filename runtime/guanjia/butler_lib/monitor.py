# -*- coding: utf-8 -*-
"""butler_lib.monitor — runs/<runId>/ 监视预期与停滞/看门狗事件证据读写。

本模块只维护 monitor-expected / watchdog-event / stalled-event 三个证据文件，
不探测进程存活也不改判任务终态。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .storage import now_iso, write_json

MONITOR_FILENAME = "monitor-expected.json"
WATCHDOG_FILENAME = "watchdog-event.json"
STALLED_FILENAME = "stalled-event.json"
SCHEMA = "butler-monitor/1"
WATCHDOG_ENV = "GUANJIA_WATCHDOG_SECONDS"
WATCHDOG_DEFAULT_SECONDS = 7200
WATCHDOG_MIN_SECONDS = 60
WATCHDOG_MAX_SECONDS = 86400
STATUS_EXPECTED = "expected"
STATUS_CONFIRMED = "confirmed"
STATUS_STALE = "stale"

def watchdog_seconds() -> int:
    """监视看门狗秒数：环境变量覆盖，非法值回退默认，clamp 到 60..86400。
    只决定提醒节奏，绝不据此杀任务。"""
    try:
        seconds = int(os.environ.get(WATCHDOG_ENV, "").strip())
    except ValueError:
        return WATCHDOG_DEFAULT_SECONDS
    return min(max(seconds, WATCHDOG_MIN_SECONDS), WATCHDOG_MAX_SECONDS)

# 与 completionMonitor.watchdogSeconds / watch_run.ps1 缺省同源：导入期取值，
# 派工回执、预期记录与 ps1 缺省三处一致。
DEFAULT_WATCHDOG_SECONDS = watchdog_seconds()

def _now_iso() -> str:
    return now_iso()

def _read(path: Path) -> dict | None:
    try:
  # utf-8-sig 兼容 PowerShell 写盘可能带 BOM 的文件
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None

# ---------------------------------------------------------------------------
# 落盘入口（dispatch / watch_run.ps1 / watch_hidden.py / guanjia_monitor 四处）
# ---------------------------------------------------------------------------

def write_expected(run_dir: Path, run_id: str, request_id: str,
                   watchdog_seconds: int = DEFAULT_WATCHDOG_SECONDS) -> dict:
    """dispatch 时落盘"预期监视"记录（runs/<runId>/monitor-expected.json）。
    已存在时不覆盖（同 runId 只派工一次，重复派工本就被查重闸拒绝；此处
    幂等保护防止异常路径重写掩盖首个预期窗口）。"""
    path = Path(run_dir) / MONITOR_FILENAME
    existing = _read(path)
    if existing is not None and str(existing.get("runId") or "") == str(run_id):
        return existing
    expected_at = _now_iso()
    record = {
        "schema": SCHEMA,
        "runId": str(run_id),
        "requestId": str(request_id or ""),
        "status": STATUS_EXPECTED,
        "expectedAt": expected_at,
        "watchdogSeconds": int(watchdog_seconds),
        "windowEndsAt": time.strftime(
            "%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + int(watchdog_seconds)))
        + time.strftime("%z"),
    }
    write_json(path, record)
    return record

def confirm(run_dir: Path, run_id: str) -> dict:
    """监视确认入口（guanjia_monitor confirm 的落点）：把"监视已建立"写进
    monitor-expected.json。幂等：已确认则保留首次确认时间，只更新确认次数。
    runId 不匹配 / 记录缺失 → ValueError（拒绝，不伪造确认）。"""
    path = Path(run_dir) / MONITOR_FILENAME
    record = _read(path)
    if record is None or str(record.get("runId") or "") != str(run_id):
        raise ValueError("E_MONITOR_NOT_FOUND: runs/%s/%s 缺失或 runId 不匹配"
                         % (run_id, MONITOR_FILENAME))
    if record.get("status") == STATUS_CONFIRMED:
        record["confirmCount"] = int(record.get("confirmCount") or 1) + 1
        record["lastConfirmedAt"] = _now_iso()
    else:
        record["status"] = STATUS_CONFIRMED
        record["confirmedAt"] = _now_iso()
        record["confirmCount"] = 1
        record["lastConfirmedAt"] = record["confirmedAt"]
    write_json(path, record)
    return record

def ack_watchdog(run_dir: Path, run_id: str) -> dict:
    """watchdog / stalled 事件消费确认（guanjia_monitor ack-watchdog 的落点）。
    两个事件任一在案即消费（未 ack 才写 acked/ackedAt）；两者都缺失 /
    runId 均不匹配 → ValueError。幂等：重复 ack 不改 firedAt。
    返回优先 watchdog 记录（形状不变，stalled 也已消费时附 stalledAcked）；
    仅 stalled 在案时返回 stalled 记录（同样含 acked/ackedAt/firedAt 键）。"""
    path = Path(run_dir) / WATCHDOG_FILENAME
    record = _read(path)
    stalled_path = Path(run_dir) / STALLED_FILENAME
    stalled = _read(stalled_path)
    watchdog_hit = record is not None and str(record.get("runId") or "") == str(run_id)
    stalled_hit = stalled is not None and str(stalled.get("runId") or "") == str(run_id)
    if not watchdog_hit and not stalled_hit:
        raise ValueError("E_WATCHDOG_NOT_FOUND: runs/%s/%s 与 %s 均缺失或 runId 不匹配"
                         % (run_id, WATCHDOG_FILENAME, STALLED_FILENAME))
    if stalled_hit and not stalled.get("acked"):
        stalled["acked"] = True
        stalled["ackedAt"] = _now_iso()
        write_json(stalled_path, stalled)
    if not watchdog_hit:
        return stalled
    if not record.get("acked"):
        record["acked"] = True
        record["ackedAt"] = _now_iso()
    write_json(path, record)
    if stalled_hit and stalled.get("acked"):
  # stalledAcked 只附在返回值上：stalled 的 ack 状态以 stalled-event.json
  # 为准，不往 watchdog 文件里掺第二份状态。
        record["stalledAcked"] = True
    return record

def mark_stalled(run_dir: Path, run_id: str, request_id: str, evidence: dict) -> dict:
    """活性失联提醒落盘入口（watch_hidden.py 活性线程的落点）。
    单次提醒纪律：同 runId 的未 ack 事件原样返回不覆盖（保留首次 firedAt，
    同一静默段只提醒一次）；已 ack 的旧事件可被新静默段覆盖。
    stalled 只是提醒不是失败——不改判 monitor 状态机，不触发取消/重派。"""
    path = Path(run_dir) / STALLED_FILENAME
    existing = _read(path)
    if (existing is not None and str(existing.get("runId") or "") == str(run_id)
            and not existing.get("acked")):
        return existing
    record = {
        "schema": SCHEMA,
        "type": "guanjia.stalled",
        "runId": str(run_id),
        "requestId": str(request_id or ""),
        "firedAt": _now_iso(),
        "acked": False,
        **(evidence or {}),
    }
    write_json(path, record)
    return record

# ---------------------------------------------------------------------------
# 只读呈现（guanjia_result / guanjia_events / bootstrap 注入共用）
# ---------------------------------------------------------------------------

def _parse_ts(value) -> float | None:
    """落盘的本地 ISO 时间戳（含 %z）→ epoch 秒；解析失败 → None（不推测）。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return time.mktime(time.strptime(value.strip(), "%Y-%m-%dT%H:%M:%S%z"))
    except ValueError:
        pass
    try:  # 兼容无时区后缀的旧格式（按本地时区）
        return time.mktime(time.strptime(value.strip(), "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None

def read_expected(run_dir: Path) -> dict | None:
    return _read(Path(run_dir) / MONITOR_FILENAME)

def read_watchdog(run_dir: Path) -> dict | None:
    return _read(Path(run_dir) / WATCHDOG_FILENAME)

def read_stalled(run_dir: Path) -> dict | None:
    return _read(Path(run_dir) / STALLED_FILENAME)

def monitor_state(run_dir: Path, now: float | None = None) -> dict | None:
    """只读计算监视状态（expected / confirmed / stale）并附 watchdog/stalled 事件。"""
    record = read_expected(run_dir)
    if record is None:
        return None
    now = time.time() if now is None else now
    status = str(record.get("status") or STATUS_EXPECTED)
    if status == STATUS_CONFIRMED:
        computed = STATUS_CONFIRMED
    else:
        ends = _parse_ts(record.get("windowEndsAt"))
        computed = STATUS_STALE if (ends is not None and now > ends) else STATUS_EXPECTED
    watchdog = read_watchdog(run_dir)
    stalled = read_stalled(run_dir)
    out = {
        "runId": record.get("runId"),
        "requestId": record.get("requestId"),
        "status": computed,
        "storedStatus": status,
        "expectedAt": record.get("expectedAt"),
        "windowEndsAt": record.get("windowEndsAt"),
        "watchdogSeconds": record.get("watchdogSeconds"),
        "confirmedAt": record.get("confirmedAt"),
        "watchdog": dict(watchdog) if watchdog else None,
        "stalled": dict(stalled) if stalled else None,
    }
    return out

def pending_entry(run_dir: Path, run_id: str, now: float | None = None) -> dict | None:
    """返回单 run 未确认或未 ack 的待提醒条目；全部闭环返回 None。"""
    state = monitor_state(run_dir, now)
    watchdog = read_watchdog(run_dir)
    stalled = read_stalled(run_dir)
    reasons: list = []
    if state is not None and state["status"] in (STATUS_EXPECTED, STATUS_STALE):
        reasons.append("monitor_%s" % state["status"])
    if watchdog is not None and not watchdog.get("acked"):
        reasons.append("watchdog_unacked")
    if stalled is not None and not stalled.get("acked"):
        reasons.append("stalled_unacked")
    if not reasons:
        return None
    return {
        "runId": run_id,
        "reasons": reasons,
        "monitorStatus": state["status"] if state else None,
        "watchdogFiredAt": watchdog.get("firedAt") if watchdog else None,
        "stalledFiredAt": stalled.get("firedAt") if stalled else None,
        "monitorFile": str(Path(run_dir) / MONITOR_FILENAME) if state else None,
        "watchdogFile": str(Path(run_dir) / WATCHDOG_FILENAME) if watchdog else None,
        "stalledFile": str(Path(run_dir) / STALLED_FILENAME) if stalled else None,
    }

def scan_pending(runs_root: Path, run_ids, limit: int = 20, now: float | None = None) -> list:
    """扫描待提醒条目（已有 chain-result.json 的已定态 run 自动跳过，不删除证据）。"""
    root = Path(runs_root)
    out = []
    for run_id in dict.fromkeys(run_ids):
        if not isinstance(run_id, str) or not run_id.strip():
            continue
        run_dir = root / run_id
        if (run_dir / "chain-result.json").is_file():
            continue
        if not any((run_dir / name).is_file()
                   for name in (MONITOR_FILENAME, WATCHDOG_FILENAME, STALLED_FILENAME)):
            continue
        entry = pending_entry(run_dir, run_id, now)
        if entry:
            out.append(entry)
            if len(out) >= max(1, int(limit)):
                break
    return out
