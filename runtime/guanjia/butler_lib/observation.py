# -*- coding: utf-8 -*-
"""run 活性与预期产物的只读观测单一权威。

guanjia_result/wait 的 observation 块与完成监视的活性检查（watch_hidden）
都从本模块派生，不建第二套状态机。观察失联≠失败：本模块只报告证据
（心跳新鲜度/产物落盘），绝不改判终态——终态权威仍在派生链
（derive_public_result / _result_status）。
"""
from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path

from . import managed_cli, runs_gc
from .accounts import format_time
from .dispatch_contract import (
    FAILED, NOT_SENT, LATE_RESULT_SUFFIX,
    WATCHDOG_TIMEOUT_CODES, settlement_state)
from .path_security import scoped_file
from .recovery import RUNNER_PID_FILENAME

# 宽限窗按可观察证据的密度定档：native-turn 逐事件落盘、心跳密集，
# 窗口可收紧；仅有 runner 日志可观察时日志稀疏，窗口须放宽。改动这两个
# 阈值会直接改变 observation_unknown 的判定面，不得随手调整。
NATIVE_GRACE_SECONDS = 12
LOG_GRACE_SECONDS = 70
# 活性提醒阈值：只触发提醒/引导核实，不参与任何终态或状态改判。原生 CLI 的
# 轮次上限与心跳密度差别很大（CLI 长思考常 >5 分钟无帧），单一阈值必然误报
# 或漏报，故按后端定档；STALL_SECONDS 只是未知后端的缺省值。
# 环境变量 GUANJIA_STALL_SECONDS 全局覆盖（去抖/压测用）。
STALL_SECONDS = 180
# headline 诚实措辞阈值：静默超过它就不再只说"可能仍在执行"。
# 与状态判定宽限（12/70）和提醒阈值是三件事，不得混用。
SILENCE_WORDING_SECONDS = 60
# 监视侧轮询间隔约定值：活性提醒无需秒级精度，高频扫盘徒增成本。
CHECK_INTERVAL_SECONDS = 20

# 原生已 completed/cancelled 的收尾阶段不算失联——只收在途态。
_STALL_STATES = ("running", "unknown", "cancel_requested")

# ---------------------------------------------------------------------------
# 统一派工队列的排队态识别（只读）：run 目录内 queue-state.json 心跳由
# dispatch_queue.run_queued 每 2s 落盘（{"state":"queued","position","updatedAt"}）。
# 新鲜（<10 分钟）→ runnerState=queued；过期/缺失/损坏 → 按既有逻辑判
# （runner 日志/失联），绝不把过期排队当作仍在排队。
# ---------------------------------------------------------------------------
QUEUE_HEARTBEAT_FILENAME = "queue-state.json"
QUEUE_HEARTBEAT_FRESH_SECONDS = 600.0


def queue_wait(run_dir: Path, *, now: float | None = None) -> dict | None:
    """排队心跳证据（只读）：新鲜 → {"state","position","ageSeconds"}；缺失/过期/
    无时间证据 → None（调用方按既有 running/lost 语义继续判定）。"""
    hb = managed_cli.read(Path(run_dir) / QUEUE_HEARTBEAT_FILENAME)
    if not hb or hb.get("state") != "queued":
        return None
    now = time.time() if now is None else now
    epoch = None
    updated = hb.get("updatedAt")
    if isinstance(updated, str):
        try:
            moment = datetime.fromisoformat(updated)
            epoch = moment.timestamp() if moment.tzinfo else None
        except ValueError:
            epoch = None
    if epoch is None:
        try:
            epoch = (Path(run_dir) / QUEUE_HEARTBEAT_FILENAME).stat().st_mtime
        except OSError:
            return None
    age = now - epoch
    if not 0 <= age <= QUEUE_HEARTBEAT_FRESH_SECONDS:
        return None
    position = hb.get("position")
    return {"state": "queued", "position": int(position) if isinstance(position, int) else 0,
            "ageSeconds": int(age)}


# ---------------------------------------------------------------------------
# 迟到正常结果（.normal）只读解析：看门狗超时产物不是真实终态，合法
# .normal 才是。全部只读，晋升落盘在 recovery.promote_late_normal。
# ---------------------------------------------------------------------------

def read_chain(run_dir) -> dict:
    """读 chain-result.json（缺/坏 → {}；兼容 legacy chain-result-*.json）。"""
    run_dir = Path(run_dir)
    chain = managed_cli.read(run_dir / "chain-result.json")
    if chain:
        return chain
    for legacy in sorted(run_dir.glob("chain-result-*.json")):
        chain = managed_cli.read(legacy)
        if chain:
            return chain
    return {}


