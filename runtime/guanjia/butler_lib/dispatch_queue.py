# -*- coding: utf-8 -*-
"""butler_lib/dispatch_queue.py — 统一派工队列内核（单一权威）。

职责：backend 未定的订单由本模块分配（执行者脚手架 × 账号 × 单账号并发副本）
交错轮转出槽；账号级风险/额度冷却与到期复探；调度节流（pacing）。状态唯一
落在 data_dir()/queue-state.json，全部读改写持 file_lock(data_dir()/"queue-state.lock")，
write_json 原子落盘。锁只包状态读写，绝不持锁睡眠、探活或派工。

与既有层的关系（无旁路）：
- 选号只是"预分配"：launch 时把 backend/account 写进 order，再走 routes.execute
  → rotation.run 原有链路（rotation 仍会按 options.account 钉住该账号并二次
  校验池/冷却）。
- report_outcome 只记账（冷却/复探），绝不换模型换执行者——那是 rotation 的职责。
- reply_only 网页执行者（DIRECT_WEB_BACKENDS 等）永不进队列。
"""
from __future__ import annotations

import json
import os
import random
import threading
import time
from datetime import datetime
from pathlib import Path

from . import dispatch_contract as contract
from .process_identity import create_time, is_alive
from .runtime_config import data_dir
from .storage import file_lock, now_iso, write_json

SCHEMA = "guanjia-queue/1"
QUEUE_STATE_FILENAME = "queue-state.json"
QUEUE_LOCK_FILENAME = "queue-state.lock"
# run 目录内的排队/执行心跳（观察侧识别 queued/running 而非 lost 的依据；
# 与全局状态文件同名不同目录）。
RUN_HEARTBEAT_FILENAME = "queue-state.json"
HEARTBEAT_FRESH_SECONDS = 600.0

# 风险冷却阶梯（秒）：7m → 15m → 60m → 1d；额度耗尽兜底窗 24h。
COOLDOWN_STEPS_S = [420, 900, 3600, 86400]
QUOTA_COOLDOWN_S = 86400.0
# 鉴权彻底失效（antiRiskControl 关闭时唯一记账的风险码）固定 24h，不复用阶梯。
AUTH_COOLDOWN_S = 86400.0
RISK_STREAK_TO_COOL = 2


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_ms_seconds(name: str, default_s: float) -> float:
    """毫秒环境变量 → 秒；非法回退默认（节流参数手误不炸调度）。"""
    return _env_float(name, default_s * 1000.0) / 1000.0


PACING_ACCOUNT_BASE_S = _env_ms_seconds("GUANJIA_PACING_ACCOUNT_MS", 1.5)
PACING_ACCOUNT_JITTER_S = _env_ms_seconds("GUANJIA_PACING_ACCOUNT_JITTER_MS", 0.8)
PACING_SCAFFOLD_BASE_S = _env_ms_seconds("GUANJIA_PACING_SCAFFOLD_MS", 0.5)
PACING_SCAFFOLD_JITTER_S = _env_ms_seconds("GUANJIA_PACING_SCAFFOLD_JITTER_MS", 0.4)
# 网页执行者直接派发，永不入队（键含 _cli 拼写变体以兼容面板直呼）。
DIRECT_WEB_BACKENDS = frozenset({"deepseek_web", "gemini_web"})
POLL_INTERVAL_S = 2.0
# 到期复探被不可判读结果打断后的最短重臂窗：防止 lastProbeAt 闸把账号
# 永久挡在复探门外（僵尸冷却）。
PROBE_RETRY_S = 300.0
# admit 后无人认领的 pending 条目回收窗：runner 正常在发车后秒级认领自己的排队
# 条目；超过该窗仍无 runnerPid 的条目是 admit→spawn 中断留下的孤儿（派工侧异常
# 已 fail-fast 带出），继续保留会让严格 FIFO 队头被永久堵死。
ORPHAN_PENDING_S = 600.0
# Tier-2 启动探针全局限频窗：多进程/频繁重启不反复探测。
STARTUP_PROBE_INTERVAL_S = 600.0

DEFAULT_MAX_CONCURRENCY = 10
DEFAULT_MAX_ACCOUNT_IN_FLIGHT = 2
# antiRiskControl 默认开启的脚手架（zcode_cli/qoder_cli/qoder_cn_cli；键归一去掉 _cli）。
_ANTIRISK_DEFAULT_KEYS = frozenset({"zcode", "qoder", "qoder_cn"})

RISK_ERROR_CODES = frozenset({
    "E_ACCOUNT_AUTH_REQUIRED", "E_ACCOUNT_IDENTITY_UNVERIFIED",
    "E_MANAGED_ACCOUNT_CHANGED", "E_RATE_LIMITED"})
AUTH_ERROR_CODES = frozenset({"E_ACCOUNT_AUTH_REQUIRED", "E_ACCOUNT_IDENTITY_UNVERIFIED"})
# 回执/探针证据里明确携带的 HTTP 限流态码（当前回执链路不携带 httpStatus，
# 只有 quota 探针返回它——列为显式证据位而非猜测文本）。
RISK_HTTP_CODES = frozenset({401, 403, 429})


# ---------------------------------------------------------------------------
# 基础读取：配置键归一、环境变量、全局状态读写（锁内）
# ---------------------------------------------------------------------------

def _scaffold_key(backend) -> str:
    """脚手架归一键：产品名（去 _cli 后缀），杜绝 zcode/zcode_cli 双键漂移。"""
    return str(backend).removesuffix("_cli")


def _env_max_concurrency() -> int:
    raw = os.environ.get("GUANJIA_MAX_CONCURRENCY", "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = DEFAULT_MAX_CONCURRENCY
        if 1 <= value <= 100:
            return value
    return DEFAULT_MAX_CONCURRENCY


def _default_config() -> dict:
    return {"maxConcurrency": _env_max_concurrency(), "scaffolds": {}}


def _fresh_state() -> dict:
    return {"schema": SCHEMA, "config": _default_config(), "rrCursor": 0,
            "accountStates": {}, "scaffoldPacing": {}, "activeSlots": [], "pendingQueue": []}


def _state_path() -> Path:
    return data_dir() / QUEUE_STATE_FILENAME


def _read_state() -> dict:
    """读全局状态（只读，不加锁；写路径一律 _mutate）。损坏 fail-fast 抛 ValueError，
    绝不静默重建——activeSlots 丢失会造成同账号双发。"""
    try:
        raw = _state_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return _fresh_state()
    state = json.loads(raw)  # 损坏 JSON → ValueError 直接上抛，绝不静默重建
    if not isinstance(state, dict) or not isinstance(state.get("config"), dict):
        raise ValueError("queue-state.json 结构无效，请修复或删除该文件后重试")
    for key, kind in (("accountStates", dict), ("scaffoldPacing", dict),
                      ("activeSlots", list), ("pendingQueue", list)):
        if not isinstance(state.get(key), kind):
            raise ValueError("queue-state.json 缺少或类型错误的字段: %s" % key)
    return state


def _mutate(fn):
    """锁内读改写唯一入口：fn(state) 原地修改，返回 fn 的返回值。"""
    with file_lock(data_dir() / QUEUE_LOCK_FILENAME):
        state = _read_state()
        result = fn(state)
        write_json(_state_path(), state)
        return result


def _scaffold_row(config: dict, backend) -> dict:
    """生效脚手架配置（不落盘）：显式 patch 覆盖默认，键归一防 _cli 双拼。"""
    key = _scaffold_key(backend)
    rows = config.get("scaffolds")
    rows = rows if isinstance(rows, dict) else {}
    row = rows.get(key) if isinstance(rows.get(key), dict) else {}
    anti = row.get("antiRiskControl")
    if not isinstance(anti, bool):
        anti = key in _ANTIRISK_DEFAULT_KEYS
    in_flight = row.get("maxAccountInFlight")
    if type(in_flight) is not int or in_flight < 1:
        in_flight = DEFAULT_MAX_ACCOUNT_IN_FLIGHT
    return {"maxAccountInFlight": in_flight, "antiRiskControl": anti}


def _max_concurrency(config: dict) -> int:
    value = config.get("maxConcurrency")
    if type(value) is not int or not 1 <= value <= 100:
        return DEFAULT_MAX_CONCURRENCY
    return value


def _account_key(backend, account) -> str:
    return "%s/%s" % (_scaffold_key(backend), account)


def _account_state(state: dict, backend, account) -> dict:
    """补齐默认字段的账号状态行（原地 setdefault，仅在确认要落变更的路径调用——
    扫描路径用 _account_view，避免每轮轮询给全池账号凭空造行）。"""
    return state["accountStates"].setdefault(_account_key(backend, str(account)), {
        "status": "ACTIVE", "consecutiveRiskFailures": 0, "cooldownStep": 0,
        "cooldownKind": None, "cooldownUntil": 0.0, "cooldownReason": "",
        "probingInflight": False, "exhaustedModels": {},
        "lastLaunchAt": 0.0, "lastProbeAt": 0.0, "lastProbeOk": None,
        "lastProbeDetail": {}})


def _account_view(state: dict, backend, account) -> dict:
    """只读账号状态视图（不落任何默认行）：缺失按 ACTIVE/零计数解释。"""
    return state["accountStates"].get(_account_key(backend, str(account))) or {}


def _locked_read(fn):
    """锁内只读（不写盘）：跨进程一致的快照判定（如冷却到期复探的选点）。"""
    with file_lock(data_dir() / QUEUE_LOCK_FILENAME):
        return fn(_read_state())


def _cli_backends() -> list:
    """REGISTRY 中全部 CLI 执行者（去 reply_only），产品名去重排序。"""
    from .backends import REGISTRY
    return sorted({name.removesuffix("_cli") for name, adapter in REGISTRY.items()
                   if not adapter.reply_only})


def _pool(backend: str, *, include_disabled: bool = False) -> list:
    """账号池视图：复用 recipes.account_pool（rotation 同源口径——启用过滤/
    native-only 档案过滤/default 账号归一全继承）。池文件损坏按 Fail-Fast 上抛。"""
    from . import recipes
    return recipes.account_pool(backend, include_disabled=include_disabled)


# ---------------------------------------------------------------------------
# Tier-1 静态门（纯本地 <5ms：_poll 环走与 snapshot 共用，绝无网络）
# ---------------------------------------------------------------------------

def _credential_ok(backend: str, entry: dict) -> bool:
    profile = entry.get("nativeProfile")
    if isinstance(profile, str) and profile.strip():
        from .accounts import native_account_dir
        return native_account_dir(backend, profile.strip()).is_dir()
    auth_dir = entry.get("authDir")
    if isinstance(auth_dir, str) and auth_dir.strip():
        return Path(auth_dir).is_dir()
    # 非 native 档案的默认账号执行者：启用即可（凭据由宿主身份承担）。
    return True


def _model_reset_at(astate: dict, model) -> float:
    row = astate.get("exhaustedModels") or {}
    reset = row.get(contract.normalize_model_id(model), 0)
    return float(reset) if type(reset) in (int, float) else 0.0


def _model_available(astate: dict, model, now: float) -> bool:
    """模型可用 = 从未标记耗尽（reset=0），或耗尽窗已过（reset <= now）。"""
    reset = _model_reset_at(astate, model)
    return not reset or reset <= now


def tier1_refusal(backend: str, entry: dict, astate: dict, *, now: float | None = None) -> str | None:
    """Tier-1 静态门：通过返回 None；拒绝返回一句话原因。"""
    from .backends import get_backend
    now = time.time() if now is None else now
    from . import session_access
    denial = session_access.denial(backend)
    if denial is not None:
        return "会话未授权该执行者（%s）" % denial
    try:
        if not get_backend(backend).installed():
            return "脚手架未安装"
    except KeyError:
        return "执行者未注册"
    if not _credential_ok(backend, entry):
        return "凭据缺失（未登录或隔离档案不存在）"
    status = astate.get("status")
    if status == "COOLDOWN":
        return "账号冷却中（%s）" % (astate.get("cooldownReason") or "冷却")
    if status == "DISABLED":
        return "账号已停用"
    try:
        from . import executor_policy
        ordered = executor_policy.ordered_models(executor_policy.read(backend))
    except (OSError, ValueError):
        ordered = ()  # 策略读不动 → 按至少 1 个模型可用处理（rotation 侧还有硬闸）
    if ordered and not any(_model_available(astate, model, now) for model in ordered):
        return "全部已配模型额度均在耗尽窗内"
    return None


# ---------------------------------------------------------------------------
# 可用性汇总（snapshot / admit 共用）
# ---------------------------------------------------------------------------

def _pool_availability(state: dict, *, now: float | None = None) -> dict:
    """CLI 账号可用面盘点：enabled=池内启用数；serviceable=ACTIVE/PROBING 且
    凭据在位（可立即承接）；coolingEarliest=全部不可用时的最早预计恢复。"""
    now = time.time() if now is None else now
    enabled = 0
    serviceable = 0
    any_credential = False
    denied_accounts = 0
    cooling = []
    from . import session_access
    for backend in _cli_backends():
        if session_access.denial(backend) is not None:
            # 会话未授权该执行者：不进可用面盘点——报假可用会让任务受理后
            # 永久卡在队头（tier1 在派发时才拒绝）。
            denied_accounts += len(_pool(backend))
            continue
        for entry in _pool(backend):
            enabled += 1
            has_credential = _credential_ok(backend, entry)
            any_credential = any_credential or has_credential
            astate = _account_view(state, backend, str(entry["account"]))
            status = astate.get("status") or "ACTIVE"
            if status in ("ACTIVE", "PROBING"):
                if has_credential:
                    serviceable += 1
            elif status == "COOLDOWN":
                cooling.append((float(astate.get("cooldownUntil") or 0),
                                str(astate.get("cooldownReason") or "")))
    return {"enabled": enabled, "serviceable": serviceable, "anyCredential": any_credential,
            "deniedAccounts": denied_accounts,
            "coolingEarliest": min(cooling) if cooling else None}


# ---------------------------------------------------------------------------
# 交错轮转环（backend × account × 单账号并发副本）
# ---------------------------------------------------------------------------

def _ring_positions(state: dict) -> list:
    """交错环：副本序为外层、脚手架次之、账号最内（确定性排序）；PROBING 账号
    只占 1 个副本位（探测槽）。返回 [(backend, account, copy_index)]。"""
    rows = []
    max_copies = 1
    for backend in _cli_backends():
        accounts = sorted(str(entry["account"]) for entry in _pool(backend))
        if not accounts:
            continue
        copies = _scaffold_row(state["config"], backend)["maxAccountInFlight"]
        max_copies = max(max_copies, copies)
        rows.append((backend, accounts, copies))
    ring = []
    for k in range(max_copies):
        for backend, accounts, copies in rows:
            for account in accounts:
                if k < copies:
                    ring.append((backend, account, k))
    return ring


def _slot_inflight(state: dict, backend: str, account: str) -> int:
    return sum(1 for slot in state["activeSlots"]
               if slot.get("backend") == backend and slot.get("account") == account)


def _plan_launch(state: dict, backend: str, account: str, now: float) -> float:
    """出槽节流（锁内）：仅 antiRiskControl 开启时按账号/脚手架两级上次出槽时刻
    + 基值 + 抖动推后；off 即刻。两处 lastLaunchAt 都推进到 planned。"""
    if not _scaffold_row(state["config"], backend)["antiRiskControl"]:
        return now
    astate = _account_state(state, backend, account)
    acc = float(astate.get("lastLaunchAt") or 0) + PACING_ACCOUNT_BASE_S \
        + random.uniform(0, PACING_ACCOUNT_JITTER_S)
    pacing = state["scaffoldPacing"].setdefault(_scaffold_key(backend), {"lastLaunchAt": 0.0})
    scaf = float(pacing.get("lastLaunchAt") or 0) + PACING_SCAFFOLD_BASE_S \
        + random.uniform(0, PACING_SCAFFOLD_JITTER_S)
    planned = max(now, acc, scaf)
    astate["lastLaunchAt"] = planned
    pacing["lastLaunchAt"] = planned
    return planned


def _reap_dead_slots(state: dict) -> None:
    """死 runner 回收（锁内）：activeSlots 弃槽（探测槽归还 probingInflight）；
    pendingQueue 里已记录 runner 身份且进程已死的等待条目一并移除——死等者的
    无人认领队头会用严格 FIFO 堵死整条队列。"""
    kept = []
    for slot in state["activeSlots"]:
        pid = slot.get("runnerPid")
        alive = True
        if type(pid) is int and pid > 0:
            alive = is_alive(pid, slot.get("runnerCreateTime"))
        if alive:
            kept.append(slot)
            continue
        astate = state["accountStates"].get(_account_key(slot["backend"], slot["account"]))
        if astate is not None and astate.get("probingInflight"):
            astate["probingInflight"] = False
    state["activeSlots"] = kept
    waiters = []
    now = time.time()
    for entry in state["pendingQueue"]:
        pid = entry.get("runnerPid")
        if not (type(pid) is int and pid > 0):
            # 无 runner 身份：admit→spawn 中断的孤儿条目（runner 正常会在发车后
            # 首个 poll 认领），超过发车窗仍无人认领即弃——否则无人认领的队头
            # 会用严格 FIFO 堵死整条队列。
            if now - float(entry.get("createdAt") or 0) > ORPHAN_PENDING_S:
                continue
            waiters.append(entry)
            continue
        if not is_alive(pid, entry.get("runnerCreateTime")):
            continue  # 排队中的 runner 已死：条目无人认领，弃
        waiters.append(entry)
    state["pendingQueue"] = waiters


def _poll_once(run_id: str, runner_pid: int, runner_create_time) -> dict:
    """一次排队判定（锁内）：死槽回收 → 槽内已在跑直接回 launch → 严格 FIFO 只看队头
    → pinned 定点或自 rrCursor 起的交错环找首个可用位。无可用量回 queued+position。"""
    def _fn(state: dict) -> dict:
        now = time.time()
        _reap_dead_slots(state)
        slot = next((s for s in state["activeSlots"] if s.get("runId") == run_id), None)
        if slot is not None:
            return {"state": "launch", "backend": slot["backend"],
                    "account": slot["account"], "slotIndex": slot.get("slotIndex"),
                    "plannedLaunchAt": float(slot.get("plannedLaunchAt") or 0)}
        queue = state["pendingQueue"]
        index = next((i for i, entry in enumerate(queue) if entry.get("runId") == run_id), None)
        if index is None:
            return {"state": "absent"}
      # 自记存活身份：死等者回收（_reap_dead_slots）据此清理无人认领的等待条目。
        entry = queue[index]
        if runner_pid and not entry.get("runnerPid"):
            entry["runnerPid"] = runner_pid
            entry["runnerCreateTime"] = runner_create_time
        if index > 0:
            return {"state": "queued", "position": index}
        head = queue[0]
        pinned_backend = head.get("pinnedBackend")
        pinned_account = head.get("pinnedAccount")
        ring = _ring_positions(state)
        cursor = int(state.get("rrCursor") or 0) % len(ring) if ring else 0
        rotated = ring[cursor:] + ring[:cursor] if ring else []
        if pinned_backend and pinned_account:
            candidates = [(pinned_backend, pinned_account, 0)]
        elif pinned_backend:
            # 仅钉脚手架（续聊/直连钉 backend 不钉账号）：耐心等待该脚手架的
            # 槽位，绝不满环漂移到其他执行者（规格 B.3 续聊规则）。
            candidates = [pos for pos in rotated
                          if _scaffold_key(pos[0]) == pinned_backend]
        else:
            candidates = rotated
        capacity = _max_concurrency(state["config"])
        for backend, account, copy_index in candidates:
            if len(state["activeSlots"]) >= capacity:
                break
            entry = next((e for e in _pool(backend)
                          if str(e["account"]) == account), None)
            if entry is None:
                continue
            astate = _account_view(state, backend, account)
            status = astate.get("status") or "ACTIVE"  # 无记录即默认 ACTIVE（零计数）
            probe_ready = (status == "PROBING" and not astate.get("probingInflight")
                           and copy_index == 0)
            if status != "ACTIVE" and not probe_ready:
                continue
            if tier1_refusal(backend, entry, astate, now=now) is not None:
                continue
            if _slot_inflight(state, backend, account) \
                    >= _scaffold_row(state["config"], backend)["maxAccountInFlight"]:
                continue
          # 出槽：全部判定通过 → 移出队列、占槽、PROBING 记探测在飞、算节流点。
            queue.pop(index)
            planned = _plan_launch(state, backend, account, time.time())
            state["activeSlots"].append({
                "runId": run_id, "backend": backend, "account": account,
                "slotIndex": copy_index, "runnerPid": runner_pid,
                "runnerCreateTime": runner_create_time,
                "acquiredAt": time.time(), "plannedLaunchAt": planned})
            if _account_state(state, backend, account)["status"] == "PROBING":
                state["accountStates"][_account_key(backend, account)]["probingInflight"] = True
            if ring:
                chosen = ring.index((backend, account, copy_index))
                state["rrCursor"] = (chosen + 1) % len(ring)
            return {"state": "launch", "backend": backend, "account": account,
                    "slotIndex": copy_index, "plannedLaunchAt": planned}
        return {"state": "queued", "position": index}
    return _mutate(_fn)


# ---------------------------------------------------------------------------
# 公共 API：config / snapshot
# ---------------------------------------------------------------------------

def config_read() -> dict:
    state = _read_state()
    return {"maxConcurrency": _max_concurrency(state["config"]),
            "scaffolds": {backend: _scaffold_row(state["config"], backend)
                          for backend in _cli_backends()}}


def config_write(patch: dict) -> dict:
    """校验并持久化配置 patch：maxConcurrency(1..100) 与
    scaffolds.<backend>.{maxAccountInFlight(≥1)|antiRiskControl(bool)}。"""
    if not isinstance(patch, dict):
        raise ValueError("config patch 必须是 JSON object")
    known = set(_cli_backends())
    scaffolds = patch.get("scaffolds")
    if scaffolds is not None:
        if not isinstance(scaffolds, dict):
            raise ValueError("scaffolds 必须是 object")
        for backend, row in scaffolds.items():
            if _scaffold_key(backend) not in known:
                raise ValueError("未知执行者: %s" % backend)
            if not isinstance(row, dict):
                raise ValueError("scaffolds.%s 必须是 object" % backend)
            if "maxAccountInFlight" in row and (type(row["maxAccountInFlight"]) is not int
                                                or row["maxAccountInFlight"] < 1):
                raise ValueError("maxAccountInFlight 必须是 ≥1 的整数")
            if "antiRiskControl" in row and type(row["antiRiskControl"]) is not bool:
                raise ValueError("antiRiskControl 必须是布尔值")
    max_conc = patch.get("maxConcurrency")
    if max_conc is not None and (type(max_conc) is not int or not 1 <= max_conc <= 100):
        raise ValueError("maxConcurrency 必须是 1..100 的整数")

    def _fn(state: dict) -> dict:
        if max_conc is not None:
            state["config"]["maxConcurrency"] = max_conc
        if scaffolds:
            rows = state["config"].setdefault("scaffolds", {})
            for backend, row in scaffolds.items():
                key = _scaffold_key(backend)
                merged = dict(_scaffold_row(state["config"], backend))
                merged.update({k: row[k] for k in ("maxAccountInFlight", "antiRiskControl")
                               if k in row})
                rows[key] = merged
        return {"maxConcurrency": _max_concurrency(state["config"]),
                "scaffolds": {backend: _scaffold_row(state["config"], backend)
                              for backend in _cli_backends()}}
    return _mutate(_fn)


def snapshot() -> dict:
    """最小状态视图（只读）：available=False 必附一句话 reason（零账号 /
    全冷却含预计恢复时刻）。"""
    _maybe_startup_probe()
    state = _read_state()
    now = time.time()
    avail = _pool_availability(state, now=now)
    available = True
    reason = None
    if avail["enabled"] == 0:
        available, reason = False, (
            "当前会话未授权任何执行者（请打开管家设置面板勾选允许的执行者）"
            if avail.get("deniedAccounts") else
            "没有任何启用的 CLI 账号（请打开管家设置面板完成账号登录）")
    elif avail["serviceable"] == 0 and not avail["coolingEarliest"]:
        available, reason = False, "启用的 CLI 账号全部停用或未登录（请打开管家设置面板完成账号登录）"
    elif avail["serviceable"] == 0:
        until, why = avail["coolingEarliest"]
        available, reason = False, "全部 CLI 账号均在冷却中（%s），预计 %s 恢复" % (
            why or "冷却", _format_epoch(until))
    queue_len = 0
    from . import session_access
    for backend in _cli_backends():
        if session_access.denial(backend) is not None:
            continue  # 会话未授权的执行者不产出可派槽位（与 _pool_availability 同口径）
        copies = _scaffold_row(state["config"], backend)["maxAccountInFlight"]
        for entry in _pool(backend):
            astate = _account_view(state, backend, str(entry["account"]))
            status = astate.get("status") or "ACTIVE"
            if status == "ACTIVE":
                queue_len += copies  # ACTIVE 账号的全部并发副本位
            elif status == "PROBING" and not astate.get("probingInflight"):
                queue_len += 1       # PROBING 账号只保留空闲探测位（探测在飞不占可用量，B.3.1）
    busy = len(state["activeSlots"])
    capacity = _max_concurrency(state["config"])
    cooling = sum(1 for row in state["accountStates"].values()
                  if row.get("status") == "COOLDOWN")
    return {"available": available, "reason": reason,
            "maxConcurrency": capacity,
            "queueLength": queue_len, "busySlots": busy,
            "idleSlots": max(0, min(queue_len, capacity) - busy),
            "queuedTasks": len(state["pendingQueue"]),
            "coolingAccounts": cooling,
            "directWebBackends": sorted(DIRECT_WEB_BACKENDS)}


# ---------------------------------------------------------------------------
# 公共 API：admit
# ---------------------------------------------------------------------------

def admit(run_id: str, *, pinned_backend=None, pinned_account=None) -> dict:
    """派工侧受理：幂等（已在队 → accepted），重复执行中 → E_DUPLICATE_REQUEST；
    零可用账号 / pinned 账号冷却或停用明确拒单（不创建占位）。"""
    if not isinstance(run_id, str) or not run_id.strip():
        return {"accepted": False, "error_code": "E_QUEUE_BAD_RUN_ID",
                "error": "缺少有效 runId，无法入队"}
    _maybe_startup_probe()

    def _fn(state: dict) -> dict:
        now = time.time()
        if any(slot.get("runId") == run_id for slot in state["activeSlots"]):
            return {"accepted": False, "error_code": "E_DUPLICATE_REQUEST",
                    "error": "该 runId 已在统一队列执行中，拒绝重复入队"}
        for position, entry in enumerate(state["pendingQueue"]):
            if entry.get("runId") == run_id:
                return {"accepted": True, "queued": True, "position": position}
        avail = _pool_availability(state, now=now)
        if avail["serviceable"] == 0 and avail["coolingEarliest"] is None:
            # 零可用且无任何冷却恢复点（全停用/零账号/全未登录）→ 不收，等也无用。
            return {"accepted": False, "error_code": "E_QUEUE_ZERO_ACCOUNTS",
                    "error": ("统一队列无可用账号：%s。请打开管家 README 面板中的设置页地址，"
                              "完成执行者账号登录后再派工" %
                              ("当前会话未授权任何执行者，请在管家设置面板勾选允许的执行者"
                               if avail["enabled"] == 0 and avail.get("deniedAccounts")
                               else "没有任何启用的 CLI 账号" if avail["enabled"] == 0
                               else "启用的账号全部停用或未完成登录（凭据缺失）"))}
        if pinned_account and pinned_backend:
            entry = next((e for e in _pool(pinned_backend, include_disabled=True)
                          if str(e.get("account")) == str(pinned_account)), None)
            astate = state["accountStates"].get(
                _account_key(pinned_backend, str(pinned_account))) or {}
            status = (astate.get("status") or "ACTIVE") if entry is not None else "DISABLED"
            if status == "COOLDOWN":
                until = float(astate.get("cooldownUntil") or 0)
                return {"accepted": False, "error_code": "E_CONTINUE_ACCOUNT_COOLDOWN",
                        "error": ("原续聊账号当前处于冷却池（%s，预计 %s 恢复）。"
                                  "请新开非续聊任务由统一队列分配可用账号" %
                                  (astate.get("cooldownReason") or "冷却",
                                   _format_epoch(until) or "稍后")),
                        "account": str(pinned_account),
                        "cooldownUntil": _format_epoch(until)}
          # 面板停用（enabled=false）与队列 DISABLED 同罪：放行会变成永远等不到
          # 槽位的队头死锁（_poll_once 只在启用池里找条目）。
            if entry is None or entry.get("enabled") is False or status == "DISABLED":
                return {"accepted": False, "error_code": "E_CONTINUE_ACCOUNT_DISABLED",
                        "error": ("原续聊账号已停用或不在账号池中。"
                                  "请新开非续聊任务由统一队列分配可用账号"),
                        "account": str(pinned_account)}
        seq = max((int(entry.get("seq") or 0) for entry in state["pendingQueue"]),
                  default=0) + 1
        state["pendingQueue"].append({
            "runId": run_id,
            "pinnedBackend": _scaffold_key(pinned_backend) if pinned_backend else None,
            "pinnedAccount": str(pinned_account) if pinned_account else None,
            "createdAt": now, "seq": seq})
        return {"accepted": True, "queued": True, "position": len(state["pendingQueue"]) - 1}
    return _mutate(_fn)


def _remove_run(run_id: str) -> bool:
    """取消/清理：移除 pending 条目或 activeSlots 槽位（探测槽归还 probingInflight）。"""

    def _fn(state: dict) -> bool:
        removed = False
        size = len(state["pendingQueue"])
        state["pendingQueue"] = [e for e in state["pendingQueue"] if e.get("runId") != run_id]
        removed = removed or len(state["pendingQueue"]) != size
        dropped = [s for s in state["activeSlots"] if s.get("runId") == run_id]
        if dropped:
            removed = True
            state["activeSlots"] = [s for s in state["activeSlots"] if s.get("runId") != run_id]
            for slot in dropped:
                astate = state["accountStates"].get(_account_key(slot["backend"], slot["account"]))
                if astate is not None and astate.get("probingInflight"):
                    astate["probingInflight"] = False
        return removed
    return _mutate(_fn)


def cancel(run_id: str) -> dict:
    """公开取消入口：移除排队条目或释放占槽（派工失败回收与 guanjia_stop 共用）。"""
    return {"removed": _remove_run(run_id)}


# ---------------------------------------------------------------------------
# 公共 API：run_queued（runner 侧完整生命周期）
# ---------------------------------------------------------------------------

def run_queued(order: dict, run_dir, execute, *, cancel_requested,
               on_launch=None, on_wait=None) -> dict:
    """backend 未定订单的 runner 侧生命周期：排队等待 → 出槽 → 补齐订单（backend/
    account/项目规则/重渲染 prompt）→ execute → 回报结局并归还槽位。

    返回值：launch 成功 → execute 的 chain dict；排队中被取消 → {"state": "cancelled"}；
    无法入队（从未受理且自愈被拒）→ {"state": "refused", "error_code", "error"}。
    on_wait(position) 每个排队轮询被调用（调用方借它记录节点排队位置，如工作流
    的 queueWait 标记）；on_launch 在槽位到手、节流等待结束后、execute 之前调用
    （runner 借此推迟看门狗起点——排队期无活动证据，看门狗提前起会误判空闲超时）。
    所有睡眠/探活/execute 均在队列锁外；回调异常不上抛吞任务——由调用方回调
    自行兜底（本模块只在出槽判定节拍上调用它们）。"""
    run_id = str(order.get("runId") or "")
    if not run_id:
        raise ValueError("E_QUEUE_MISSING_RUN_ID: order 缺少 runId，无法排队")
    run_dir = Path(run_dir)
    heartbeat = run_dir / RUN_HEARTBEAT_FILENAME
    decision = None
    try:
        while True:
            if cancel_requested():
                _remove_run(run_id)
                heartbeat.unlink(missing_ok=True)
                return {"state": "cancelled", "runId": run_id}
            decision = _poll_once(run_id, os.getpid(), create_time(os.getpid()))
            if decision["state"] == "launch":
                break
            if decision["state"] == "absent":
                # 派工侧未受理（进程崩溃窗/手动重放）：幂等自愈一次；拒单即终态。
                # 钉住项从订单恢复（派工侧落盘 pinnedBackend/pinnedAccount）——续聊
                # 自愈丢钉会把会话派给任意账号，等同会话身份漂移。
                verdict = admit(run_id,
                                pinned_backend=order.get("pinnedBackend"),
                                pinned_account=order.get("pinnedAccount")
                                or order.get("account") or order.get("managedAccount"))
                if not verdict.get("accepted"):
                    heartbeat.unlink(missing_ok=True)
                    return {"state": "refused", "runId": run_id,
                            "error_code": verdict.get("error_code"),
                            "error": verdict.get("error")}
                continue  # 已入队，下一轮 _poll 立即重判（可能即刻出槽）
            write_json(heartbeat, {"state": "queued",
                                   "position": int(decision.get("position") or 0),
                                   "updatedAt": now_iso()})
            if on_wait is not None:
                on_wait(int(decision.get("position") or 0))
            _probe_expired_cooldown()
            time.sleep(POLL_INTERVAL_S)
    except Exception:
      # 等待期异常：runner 即将退出，回收自己的排队条目与心跳，绝不留死队头
      # 堵住严格 FIFO；异常本身上抛给调用方落 E_RUNNER_EXCEPTION 证据。
        _remove_run(run_id)
        heartbeat.unlink(missing_ok=True)
        raise

    backend, account = decision["backend"], decision["account"]
    delay = float(decision.get("plannedLaunchAt") or 0) - time.time()
    if delay > 0:
        time.sleep(delay)
    if cancel_requested():
        _remove_run(run_id)
        heartbeat.unlink(missing_ok=True)
        return {"state": "cancelled", "runId": run_id}
    try:
        try:
            _prepare_order(order, backend, account, run_dir)
            # 发车后心跳转执行态（不删除）：workflow 路径 run 目录没有
            # dispatch-runner.log，删掉心跳会让执行中节点被观察侧误报 queued。
            write_json(heartbeat, {"state": "running", "launchedAt": now_iso()})
            if on_launch is not None:
                on_launch()
            chain = execute(order)
        except Exception:
            # 订单补齐/看门狗挂接/执行层抛错都要回报结局并归还槽位（finally），
            # 再把异常原样上抛给 runner 落终态——不吞、不伪造成功。
            report_outcome(backend, account,
                           {"accepted": False, "dispatchState": "unknown",
                            "error_code": "E_RUNNER_EXCEPTION"})
            raise
        receipt = chain.get("receipt") if isinstance(chain, dict) else None
        report_outcome(backend, account,
                       receipt if isinstance(receipt, dict)
                       else (chain if isinstance(chain, dict) else {}))
        return chain
    finally:
        release_slot(run_id)
        heartbeat.unlink(missing_ok=True)  # 终态清理执行期心跳（观察侧只对无回执 run 读心跳）


def _prepare_order(order: dict, backend: str, account: str, run_dir: Path) -> None:
    """出槽补齐订单（launch 前最后一步）：backend/account + 项目规则 + 订单落盘
    + goal 存在时重渲染 prompt（routes.execute 从 promptFile 读全文）。再落
    selected-account.json（既有消费方只读 account 键，附 backend 供查询）。
    落盘失败直接上抛——半成品订单绝不能进 routes.execute。"""
    from . import dispatch_template, project_rules
    order["backend"] = backend
    order["account"] = account
    cwd = Path(order.get("cwd") or ".")
    rules = project_rules.path_for(cwd, backend)
    if rules.is_file() and not rules.is_symlink():
        order["projectInstructionsFile"] = rules.name
    write_json(run_dir / "order.json", order)
    goal = order.get("goal")
    if isinstance(goal, str) and goal.strip() and order.get("promptFile"):
        rendered = dispatch_template.render_dispatch_prompt(order)
        if rendered:
            Path(order["promptFile"]).write_text(rendered, encoding="utf-8")
    write_json(run_dir / "selected-account.json",
               {"backend": backend, "account": account, "selectedAt": now_iso()})


# ---------------------------------------------------------------------------
# 冷却到期复探（轮询循环内懒惰执行，网络探针在锁外、每 tick 至多一个账号）
# ---------------------------------------------------------------------------

def _probe_expired_cooldown() -> None:
    """冷却到期 → 静态探针（契约"冷却到期复探"路径）：每 tick 至多一个账号，
    网络探针在锁外执行；复探结果由 probe_account 落账（过→PROBING，
    不过→阶梯升级/额度重冷却）。"""
    now = time.time()
    target = None

    def _find(state: dict):
        nonlocal target
        for key in sorted(state["accountStates"]):
            row = state["accountStates"][key]
            if row.get("status") != "COOLDOWN":
                continue
            if row.get("cooldownKind") not in ("risk", "quota"):
                continue
            until = float(row.get("cooldownUntil") or 0)
            if until > now or float(row.get("lastProbeAt") or 0) > until:
                continue  # 未到期，或到期后已复探过
            backend, _, account = key.partition("/")
            target = (backend, account)
            return True
        return False

    _locked_read(_find)
    if target is not None:
        probe_account(target[0], target[1], on_pass="probing")


# ---------------------------------------------------------------------------
# 公共 API：结局回报（QUOTA / RISK / OK / BUSINESS 分类记账，绝不换模型）
# ---------------------------------------------------------------------------

def _parse_retry_epoch(denial) -> float | None:
    if denial is None:
        return None
    if isinstance(denial.retry_at, str):
        try:
            epoch = datetime.fromisoformat(denial.retry_at.replace("Z", "+00:00")).timestamp()
            if epoch > time.time():
                return float(epoch)
        except (ValueError, OverflowError, OSError):
            pass
    seconds = denial.retry_after_seconds
    if isinstance(seconds, (int, float)) and 0 < seconds < float("inf"):
        return time.time() + float(seconds)
    return None


def _all_models_exhausted(state: dict, backend: str, astate: dict, now: float) -> bool:
    try:
        from . import executor_policy
        ordered = executor_policy.ordered_models(executor_policy.read(backend))
    except (OSError, ValueError):
        return True  # 策略读不动 → 按全部耗尽处理（契约明文）
    if not ordered:
        return True  # 未配白名单：耗尽窗内的已用模型即无模型可用
    return all(not _model_available(astate, model, now) for model in ordered)


def _apply_quota(state: dict, backend: str, account: str, receipt: dict, denial) -> str:
    now = time.time()
    astate = _account_state(state, backend, account)
    reset_at = _parse_retry_epoch(denial) or (now + QUOTA_COOLDOWN_S)
    marks = {}
    model = (receipt.get("requestedModel")
             or (receipt.get("effectiveConfig") or {}).get("modelId") or "")
    if model:
        marks[contract.normalize_model_id(model)] = reset_at
    # rotation 在单次 run 内按模型序回落时，最终回执只携带最后一个模型——这里
    # 从 accountAttempts 补记本 run 内真实触发 Class A 额度耗尽的全部模型，
    # 否则 tier1 会把未补记模型当仍可用而反复空发。
    for attempt in receipt.get("accountAttempts") or []:
        if not isinstance(attempt, dict) or attempt.get("quotaKind") == "rate_limit":
            continue  # Class B 限流不是模型耗尽
        if attempt.get("error_code") != contract.QUOTA_EXHAUSTED:
            continue
        tried = (attempt.get("requestedModel")
                 or (attempt.get("effectiveConfig") or {}).get("modelId") or "")
        if tried:
            marks.setdefault(contract.normalize_model_id(tried), reset_at)
    for model_id, until in marks.items():
        astate.setdefault("exhaustedModels", {})[model_id] = until
    if _all_models_exhausted(state, backend, astate, now):
        known = [float(v) for v in (astate.get("exhaustedModels") or {}).values() if v]
        until = max([t for t in known if t > now], default=now + QUOTA_COOLDOWN_S)
        astate.update(status="COOLDOWN", cooldownKind="quota", cooldownUntil=until,
                      cooldownReason="所有已配模型额度均已耗尽", cooldownStep=0)
    return "QUOTA"


def _apply_risk(state: dict, backend: str, account: str, code) -> str:
    now = time.time()
    astate = _account_state(state, backend, account)
    anti = _scaffold_row(state["config"], backend)["antiRiskControl"]
    if astate.get("probingInflight"):
        astate["probingInflight"] = False  # 探测任务已收口（各分支通用）
    if not anti:
        if code in AUTH_ERROR_CODES:
            # 仅明确鉴权彻底失效标不可用/需重登；其余风险码不记账（rotation 侧自避）。
            astate.update(status="COOLDOWN", cooldownKind="auth",
                          cooldownUntil=now + AUTH_COOLDOWN_S,
                          cooldownReason="鉴权失效需重新登录", cooldownStep=0)
        return "RISK"
    if astate.get("status") == "PROBING":
        # 冷却复探未通过：阶梯立即上探一级（step0 的 7m 已服完）。
        step = min(3, int(astate.get("cooldownStep") or 0) + 1)
        astate.update(status="COOLDOWN", cooldownKind="risk", cooldownStep=step,
                      cooldownUntil=now + COOLDOWN_STEPS_S[step],
                      cooldownReason="冷却复探未通过，风险控制冷却升级（%s）"
                                     % _format_step(step))
        return "RISK"
    streak = int(astate.get("consecutiveRiskFailures") or 0) + 1
    astate["consecutiveRiskFailures"] = streak
    if streak >= RISK_STREAK_TO_COOL:
        astate.update(status="COOLDOWN", cooldownKind="risk",
                      cooldownUntil=now + COOLDOWN_STEPS_S[0],
                      cooldownReason="连续 %d 次风险失败进入冷却（%s）"
                                     % (streak, _format_step(0)))
    return "RISK"


def _apply_ok(state: dict, backend: str, account: str, receipt: dict) -> str:
    astate = _account_state(state, backend, account)
    if astate.get("probingInflight"):
        astate["probingInflight"] = False  # 探测任务已收口（各分支通用）
    # 有效产出只有两种：受理成功 / 非空真实回复。native_session_id 只证明会话
    # 曾建立，普通业务失败的回执也带它——计入会让 PROBING 试探期因普通失败
    # 提前转正。
    effective = (receipt.get("accepted") is True
                 or isinstance(receipt.get("reply"), str) and bool(receipt.get("reply").strip()))
    if effective:
        astate["consecutiveRiskFailures"] = 0
        astate["cooldownStep"] = 0
        if astate.get("status") == "PROBING":
            astate["status"] = "ACTIVE"  # 探测通过转正，全部副本位恢复
            astate["probingInflight"] = False
    return "OK" if receipt.get("accepted") is True else "BUSINESS"


def report_outcome(backend, account, receipt) -> str:
    """执行结局分类记账（锁内，纯状态变更）：QUOTA 记模型耗尽窗与全耗尽冷却；
    RISK 记连击/复探升级/鉴权失效；OK/BUSINESS 零风险处理（有效产出才清零计数、
    探测转正）。绝不改派模型/执行者。返回分类字符串。"""
    if not isinstance(receipt, dict):
        receipt = {}
    code = receipt.get("error_code")
    # include_observed=True：发送后观测到的额度回执（quotaObserved=True）携带上游
    # 精确 retryAt，必须据此记账而非落 24h 兜底（与 rotation 消费口径一致）。
    denial = contract.QuotaDenial.from_receipt(receipt, include_observed=True)
    # Class B（429/限流）先于额度耗尽判定：即使回执把 rate_limit 与 QUOTA_EXHAUSTED
    # 码同发，也绝不把限流记成模型 24h 额度耗尽（那会让 Class B 阶梯不可达）。
    rate_limited = ((denial is not None and denial.kind in ("rate_limit", "rate_limited"))
                    or receipt.get("quotaKind") == "rate_limit"
                    or code in RISK_ERROR_CODES
                    or (type(receipt.get("httpStatus")) is int
                        and receipt["httpStatus"] in RISK_HTTP_CODES))
    if rate_limited:
        return _mutate(lambda state: _apply_risk(state, str(backend), str(account), code))
    if (denial is not None and denial.kind == "exhausted") or code == contract.QUOTA_EXHAUSTED:
        return _mutate(lambda state: _apply_quota(state, str(backend), str(account), receipt, denial))
    return _mutate(lambda state: _apply_ok(state, str(backend), str(account), receipt))


def release_slot(run_id: str) -> bool:
    """归还槽位；PROBING 账号若结局尚未回报（probingInflight 仍 True）则归还探测位。"""

    def _fn(state: dict) -> bool:
        dropped = [s for s in state["activeSlots"] if s.get("runId") == run_id]
        if not dropped:
            return False
        state["activeSlots"] = [s for s in state["activeSlots"] if s.get("runId") != run_id]
        for slot in dropped:
            astate = state["accountStates"].get(_account_key(slot["backend"], slot["account"]))
            if astate is not None and astate.get("status") == "PROBING" \
                    and astate.get("probingInflight"):
                astate["probingInflight"] = False
        return True
    return _mutate(_fn)


# ---------------------------------------------------------------------------
# 公共 API：Tier-2 探针（面板测试 / 冷却到期复探共用）
# ---------------------------------------------------------------------------

_PASS_STATUSES = frozenset({"authenticated", "observed"})
_AUTH_STATUSES = frozenset({"authentication_required", "identity_unknown", "unavailable"})
_QUOTA_STATUSES = frozenset({"quota_exhausted", "no_plan"})


def _interpret_probe(value: dict) -> dict:
    """探针结果判读：authenticated/observed(未耗尽)=pass；鉴权类=auth fail；
    额度类=quota fail；其余一律 fail-closed（不记账冷却，只留探针证据）。"""
    status = value.get("status")
    if status in _PASS_STATUSES:
        if status == "observed" and value.get("exhausted") is True:
            return {"ok": False, "kind": "quota", "status": status,
                    "reason": "额度观测已耗尽", "detail": value}
        return {"ok": True, "kind": None, "status": status, "reason": None, "detail": value}
    if status in _AUTH_STATUSES:
        return {"ok": False, "kind": "auth", "status": status,
                "reason": "鉴权失效（%s）" % (value.get("reason") or status), "detail": value}
    if status in _QUOTA_STATUSES:
        return {"ok": False, "kind": "quota", "status": status,
                "reason": "额度不可用（%s）" % (value.get("reason") or status), "detail": value}
    return {"ok": False, "kind": None, "status": str(status),
            "reason": "探针结果不可判读（fail-closed）：%s" % (value.get("reason") or status),
            "detail": value}


def probe_account(backend, account, *, on_pass: str = "active") -> dict:
    """Tier-2 探针（网络在锁外，写状态在锁内）：适配器 quota 能力优先，无则按
    installed 判 authenticated/install_missing。on_pass="probing" 供冷却到期复探
    （转 PROBING 出 1 个探测位）；缺省 "active" 供面板显式测试（转 ACTIVE 清零计数）。"""
    from .backends import get_backend
    from . import recipes
    backend, account = str(backend), str(account)
    adapter = get_backend(backend)
    entry = next((e for e in recipes.account_pool(backend, include_disabled=True)
                  if str(e.get("account")) == account), None)
    if entry is None:
        outcome = {"ok": False, "kind": None, "status": "missing",
                   "reason": "账号不在账号池中", "detail": {}}
    else:
        try:
            value = adapter.quota(entry) if adapter.quota is not None else (
                {"status": "authenticated"} if adapter.installed()
                else {"status": "install_missing"})
        except (OSError, ValueError) as exc:
            value = {"status": "unknown", "reason": "%s: %s" % (type(exc).__name__, exc)}
        outcome = _interpret_probe(value if isinstance(value, dict) else {})

    def _fn(state: dict) -> dict:
        astate = _account_state(state, backend, account)
        now = time.time()
        astate["lastProbeAt"] = now
        astate["lastProbeOk"] = bool(outcome["ok"])
        astate["lastProbeDetail"] = outcome["detail"] if isinstance(outcome["detail"], dict) else {}
        if outcome["ok"]:
            astate["status"] = "ACTIVE" if on_pass == "active" else "PROBING"
            astate["probingInflight"] = False
            if on_pass == "active":
                astate["consecutiveRiskFailures"] = 0
                astate["cooldownStep"] = 0
                astate["cooldownKind"] = None
                astate["cooldownUntil"] = 0.0
                astate["cooldownReason"] = ""
        elif outcome["kind"] == "auth":
            astate.update(status="COOLDOWN", cooldownKind="auth",
                          cooldownUntil=now + AUTH_COOLDOWN_S,
                          cooldownReason="探针判定鉴权失效需重新登录", cooldownStep=0)
        elif outcome["kind"] == "quota":
            model = outcome["detail"].get("model") or outcome["detail"].get("quotaModel")
            if isinstance(model, str) and model.strip():
                astate.setdefault("exhaustedModels", {})[contract.normalize_model_id(model)] = \
                    now + QUOTA_COOLDOWN_S
            astate.update(status="COOLDOWN", cooldownKind="quota",
                          cooldownUntil=now + QUOTA_COOLDOWN_S,
                          cooldownReason="探针判定额度不可用（%s）" % (outcome["reason"] or "quota"),
                          cooldownStep=0)
        # kind None（不可判读/缺账号）：只留探针证据，不改状态；但若账号原本处于
        # 已到期的 COOLDOWN，必须重臂一个短重试窗——否则 lastProbeAt > cooldownUntil
        # 的复探闸会永久挡住到期复探，账号变僵尸冷却、snapshot 报一个过去的恢复时刻。
        if (outcome["kind"] is None and astate.get("status") == "COOLDOWN"
                and now >= float(astate.get("cooldownUntil") or 0)):
            astate["cooldownUntil"] = now + PROBE_RETRY_S
        return {**outcome, "backend": backend, "account": account,
                "probedAt": now_iso(),
                "accountStatus": astate.get("status")}
    return _mutate(_fn)


def clear_cooldown(backend, account) -> dict:
    """解除冷却（面板）：清零风险计数/阶梯/冷却窗后立即复探，返回探针结果
    （探针不过会重新进入对应冷却——如实呈现，不伪造可用）。"""
    backend, account = str(backend), str(account)

    def _fn(state: dict) -> None:
        astate = _account_state(state, backend, account)
        astate.update(status="ACTIVE", consecutiveRiskFailures=0, cooldownStep=0,
                      cooldownKind=None, cooldownUntil=0.0, cooldownReason="",
                      probingInflight=False)
    _mutate(_fn)
    return probe_account(backend, account, on_pass="active")


# ---------------------------------------------------------------------------
# Tier-2 启动探针（任务书 B.2.2"启动时"触发位：首次队列触点后台触发）
# ---------------------------------------------------------------------------

_startup_probe_armed = False


def _maybe_startup_probe() -> None:
    """每进程至多发起一次，全局按 STARTUP_PROBE_INTERVAL_S 限频。仅补探"从未有
    探针证据"（lastProbeAt=0）的 ACTIVE 账号——已探账号与冷却到期复探各有专门
    路径，启动探针不越权改写。网络探测全部在锁外后台线程执行，绝不阻塞调用方，
    也绝不发送真实推理请求。"""
    global _startup_probe_armed
    if _startup_probe_armed:
        return
    _startup_probe_armed = True

    def _worker() -> None:
        def _gate(state: dict):
            now = time.time()
            if now - float(state.get("startupProbeAt") or 0) < STARTUP_PROBE_INTERVAL_S:
                return []
            state["startupProbeAt"] = now
            targets = []
            for backend in _cli_backends():
                try:
                    pool = _pool(backend)
                except (OSError, ValueError):
                    continue  # 池损坏由派工/面板路径显式暴露，启动探针不重复炸
                for entry in pool:
                    astate = _account_view(state, backend, str(entry["account"]))
                    if (astate.get("status") or "ACTIVE") != "ACTIVE":
                        continue
                    if not astate.get("lastProbeAt"):
                        targets.append((backend, str(entry["account"])))
            return targets
        try:
            targets = _mutate(_gate)
        except (OSError, ValueError):
            return  # 状态损坏由读写主路径显式暴露
        for backend, account in targets:
            probe_account(backend, account, on_pass="active")

    threading.Thread(target=_worker, name="guanjia-startup-probe", daemon=True).start()


# ---------------------------------------------------------------------------
# 公共 API：面板总览（只读）
# ---------------------------------------------------------------------------

def queue_overview() -> dict:
    state = _read_state()
    now = time.time()
    rows = []
    for backend in _cli_backends():
        try:
            pool = _pool(backend, include_disabled=True)
        except (OSError, ValueError):
            pool = []  # 池文件损坏时总览降级为空行（面板只读视图，不炸面板）；
            # 精确错误由派工/探针路径 fail-fast 带出。
        for entry in pool:
            account = str(entry.get("account"))
            astate = state["accountStates"].get(_account_key(backend, account)) or {}
            status = astate.get("status") or "ACTIVE"
            until = float(astate.get("cooldownUntil") or 0)
            exhausted = sorted((astate.get("exhaustedModels") or {}).keys())
            rows.append({
                "backend": backend, "account": account,
                "enabled": entry.get("enabled") is not False,
                "status": status,
                "cooldownUntil": _format_epoch(until) if until > now else None,
                "cooldownRemainingS": int(until - now) if until > now else 0,
                "cooldownReason": str(astate.get("cooldownReason") or ""),
                "consecutiveRiskFailures": int(astate.get("consecutiveRiskFailures") or 0),
                "exhaustedModels": exhausted,
                "lastProbeOk": astate.get("lastProbeOk"),
                "inFlight": _slot_inflight(state, backend, account)})
    return {"schema": SCHEMA, "config": config_read(),
            "activeSlots": len(state["activeSlots"]),
            "queuedTasks": len(state["pendingQueue"]),
            "pendingQueue": [{"runId": e.get("runId"), "seq": e.get("seq"),
                              "pinnedBackend": e.get("pinnedBackend"),
                              "pinnedAccount": e.get("pinnedAccount"),
                              "createdAt": _format_epoch(e.get("createdAt") or 0)}
                             for e in state["pendingQueue"]],
            "accounts": rows}


def _format_step(step: int) -> str:
    seconds = COOLDOWN_STEPS_S[max(0, min(3, int(step)))]
    return "%d 分钟" % (seconds // 60) if seconds < 86400 else "1 天"


def _format_epoch(moment: float) -> str | None:
    from .accounts import format_time
    return format_time(moment)