def read_late_chain(run_dir) -> dict:
    """读迟到正常结果 chain-result.json.normal（缺/坏 → {}）。"""
    return managed_cli.read(Path(run_dir) / ("chain-result.json" + LATE_RESULT_SUFFIX))


def is_watchdog_timeout_chain(chain: dict) -> bool:
    """chain 是否为看门狗超时产物（可被子集匹配，不要求完整 timeout 块）。"""
    if not isinstance(chain, dict):
        return False
    codes = {chain.get("error"), chain.get("error_code"),
             (chain.get("receipt") or {}).get("error_code")
             if isinstance(chain.get("receipt"), dict) else None}
    if any(code in WATCHDOG_TIMEOUT_CODES for code in codes):
        return True
    return isinstance(chain.get("timeout"), dict)


def is_valid_late_chain(chain: dict) -> bool:
    """迟到结果是否为合法终态：非空、有效 order+receipt、非坏损、确有终态。"""
    if not isinstance(chain, dict) or not chain:
        return False
    if chain.get("needs_review") or chain.get("error") in (
            "E_RUNNER_EXCEPTION", "E_RUNNER_BAD_CHAIN"):
        return False
    order = chain.get("order")
    receipt = chain.get("receipt")
    if not isinstance(order, dict) or not order.get("runId"):
        return False
    if not isinstance(receipt, dict) or not ("accepted" in receipt or "dispatchState" in receipt):
        return False
    return (receipt.get("accepted") is True
            or settlement_state(receipt) is not None)


def resolve_effective_chain(run_dir) -> dict:
    """只读返回真实终态：合法 .normal 且当前链为看门狗超时（或缺失）时以
    .normal 为准并附审计字段；否则原样返回当前链。永不写盘、完全幂等。"""
    run_dir = Path(run_dir)
    chain = read_chain(run_dir)
    late = read_late_chain(run_dir)
    if not is_valid_late_chain(late) or not (is_watchdog_timeout_chain(chain) or not chain):
        return chain
    timeout_at = (chain.get("finishedAt")
                  or (chain.get("timeout") or {}).get("at")
                  or (chain.get("processCleanup") or {}).get("at"))
    if not timeout_at:
        try:
            timeout_at = time.strftime("%Y-%m-%dT%H:%M:%S",
                                       time.localtime((run_dir / "chain-result.json").stat().st_mtime))
        except OSError:
            timeout_at = None
    effective = {**late, "lateCompleted": True, "supersedesTimeout": True,
                 "originalTimeoutAt": timeout_at}
  # 续聊句柄从迟到结果显式恢复（continueFrom 读 chain.receipt / 顶层两种拼写）。
    receipt = effective.get("receipt") or {}
    sid = (effective.get("native_session_id") or receipt.get("native_session_id")
           or receipt.get("nativeSessionId"))
    if sid and not effective.get("nativeSessionId"):
        effective["nativeSessionId"] = sid
    for key in ("turnCount", "round"):
        if key in receipt and key not in effective:
            effective[key] = receipt[key]
    return effective


def stall_seconds(backend=None) -> float:
    """该后端的失联提醒阈值（秒）：环境变量 > 适配器能力字段 > 缺省。
    晚绑定 backends 注册表（observation 被 backends 的适配器间接依赖，
    模块级 import 会成环），未注册后端按缺省，不凭空猜档位。"""
    raw = os.environ.get("GUANJIA_STALL_SECONDS", "").strip()
    if raw:
        try:
            override = float(raw)
        except ValueError:
            override = 0.0
        if override > 0:
            return int(override) if override.is_integer() else override
    name = str(backend or "").strip().lower()
    if not name:
        return STALL_SECONDS
    try:
        from .backends import get_backend
        adapter = get_backend(name)
    except (KeyError, ImportError):
        return STALL_SECONDS
    value = getattr(adapter, "stall_seconds", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return STALL_SECONDS
    return value


def runner_state(run_dir: Path, order: dict, chain_present: bool, *,
                 now: float | None = None) -> str:
    """runner 观察态（finished/not_started/queued/running/observation_unknown）。
    只看落盘痕迹与 mtime 新鲜度，绝不读内容定终态；超窗仅是观察失联，
    执行进程可能仍活着。排队心跳新鲜时优先报 queued（此时无活动证据文件
    属正常排队，不是 not_started/running）；发车后心跳转 running（workflow
    等无 runner 日志路径据此与排队区分，running/失联由 pid 证据裁决）。"""
    log_path = run_dir / "dispatch-runner.log"
    if chain_present:
        return "finished"
    if queue_wait(run_dir, now=now) is not None:
        return "queued"
    hb = managed_cli.read(Path(run_dir) / QUEUE_HEARTBEAT_FILENAME)
    launched = bool(hb) and hb.get("state") == "running"
    if not log_path.is_file() and not launched:
        return "not_started"
    state = "running"
    if order.get("managedSession"):
        native_path = run_dir / "native-turn.json"
        native_turn = managed_cli.read(native_path)
        observed = native_path if native_turn else log_path
        grace = NATIVE_GRACE_SECONDS if native_turn else LOG_GRACE_SECONDS
        try:
            if (time.time() if now is None else now) - observed.stat().st_mtime > grace:
                state = "observation_unknown"
        except FileNotFoundError:
            pass
    return state


def heartbeat(run_dir: Path, order: dict, *, now: float | None = None) -> dict:
    """原生心跳与 runner 日志的新鲜度证据（只读，缺失一律 None 不炸）。"""
    now = time.time() if now is None else now
    native_path = run_dir / "native-turn.json"
    native = managed_cli.read(native_path)
    present = native_path.is_file()
    state = native.get("state")
    epoch = None
    if present:
        updated = native.get("updatedAt")
        if isinstance(updated, (int, float)):
            epoch = float(updated)
        else:
            try:
                epoch = native_path.stat().st_mtime
            except OSError:
                epoch = None
    log_age = None
    try:
        log_age = int(now - (run_dir / "dispatch-runner.log").stat().st_mtime)
    except OSError:
        pass
    return {"nativeTurnPresent": present,
            "nativeState": state if isinstance(state, str) else None,
            "lastNativeTurnAt": format_time(epoch),
            "nativeTurnAgeSeconds": int(now - epoch) if epoch is not None else None,
            "runnerLogAgeSeconds": log_age}


def artifact_evidence(run_dir: Path, order: dict) -> list:
    """预期产物落盘证据。路径解析委托 path_security.scoped_file（与
    acceptance.accept_order 同一规则）——观测与验收必须看同一批文件，
    否则"已落盘"引导会指向验收不认的路径。单项 OSError 降级不炸整体。"""
    expected = order.get("expectedArtifacts") or []
    if not expected:
        return []
    cwd = str(order.get("cwd") or ".")
    out = []
    for ea in expected:
        raw = ea.get("path") if isinstance(ea, dict) else None
        if not isinstance(raw, str) or not raw:
            continue
        fp = scoped_file(raw, cwd)
        try:
            exists = fp.is_file()
            size = fp.stat().st_size if exists else None
        except OSError:
            exists, size = False, None
        out.append({"path": str(fp), "exists": exists, "bytes": size})
    return out


def _artifact_block(run_dir: Path, order: dict) -> dict:
    """未声明预期产物时不附键——无声明的 run 不该出现空产物清单噪音。"""
    if not order.get("expectedArtifacts"):
        return {}
    items = artifact_evidence(run_dir, order)
    return {"artifacts": items,
            "artifactsPresent": any(i["exists"] and (i["bytes"] or 0) > 0 for i in items)}


def _stalled(order: dict, hb: dict, chain_present: bool) -> bool:
    """失联提醒判定（snapshot 与 liveness 共用，防两处漂移）：结果已落盘
    （chain_present）或原生已定态的收尾阶段都不算失联。阈值按后端定档。"""
    age = hb["nativeTurnAgeSeconds"]
    return bool(order.get("managedSession") and hb["nativeTurnPresent"]
                and hb["nativeState"] in _STALL_STATES
                and age is not None and age > stall_seconds(order.get("backend"))
                and not chain_present)


def snapshot(run_dir: Path, order: dict, *, chain_present: bool, result_ready: bool,
             now: float | None = None) -> dict:
    """查询侧 observation 块：活性 + 心跳 + 产物证据 + 用户引导。
    guidance 只在有可行动事实时附键（排队等待 / 产物已落盘 / 心跳静默超窗）。"""
    hb = heartbeat(run_dir, order, now=now)
    out = {"runnerState": runner_state(run_dir, order, chain_present, now=now),
           "resultReady": result_ready, **hb,
           "stalled": _stalled(order, hb, chain_present)}
    wait = queue_wait(run_dir, now=now)
    if wait is not None:
        out["queueWait"] = wait
        out["guidance"] = ("任务在统一派工队列中排队（第 %d 位），等待可用账号/并发槽位，"
                           "runner 正常存活；不要取消或重派，继续查询同一 runId 即可。"
                           % wait["position"])
    out.update(_artifact_block(run_dir, order))
    if out.get("artifactsPresent"):
        out["guidance"] = "预期产物已落盘（见 observation.artifacts），可直接验收已有产物或仅补跑缺失部分，不要整单重派。"
    elif out["stalled"]:
        out["guidance"] = (f"原生心跳已静默 {hb['nativeTurnAgeSeconds']} 秒，执行进程可能已中断；"
                           "用 guanjia_observe_lost 核实失联证据后再决定接管，不要盲目重派。")
    return out


def liveness(run_dir: Path, order: dict, *, now: float | None = None) -> dict | None:
    """监视侧活性检查：非 managed 或 native-turn 未落盘 → None（启动阶段
    不打扰）。chain_present 以 chain-result.json 或 receipt.json 任一在案
    为准——两者都是结果已定态的落盘证据。"""
    if not order.get("managedSession") or not (run_dir / "native-turn.json").is_file():
        return None
    chain_present = ((run_dir / "chain-result.json").is_file()
                     or (run_dir / "receipt.json").is_file())
    hb = heartbeat(run_dir, order, now=now)
    evidence = {"nativeTurnAgeSeconds": hb["nativeTurnAgeSeconds"],
                "lastNativeTurnAt": hb["lastNativeTurnAt"],
                "nativeState": hb["nativeState"]}
    evidence.update(_artifact_block(run_dir, order))
    return {"stalled": _stalled(order, hb, chain_present), "evidence": evidence}


# ---------------------------------------------------------------------------
# 账号在飞统计（统一观测口径）
# ---------------------------------------------------------------------------
IN_FLIGHT_STALE_HOURS = 24


def in_flight_verdict(run_dir: Path, order: dict | None = None,
                      receipt: dict | None = None, *, now: float | None = None) -> dict:
    """在飞判定单一权威（查询视图与计数共用），reason 供呈现核对。

    reason 语义：facts_failed=回执已由 facts 定态为
    failed/not_sent；dead_runner=runner.pid 确认已死；aged=目录静默超 24h；
    stale=chain-result 或终态复读（旧账已定）。在飞 → reason 省略。
    grade 为在飞证据分级（status 无 cwd 时据此区分两类记录）：slot=有
    活进程/在途回执的真正占槽；pending=仅有订单与新鲜 mtime、缺少执行
    证据的待确认历史记录；settled=已定态/僵尸，不占槽。
    """
    run_dir = Path(run_dir)
    now = time.time() if now is None else now
    if (run_dir / "chain-result.json").is_file():
        return {"inFlight": False, "reason": "stale", "grade": "settled"}
    if order is None:
        order = managed_cli.read(run_dir / "order.json")
    order = order if isinstance(order, dict) else {}
    if receipt is None:
        receipt = managed_cli.read(run_dir / "receipt.json")
    settled = settlement_state(receipt)
    if settled is not None:
        return {"inFlight": False, "grade": "settled",
                "reason": "facts_failed" if settled in (FAILED, NOT_SENT) else "stale"}
    has_pid = (run_dir / RUNNER_PID_FILENAME).is_file()
    if has_pid and runs_gc.runner_pid_dead(run_dir, None):
        return {"inFlight": False, "reason": "dead_runner", "grade": "settled"}
    try:
        if now - run_dir.stat().st_mtime >= IN_FLIGHT_STALE_HOURS * 3600:
            return {"inFlight": False, "reason": "aged", "grade": "settled"}
    except OSError:
        return {"inFlight": False, "reason": "aged", "grade": "settled"}
    # 在飞但缺少执行证据（无 runner、无回执）→ 待确认历史记录，不冒充真正占槽。
    grade = "slot" if has_pid or receipt else "pending"
    return {"inFlight": True, "reason": None, "grade": grade}


def is_in_flight(run_dir: Path, order: dict | None = None,
                 receipt: dict | None = None, now: float | None = None) -> bool:
    """该 run 是否仍计入账号在飞（查询侧复用同一判定，防第二套状态机）。"""
    return bool(in_flight_verdict(run_dir, order, receipt, now=now)["inFlight"])
