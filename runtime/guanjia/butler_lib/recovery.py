# -*- coding: utf-8 -*-
"""butler_lib.recovery — 故障恢复纯函数（对账 / 判停 / 失联观察 / 终态补账）。

核心纪律：
- 回执不明：journal 有账（routes.py check_duplicate_request 语义）而
  runs/<runId>/receipt.json 缺 → 回执不明；receipt 在案且带 accepted 字段 → 定态。
- 停止未确认：判停 = runner.pid 记录的 pid 已死 **且** 产物目录 mtime 冻结
  （≥N 分钟无新产物）双证据；两证据不齐 → 停止未确认，禁止重派任何修改同目录的
  替代执行者（fail-closed：pid 缺失/无法探活视为未确认）。
- 上浮：attempts≥2 → 上浮用户。

纪律：reconcile/guard 只读，不启动任何进程/GUI（tasklist 探活是唯一子进程，
仅在 psutil 不可用时调用）。失败证据不删：定态结果只报告，不改写 journal 与
receipt。写入口只有失联观察文件与有据终态补账（observation.json /
chain-result.json）；观察失联≠失败，绝不改判 failed。终态裁决与补账由本模块
单一入口提供，status/result/stop 不再各自扫树或各自拼判定。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime
from pathlib import Path

from . import dispatch_contract, process_identity, runtime_config
from .dispatch_contract import settlement_state as _settlement_state
from .path_security import scoped_file
from .storage import (STATE_FILENAME, file_lock,
                      read_journal as _read_journal, write_json as _write_json)
IN_FLIGHT_STATUSES = ("dispatched", "submitted")  # 两次 _save 之间的"回执不明"态
DEFAULT_QUIET_MINUTES = 5  # mtime 冻结默认观察窗

OBSERVATION_FILENAME = "observation.json"
CANCEL_REQUEST_FILENAME = "cancel-request.json"
TERMINAL_LOCK_FILENAME = ".terminal.lock"
RUNNER_PID_FILENAME = "runner.pid"
CANCEL_GRACE_SECONDS = 15  # 取消请求宽限：先给原生停止一轮时间，再按取消定态
E_CANCEL_UNCONFIRMED = "E_CANCEL_UNCONFIRMED"
E_RUN_STALLED = "E_RUN_STALLED"  # 静默收口（含死 pid 短静默）的失败终态码
REAP_STALE_HOURS = 24  # reap_stale_runs 的冻结阈值：无 pid 证据时静默超过它才允许补终态
# 死 pid 收口静默宽限：沿用 mtime 冻结观察窗（DEFAULT_QUIET_MINUTES）的语义——
# "目录连续 N 分钟无新产物"。取 5 分钟的理由：①死 pid 已有正向死亡证据，不必
# 等无 pid 通道的 24h（REAP_STALE_HOURS）那么久，僵尸当天即可解除；②5 分钟足以
# 跨过"刚探到死亡、runner 恰好正在补写回执"的窄竞态窗口（观察本身排除
# observation.json 自污染），比 24h 短一个量级；③与 observe_lost/guard_frozen
# 已有的冻结口径同值，不引入第三套静默常量。
DEAD_RUNNER_QUIET_MINUTES = DEFAULT_QUIET_MINUTES
DEAD_RUNNER_TERMINAL_REPAIR = "dead_runner_unconfirmed"
from .storage import RESERVED_RUNS_NAMES as _RESERVED_RUNS_NAMES

# ---------------------------------------------------------------------------
# 工具件（只读）
# ---------------------------------------------------------------------------

def _receipt(runs_root: Path, run_id: str):
    """读 runs/<runId>/receipt.json；缺/坏 → None。"""
    if not run_id:
        return None
    p = Path(runs_root) / str(run_id) / "receipt.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None

def _item(tid: str, run_id: str, request_id: str, detail: str) -> dict:
    return {"taskId": tid, "runId": run_id, "requestId": request_id, "detail": detail}

def _managed_read(path: Path) -> dict:
    """读 run 目录 JSON 文件（缺/坏 → {}，语义同 managed_cli.read，就地内联
    避免 recovery ↔ managed_cli 相互依赖）。"""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}

# ---------------------------------------------------------------------------
# 迟到正常结果晋升（唯一写入口，幂等）
# ---------------------------------------------------------------------------

def promote_late_normal(run_dir: Path) -> dict:
    """把合法 chain-result.json.normal 原子晋升为 chain-result.json，原超时留档
    .timeout.bak 并附审计字段。仅当前链是看门狗超时产物（或缺失）才晋升；
    已晋升/真实回执在案/迟到结果坏损一律不动。查询侧可安全反复调用。"""
    run_dir = Path(run_dir)
    from . import observation as _obs  # 晚绑定避免 observation ↔ recovery 循环导入
    run_id = run_dir.name
    chain_path = run_dir / "chain-result.json"
    late = _obs.read_late_chain(run_dir)
    if not late:
        return {"runId": run_id, "state": "no_late"}
    chain = _managed_read(chain_path)
    if chain.get("lateCompleted") is True:
        return {"runId": run_id, "state": "already_promoted"}
    if not _obs.is_valid_late_chain(late):
        return {"runId": run_id, "state": "invalid_late"}
    if not (chain and _obs.is_watchdog_timeout_chain(chain)) and chain:
        return {"runId": run_id, "state": "kept_settled"}
    with file_lock(run_dir / TERMINAL_LOCK_FILENAME):
        chain_now = _managed_read(chain_path)
        if chain_now.get("lateCompleted") is True:
            return {"runId": run_id, "state": "already_promoted"}
        if chain_now and not _obs.is_watchdog_timeout_chain(chain_now):
            return {"runId": run_id, "state": "kept_settled"}
        effective = _obs.resolve_effective_chain(run_dir)
        if not _obs.is_valid_late_chain(effective):
            return {"runId": run_id, "state": "invalid_late"}
        if chain_now:
            _write_json(run_dir / ("chain-result.json" + _obs.TIMEOUT_BACKUP_SUFFIX),
                        chain_now)
        _write_json(chain_path, effective)
    return {"runId": run_id, "state": "promoted", "chainFile": str(chain_path),
            "lateCompleted": True, "supersedesTimeout": True,
            "originalTimeoutAt": effective.get("originalTimeoutAt")}

# ---------------------------------------------------------------------------
# 1. reconcile：dispatched/submitted 任务按 runId 对账 runs_root（只读定态）
# ---------------------------------------------------------------------------

def reconcile(state_dir: Path, runs_root: Path, *, can_read_run=None) -> dict:
    """对 orchestrator-state.json 中 status ∈ {dispatched, submitted} 的任务定态。

    - receipt.json 在案且有 accepted 字段 → accepted=True 归 confirmed_done
      （附 receipt 文件字节 sha256 摘要），False 归 confirmed_failed；
    - journal 有账（journal 项 runId 匹配）而 receipt 缺/无 accepted 字段
      → unknown_missing_receipt；
    - journal 与 receipt 都无 → unknown_no_journal；
    - 任务缺 runId 时先用 journal（requestId+backend 反查）补 runId。
    状态文件不存在 → {"error": "E_NO_STATE"}（如实报告，不重建）。
    每项含 taskId/runId/requestId/detail。只读：不改状态、不写 journal。
    """
    state_dir = Path(state_dir)
    runs_root = Path(runs_root)
    sf = state_dir / STATE_FILENAME
    if not sf.exists():
        return {"error": "E_NO_STATE"}
    try:
        state = json.loads(sf.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"error": "E_BAD_STATE", "detail": "%s: %s" % (type(exc).__name__, exc)}
    tasks = state.get("tasks") or {}
    journal = _read_journal(runs_root)
    if can_read_run is not None:
        journal = [entry for entry in journal if can_read_run(entry.get("runId"))]
    out = {
        "confirmed_done": [],
        "confirmed_failed": [],
        "unknown_missing_receipt": [],
        "unknown_no_journal": [],
    }
    for tid in sorted(tasks):
        t = tasks.get(tid) or {}
        if t.get("status") not in IN_FLIGHT_STATUSES:
            continue
        run_id = str(t.get("runId") or "")
        if run_id and can_read_run is not None and not can_read_run(run_id):
            continue
        request_id = str(t.get("requestId") or "")
        backend = str(t.get("backend") or "")
  # runId 缺失 → journal 反查（requestId 优先，backend 可作辅助过滤）
        if not run_id and request_id:
            for e in journal:
                if e.get("requestId") != request_id:
                    continue
                if backend and e.get("backend") and e.get("backend") != backend:
                    continue
                run_id = str(e.get("runId") or "")
                if run_id:
                    break
        if not run_id:
  # 连账都无 → unknown_no_journal（有账但定位不出 runId 归 missing_receipt）
            if request_id and any(e.get("requestId") == request_id for e in journal):
                out["unknown_missing_receipt"].append(_item(
                    tid, "", request_id, "journal 有账但无法定位 runId/receipt"))
            else:
                out["unknown_no_journal"].append(_item(
                    tid, "", request_id, "journal 与 receipt 均无账"))
            continue
        receipt = _receipt(runs_root, run_id)
        if isinstance(receipt, dict) and "accepted" in receipt:
            raw = (Path(runs_root) / run_id / "receipt.json").read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            accepted = bool(receipt.get("accepted"))
            bucket = "confirmed_done" if accepted else "confirmed_failed"
            out[bucket].append(dict(
                _item(tid, run_id, request_id,
                      "receipt accepted=%s sha256=%s" % (accepted, digest)),
                receipt_sha256=digest))
            continue
  # 状态不可定：journal 有账与否分两类
        has_journal = any(str(e.get("runId") or "") == run_id for e in journal)
        if has_journal:
            detail = ("journal 有账但 receipt 缺失" if receipt is None
                      else "receipt 在案但无 accepted 字段")
            out["unknown_missing_receipt"].append(_item(tid, run_id, request_id, detail))
        else:
            out["unknown_no_journal"].append(_item(
                tid, run_id, request_id, "journal 与 receipt 均无账"))
    return out

# ---------------------------------------------------------------------------
# 2. guard_frozen：②号纪律（判停双证据）+ ①号查重语义
# ---------------------------------------------------------------------------

def _pid_alive(pid: int, pid_create_time: int | None = None) -> bool:
    """进程探活；有创建时间证据时同时核对 PID 身份（防 PID 复用）。

    无创建时间（旧 run/无法读取）回退为原来的 PID-only 探活；无法探活
    一律视为存活（fail-closed）。"""
    return process_identity.is_alive(int(pid), pid_create_time)

def _latest_mtime(target_dir: Path):
    """递归取目录内最新文件的 mtime（"无新文件"口径；目录自身 mtime
    受建目录动作污染，不计）。observation.json 及其原子写临时文件是本模块
    自己的观察落盘，必须排除——否则每次观察都在刷新"还有产出"，冻结判定
    永远不成立（自污染）。无文件或目录不存在 → None。"""
    target_dir = Path(target_dir)
    if not target_dir.exists():
        return None
    latest = None
    for root, _dirs, files in os.walk(target_dir):
        for name in files:
            if name == OBSERVATION_FILENAME or name.startswith("." + OBSERVATION_FILENAME + "."):
                continue
            try:
                mt = os.stat(os.path.join(root, name)).st_mtime
            except OSError:
                continue
            if latest is None or mt > latest:
                latest = mt
    return latest

def directory_frozen(target_dir: Path, quiet_minutes: int = DEFAULT_QUIET_MINUTES) -> bool:
    """目录 mtime 冻结判定（guard_frozen 双证据中 frozen 单证据判定的可复用纯函数）。

    - 递归最新文件 mtime 距今 ≥ quiet_minutes 分钟 → True（冻结）；
    - 目录不存在或无文件 → True（无新产物，视为冻结）。
    纯检查：只读 os.stat，绝不改目录。guard_frozen 复用本函数做 frozen 判定。
    """
    latest = _latest_mtime(Path(target_dir))
    if latest is None:
        return True
    return (time.time() - latest) >= quiet_minutes * 60

def directory_quiet_since(target_dir: Path, cutoff_epoch: float) -> bool:
    """目录自 cutoff_epoch 后无任何新文件（directory_frozen 的早退变体，
    排除口径同款：observation.json 及其原子写临时文件是本模块自己的观察
    落盘，排除以防自污染）。见到首个新文件立即返回 False——reap_stale_runs
    每次 status/result 都可能扫整棵 runs 树，全量 _latest_mtime 会把每个
    run 目录 stat 遍历完；早退让新鲜 run 的判定成本趋近一次命中。
    无文件或目录不存在 → True（视为静默）。"""
    target_dir = Path(target_dir)
    if not target_dir.is_dir():
        return True
    for root, _dirs, files in os.walk(target_dir):
        for name in files:
            if name == OBSERVATION_FILENAME or name.startswith("." + OBSERVATION_FILENAME + "."):
                continue
            try:
                if os.stat(os.path.join(root, name)).st_mtime > cutoff_epoch:
                    return False
            except OSError:
                continue
    return True

def guard_frozen(target_dir: Path, quiet_minutes: int = DEFAULT_QUIET_MINUTES,
                 pid: int | None = None, pid_create_time: int | None = None) -> dict:
    """②号纪律：停止确认 = runner.pid 记录的 pid 已死 **且** 目录 mtime 冻结，双证据。

    - pid_alive：有创建时间证据时按 (pid, createTime) 核对，防 PID 复用；
      无创建时间回退 PID-only；pid=None → None（证据缺失）；探活失败视为
      存活（fail-closed，不许借此确认判停）。
    - frozen：递归最新 mtime 距今 ≥ quiet_minutes 分钟；目录不存在视为冻结
      （无新产物）。
    - stopped：两证据齐（pid 不存活 且 frozen）才 True；不齐 → False
      （禁止重派修改同目录的替代执行者）。
    纯检查：只读 os.stat/tasklist，绝不杀进程、绝不改目录。
    """
    target_dir = Path(target_dir)
    if pid is None:
        pid_alive = None
        pid_note = "未提供 pid，pid 证据缺失"
    else:
        pid_alive = _pid_alive(int(pid), pid_create_time)
        pid_note = "pid=%s %s" % (pid, "存活" if pid_alive else "已消失")
    frozen = None
    latest = _latest_mtime(target_dir)  # 全树扫描只做这一次：directory_frozen 内部也遍历同一棵树，双扫白费
    if latest is None:
        frozen = True
        frozen_note = "目录不存在或无文件（视为无新产物，冻结）"
    else:
        quiet_sec = quiet_minutes * 60
        age = time.time() - latest
        frozen = age >= quiet_sec
        frozen_note = "最新 mtime 距今 %.0f 秒（阈值 %d 秒，%s）" % (
            age, quiet_sec, "冻结" if frozen else "未冻结")
    stopped = (pid_alive is False) and frozen
    if stopped:
        detail = "停止已确认：%s；%s" % (pid_note, frozen_note)
    else:
        detail = "停止未确认（双证据不齐，禁止重派修改同目录的替代执行者）：%s；%s" % (
            pid_note, frozen_note)
    return {"stopped": stopped, "pid_alive": pid_alive, "frozen": frozen, "detail": detail}

# ---------------------------------------------------------------------------
# 4. observe_lost：执行进程失联接管
# ---------------------------------------------------------------------------
# 不变量：观察失联 ≠ 失败。本函数永不产出 failed 判定、不改写 journal /
# receipt / orchestrator-state；"接管"只做两件事——按 guard_frozen 双证据把
# run 如实标记为 observed_lost（确认失联）或 observation_unknown（证据不齐，
# 继续恢复观察），并产出供主对话决定接管方式的恢复建议。观察结果落
# runs/<runId>/observation.json（新增证据文件，重复调用覆盖旧观察，失败证据不覆盖）。

OBSERVATION_SCHEMA = "butler-observation/1"
_OBSERVATION_EVIDENCE_FILES = ("chain-result.json", "native-io.log",
                               "native-turn.json", "dispatch-runner.log")

def _evidence_files(run_dir: Path) -> list:
    out = []
    for name in _OBSERVATION_EVIDENCE_FILES:
        p = run_dir / name
        if p.is_file():
            out.append({"file": name, "path": str(p),
                        "mtimeAgeSec": round(time.time() - p.stat().st_mtime, 1)})
    return out

def _recovery_advice(order: dict, pid_alive, run_dir: Path | None = None) -> list:
    """恢复建议（只建议不执行；主对话决定接管方式）。按 Backend 能力路由：
    网页 run（browser/journal.json 在案）续聊走 conversationId/targetId，
    绝不给 CLI-only 的 continueFrom/managedSession/managed ack 建议。"""
    advice = [
        "重连读取证据文件核实执行现状（按新鲜度优先）：chain-result.json / "
        "native-io.log / native-turn.json / dispatch-runner.log（在案清单见 evidenceFiles）",
    ]
    web_journal = Path(run_dir) / "browser" / "journal.json" if run_dir is not None else None
    is_web = web_journal is not None and web_journal.is_file()
    if is_web:
        ident = (_managed_read(web_journal).get("identity") or {})
        params = {"backend": order.get("backend"), "cwd": order.get("cwd")}
        if ident.get("chatUrl"):
            params["conversationId"] = ident["chatUrl"]
        if ident.get("targetId"):
            params["targetId"] = ident["targetId"]
        advice.append({
            "action": "web_continue",
            "note": "网页续聊同一已识别会话：guanjia_dispatch 携带 conversationId/targetId"
                    "（非 continueFrom/managedSession，网页无 managed ack）；只续聊不重发",
            "params": params,
        })
    elif order.get("managedSession"):
        advice.append({
            "action": "managed_reserve",
            "note": "原生管理会话可续聊：确认产物与日志现状后，用以下参数重连续聊"
                    "（guanjia_dispatch continueFrom=... 继承原生会话，不做全新派工）",
            "params": {
                "continueFrom": order.get("runId"),
                "ownerSessionId": order.get("ownerSessionId"),
                "backend": order.get("backend"),
                "cwd": order.get("cwd"),
                "managedSession": True,
            },
        })
    if pid_alive is not False:
        advice.append("执行进程证据不齐（pid 缺失或仍存活）：观察失联≠失败，禁止改判失败，"
                      "保持观察并稍后重跑 guanjia_observe_lost，或先用 guanjia_monitor "
                      "确认监视建立")
    else:
        advice.append("执行进程已消失且产物目录冻结（双证据齐）：可评估重派"
                      "；重派前先人工核对产物，避免覆盖已产出成果")
    return advice

def _freeze_target_dir(order: dict, run_dir: Path) -> Path:
    """冻结证据目录（判停/失联观察同一口径）：预期产物的父目录 → run 目录 →
    order.cwd。执行者真正在写产物的是产物目录，先看它；没有产物声明时 run
    目录已能反映 runner 是否还在写（observation.json 已在 _latest_mtime 排除，
    观察本身不会把目录"焐热"）；cwd 兜底只为旧记录。"""
    run_dir = Path(run_dir)
    cwd = Path(str(order.get("cwd") or run_dir))
    for item in order.get("expectedArtifacts") or []:
        raw = item.get("path") if isinstance(item, dict) else None
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            parent = scoped_file(raw, cwd).parent
            if parent.is_dir():
                return parent
        except (OSError, ValueError):
            continue
    if run_dir.is_dir():
        return run_dir
    return cwd


def _run_pid_identity(run_dir: Path) -> tuple[int | None, int | None]:
    """本轮执行进程 (pid, createTime)：唯一证据源 runner.pid（由 runner 启动时
    原子写入）。两者都没有时返回 (None, None)——调用方必须 fail-closed。"""
    meta = _managed_read(Path(run_dir) / RUNNER_PID_FILENAME)
    pid = meta.get("pid")
    create = meta.get("createTime")
    try:
        pid = int(pid) if pid is not None else None
    except (TypeError, ValueError):
        pid = None
    try:
        create = int(create) if create is not None else None
    except (TypeError, ValueError):
        create = None
    return pid, create


def runner_death_verdict(run_dir: Path) -> dict:
    """进程死亡裁决的单一证据门（只读探活，绝不杀进程）：

    - dead：pid 与 createTime 都在案，按 (pid, createTime) 身份核对确认原执行
      进程已消失（进程不在，或 pid 被复用但创建时间不符——process_identity
      语义下原进程同样已消失）；
    - alive / unknown：pid 存活、探活失败、或 createTime 缺失无法核对身份。
      一律 fail-closed 视为未被证死，禁止据此收口——创建时间缺失时裸 pid
      可能是复用进程，不能凭"当下 pid 不在/在"反推本轮 runner 的生死。

    本函数只回答"原执行进程是否确已消失"，不判断目录静默、不写任何文件。
    """
    run_dir = Path(run_dir)
    pid, create_time = _run_pid_identity(run_dir)
    if pid is None or create_time is None:
        return {
            "verdict": "unknown", "pid": pid, "createTime": create_time,
            "probeError": "no_pid" if pid is None else "no_create_time",
            "detail": ("无 pid 证据" if pid is None
                       else "runner.pid 缺 createTime：无法核对进程身份，fail-closed"),
        }
    try:
        alive = _pid_alive(pid, create_time)
    except Exception as exc:
        # 探活本身失败（非"探到死亡"）：fail-closed 视为未被证死。
        return {"verdict": "unknown", "pid": pid, "createTime": create_time,
                "probeError": "probe_error",
                "detail": "探活失败（fail-closed）：%s: %s" % (type(exc).__name__, exc)}
    return {
        "verdict": "alive" if alive else "dead",
        "pid": pid, "createTime": create_time, "probeError": None,
        "detail": "pid=%s 按 (pid, createTime) 核对：%s" % (
            pid, "仍存活" if alive else "原进程已消失"),
    }


def observe_lost(runs_root: Path, run_id: str, *,
                 quiet_minutes: int = DEFAULT_QUIET_MINUTES,
                 executor_pid: int | None = None) -> dict:
    """失联接管（只读定态 + 追加观察文件，绝不改判 failed）：
    - receipt 在案且有 accepted 字段 → 定态已闭环，E_ALREADY_SETTLED（不覆盖）；
    - order.json 缺失 → E_RUN_NOT_FOUND；
    - guard_frozen（pid 证据取 runner.pid，或调用方显式传 executor_pid；产物目录见
      _freeze_target_dir：预期产物父目录 → run 目录 → cwd）双证据判定：
      * pid 存活 → executor_alive（不写观察文件——执行者还在跑，无需接管）；
      * pid 消失 且 frozen → observed_lost（确认失联，写 observation.json）；
      * 其余（pid 缺失 / pid 消失但目录仍在产出）→ observation_unknown
        （证据不齐，写 observation.json，恢复观察）。
    返回观察记录 dict（含 evidence/recovery 建议）；写盘走 storage.write_json
    原子落盘，重复调用以最新一次观察为准（旧观察被覆盖，但 journal/receipt
    与任何失败证据永不被本函数触碰）。"""
    runs_root = Path(runs_root)
    run_dir = runs_root / str(run_id)
    order = _managed_read(run_dir / "order.json")
    if not order or order.get("runId") != str(run_id):
        return {"ok": False, "runId": str(run_id), "error": "E_RUN_NOT_FOUND",
                "detail": "runs/%s/order.json 缺失或 runId 不匹配" % run_id}
    receipt = _receipt(runs_root, run_id)
    if isinstance(receipt, dict) and "accepted" in receipt:
        return {"ok": False, "runId": str(run_id), "error": "E_ALREADY_SETTLED",
                "detail": ("回执在案（accepted=%s），定态已闭环，不做失联观察/接管"
                           % receipt.get("accepted")),
                "never_failed": True}
    pid, pid_create_time = _run_pid_identity(run_dir)
    if executor_pid is not None:
      # 调用方显式给 pid（无创建时间）：只信 pid 本身，createTime 不配对——
      # 显式 pid 与 runner 创建时间的组合没有共同来源，配了就是假身份。
        pid, pid_create_time = executor_pid, None
    target_dir = _freeze_target_dir(order, run_dir)
    guard = guard_frozen(target_dir, quiet_minutes=quiet_minutes,
                         pid=int(pid) if pid is not None else None,
                         pid_create_time=pid_create_time)  # PID 复用防护：Windows 下复用频繁，缺 createTime 会误判存活
    pid_alive = guard.get("pid_alive")
    if pid_alive is True:
        return {"ok": True, "runId": str(run_id), "status": "executor_alive",
                "detail": "执行进程仍存活（%s），无需接管" % guard.get("detail", ""),
                "evidence": guard, "never_failed": True}
    if pid_alive is False and guard.get("frozen"):
        status = "observed_lost"
    else:
        status = "observation_unknown"
    observation = {
        "schema": OBSERVATION_SCHEMA,
        "runId": str(run_id),
        "status": status,  # observed_lost | observation_unknown——永非 failed
        "observedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
                      + time.strftime("%z"),
        "evidence": dict(guard),
        "evidenceFiles": _evidence_files(run_dir),
        "recovery": _recovery_advice(order, pid_alive, run_dir),
        "never_failed": True,
        "note": "观察失联≠失败；本观察不改写 journal/receipt/orchestrator-state",
    }
    _write_json(run_dir / OBSERVATION_FILENAME, observation)
    return observation

# ---------------------------------------------------------------------------
# 5. repair_cancelled_terminal：取消请求过了宽限、进程确已消失 → 补写取消终态
# ---------------------------------------------------------------------------
# 问题：stop 之后 runner 已退出而没写回执，run 永久在飞（wait 永远 terminal=false）。
# 纪律：只有三证据齐（cancel-request 在案 + 已过宽限 + pid 确认消失）才写；
# pid 缺失/探活失败（fail-closed 视为存活）一律不写——绝不把在跑任务判成取消。
# 本函数绝不 taskkill/terminate/发信号：恢复只补账，不做执行。

def _iso_epoch(value):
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


def _iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()) + time.strftime("%z")


def cancel_request_info(run_dir: Path, *,
                        now: float | None = None) -> dict | None:
    """公开只读的取消请求证据：请求时间、宽限年龄、进程是否仍存活。

    返回 None 表示没有 cancel-request.json。进程 pid 缺失时 processAlive 为
    None（不能据此宣称已退出）；探活失败按存活处理。该函数只读，不补写终态。
    """
    request_path = Path(run_dir) / CANCEL_REQUEST_FILENAME
    if not request_path.is_file():
        return None
    request = _managed_read(request_path)
    requested = _iso_epoch(request.get("requestedAt"))
    if requested is None:
        try:
            requested = request_path.stat().st_mtime
        except OSError:
            requested = None
    current = time.time() if now is None else now
    age = max(0.0, current - requested) if requested is not None else None
    pid, create_time = _run_pid_identity(Path(run_dir))
    alive = _pid_alive(pid, create_time) if pid is not None else None
    return {
        "requestedAt": request.get("requestedAt"),
        "ageSeconds": round(age, 1) if age is not None else None,
        "graceSeconds": CANCEL_GRACE_SECONDS,
        "pid": pid,
        "createTime": create_time,
        "processAlive": alive,
        "probeError": "no_pid" if pid is None else None,
    }


def repair_cancelled_terminal(run_dir: Path, run_id: str, *,
                              grace_seconds: int = CANCEL_GRACE_SECONDS) -> dict:
    """取消定态补写（幂等，只写 chain-result.json）。

    返回 state：
    - settled：chain-result.json 或 receipt.json 已在案（含并发落账），不需要补；
    - not_requested：没有 cancel-request.json；
    - cancel_pending：取消请求未过宽限 / 请求时间不可判；
    - cancel_unknown_pid：runner.pid 无 pid，证据不足不补写；
    - cancel_pending_alive：pid 仍存活（或无权限探活，fail-closed），继续等原生停止；
    - repaired：已原子补写 E_CANCEL_UNCONFIRMED 取消终态。
    """
    run_dir = Path(run_dir)
    run_id = str(run_id)
    chain_path = run_dir / "chain-result.json"
    receipt_path = run_dir / "receipt.json"
    if chain_path.is_file() or receipt_path.is_file():
        return {"runId": run_id, "state": "settled",
                "detail": "chain-result.json 或 receipt.json 已在案，无需补写"}
    request_path = run_dir / CANCEL_REQUEST_FILENAME
    if not request_path.is_file():
        return {"runId": run_id, "state": "not_requested",
                "detail": "无 cancel-request.json（未请求停止）"}
    request = _managed_read(request_path)
    requested = _iso_epoch(request.get("requestedAt"))
    if requested is None:
        try:
            requested = request_path.stat().st_mtime
        except OSError:
            return {"runId": run_id, "state": "cancel_pending",
                    "detail": "取消请求时间不可判定（缺 requestedAt 且无 mtime）"}
    age = time.time() - requested
    if age < grace_seconds:
        return {"runId": run_id, "state": "cancel_pending",
                "ageSeconds": round(age, 1), "graceSeconds": grace_seconds,
                "detail": "取消请求未过宽限，先等原生停止写回执"}
    order = _managed_read(run_dir / "order.json")
    pid, create_time = _run_pid_identity(run_dir)
    if pid is None:
        return {"runId": run_id, "state": "cancel_unknown_pid",
                "detail": "runner.pid 无 pid：无法证明进程已退出，不补写终态"}
  # frozen 只用于取 pid_alive；run_dir 而非 cwd，避免为一次探活递归扫产物树
    guard = guard_frozen(run_dir, quiet_minutes=0, pid=pid,
                         pid_create_time=create_time)
    if guard.get("pid_alive") is not False:
        return {"runId": run_id, "state": "cancel_pending_alive",
                "detail": "执行进程仍存活或无权限探活（fail-closed）：%s"
                          % guard.get("detail", "")}
    repaired_at = _iso_now()
    stop_requested_at = (request.get("requestedAt")
                         if isinstance(request.get("requestedAt"), str)
                         and request.get("requestedAt").strip() else repaired_at)
    chain = {
        "runId": run_id,
        "requestId": order.get("requestId") or request.get("requestId"),
        "backend": order.get("backend"),
        "order": order,
        "accepted": False,
        "error": E_CANCEL_UNCONFIRMED,
        "errors": [{"code": E_CANCEL_UNCONFIRMED,
                    "detail": "取消请求已过 %d 秒宽限，执行进程已退出且未写回执"
                              % grace_seconds}],
        "one_line_report": "已请求停止；执行进程已退出但未写回执，按取消定态（已产出内容保留）",
        "receipt": {"accepted": False, "dispatchState": "cancelled",
                    "error": E_CANCEL_UNCONFIRMED, "error_code": E_CANCEL_UNCONFIRMED,
                    "cancelledUnconfirmed": True,
                    "stopRequestedAt": stop_requested_at, "repairedAt": repaired_at},
        "notification": {
            "notificationId": "repair-" + run_id,
            "eventId": order.get("turnId") or ("turn-" + run_id),
            "type": "turn_cancelled",
            "createdAt": repaired_at,
            "consumed": False,
            "source": "butler-repair",
            "cwd": order.get("cwd"),
            "payload": {"backend": order.get("backend")},
        },
        "finishedAt": repaired_at,
        "terminalRepair": "cancel_grace_dead_pid",
    }
  # 临界区内复查 chain/receipt：runner 恰好补账时以真实回执为准，绝不覆盖
    with file_lock(run_dir / TERMINAL_LOCK_FILENAME):
        if chain_path.is_file() or receipt_path.is_file():
            return {"runId": run_id, "state": "settled",
                    "detail": "chain-result.json 或 receipt.json 在补写前已落盘，保留真实回执"}
        _write_json(chain_path, chain)
    return {"runId": run_id, "state": "repaired", "error": E_CANCEL_UNCONFIRMED,
            "chainFile": str(chain_path), "finishedAt": repaired_at,
            "detail": "执行进程已消失且取消请求已过宽限：已按取消定态补写回执（未杀任何进程）"}

# ---------------------------------------------------------------------------
# 6. reap_stale_runs：超长静默自动收口（仅无 pid 证据的 run）
# ---------------------------------------------------------------------------
# 本通道只收**无 pid 证据**的 run（如网页 run）：产物目录冻结超过
# REAP_STALE_HOURS（24h）。有 pid 证据的 run 不在这里收口——死 pid 走
# terminal_verdict 的 dead_runner_complete → repair_dead_runner_terminal（5min
# 静默），有 cancel-request 的走 repair_cancelled_terminal（取消语义不合并）。
# 写入口按证据分流、互不重叠，避免两套口径互相覆盖；真实回执一律保留。
# 纪律：静默/死亡≠确证失败，补账只为解除"永久在飞"，unconfirmed=true 如实
# 标注，绝不据此自动重派或清理，也绝不杀进程、删产物。

def _reap_chain(run_id: str, order: dict, *, dispatch_state_value: str, error: str,
                one_line: str, notification_type: str, unconfirmed_key: str,
                stop_requested_at, repaired_at: str, terminal_repair: str,
                stale_hours: int, evidence_detail: str | None = None) -> dict:
    """补账 chain-result（形状与 repair_cancelled_terminal 对齐）；receipt 带
    facts.execution 让 derive_public_result 派生出对应终态而非 unknown——
    dispatch_state() 词表无 failed，receipt 缺 facts 时 "failed" 会被折叠成
    unknown 呈现为"可能仍在执行"，与收口语义相反。"""
    return {
        "runId": run_id,
        "requestId": order.get("requestId"),
        "backend": order.get("backend"),
        "order": order,
        "accepted": False,
        "error": error,
        "errors": [{"code": error,
                    "detail": evidence_detail or (
                        "超长静默收口：无 pid 证据且产物目录已静默超过 %d 小时"
                        % stale_hours)}],
        "one_line_report": one_line,
        "receipt": {
            "accepted": False,
            "dispatchState": dispatch_state_value,
            "error": error,
            "error_code": error,
            "unconfirmed": True,
            unconfirmed_key: True,
            **({"stopRequestedAt": stop_requested_at} if stop_requested_at else {}),
            "repairedAt": repaired_at,
            "facts": {"execution": {"status": dispatch_state_value, "detail": one_line}},
        },
        "notification": {
            "notificationId": "reap-" + run_id,
            "eventId": order.get("turnId") or ("turn-" + run_id),
            "type": notification_type,
            "createdAt": repaired_at,
            "consumed": False,
            "source": "butler-reap",
            "cwd": order.get("cwd"),
            "payload": {"backend": order.get("backend")},
        },
        "finishedAt": repaired_at,
        "terminalRepair": terminal_repair,
    }


def reap_stale_run(run_dir: Path, run_id: str, *,
                   stale_hours: int = REAP_STALE_HOURS,
                   dry_run: bool = False) -> dict:
    """单 run 的超长静默收口判定与补账。state ∈
    kept_settled / kept_no_order / kept_pid_evidence / kept_fresh /
    would_reap（dry_run）/ reaped。"""
    run_dir = Path(run_dir)
    run_id = str(run_id)
    if (run_dir / "receipt.json").is_file() or (run_dir / "chain-result.json").is_file():
        return {"runId": run_id, "state": "kept_settled"}
    order = _managed_read(run_dir / "order.json")
    if not order or order.get("runId") != run_id:
        return {"runId": run_id, "state": "kept_no_order"}
    pid, _create_time = _run_pid_identity(run_dir)
    if pid is not None:
        return {"runId": run_id, "state": "kept_pid_evidence",
                "detail": "存在 pid 证据：本通道只收无 pid 的 run；"
                          "死 pid 走 terminal_verdict 的 dead_runner_complete 通道"}
    if not directory_quiet_since(run_dir, time.time() - stale_hours * 3600):
        return {"runId": run_id, "state": "kept_fresh"}
    request_path = run_dir / CANCEL_REQUEST_FILENAME
    has_cancel = request_path.is_file()
    request = _managed_read(request_path) if has_cancel else {}
    repaired_at = _iso_now()
    if has_cancel:
        stop_requested_at = (request.get("requestedAt")
                             if isinstance(request.get("requestedAt"), str)
                             and request.get("requestedAt").strip() else repaired_at)
        chain = _reap_chain(run_id, order, dispatch_state_value="cancelled",
                            error=E_CANCEL_UNCONFIRMED,
                            one_line="已请求停止；执行进程无 pid 证据且产物目录超长静默，"
                                     "按取消定态（unconfirmed，已产出内容保留）",
                            notification_type="turn_cancelled",
                            unconfirmed_key="cancelledUnconfirmed",
                            stop_requested_at=stop_requested_at, repaired_at=repaired_at,
                            terminal_repair="reap_stale_cancel", stale_hours=stale_hours)
    else:
        chain = _reap_chain(run_id, order, dispatch_state_value="failed",
                            error=E_RUN_STALLED,
                            one_line="任务长时间无心跳且无进程证据，已按失联收口（unconfirmed）；"
                                     "如需继续请重派",
                            notification_type="turn_failed",
                            unconfirmed_key="stalledUnconfirmed",
                            stop_requested_at=None, repaired_at=repaired_at,
                            terminal_repair="reap_stalled", stale_hours=stale_hours)
    if dry_run:
        return {"runId": run_id, "state": "would_reap",
                "error": chain["error"],
                "dispatchState": chain["receipt"]["dispatchState"]}
    with file_lock(run_dir / TERMINAL_LOCK_FILENAME):
        if ((run_dir / "chain-result.json").is_file()
                or (run_dir / "receipt.json").is_file()):
            return {"runId": run_id, "state": "kept_settled",
                    "detail": "收口落盘前发现真实回执已在案，保留真实回执"}
        _write_json(run_dir / "chain-result.json", chain)
    return {"runId": run_id, "state": "reaped", "error": chain["error"],
            "dispatchState": chain["receipt"]["dispatchState"],
            "chainFile": str(run_dir / "chain-result.json")}


def reap_stale_runs(runs_root: Path, *, stale_hours: int = REAP_STALE_HOURS,
                    dry_run: bool = False, only_run_ids=None,
                    scan_limit: int = 2000) -> dict:
    """扫 runs 树做超长静默收口（挂 status/result 的 repair 调用点之后）。

    - status 挂点全树扫（面板是清扫主入口）；result 挂点用 only_run_ids
      限本 run——wait 轮询会反复进 result，全树扫描会放大成秒级开销。
    - 快路径：settled（receipt/chain 在案）只需两次 exists 检查即跳过，
      全树成本 ≈ 每 run 两次 stat；冻结判定用 directory_quiet_since 早退。
    - 单目录异常跳过并计数（fail-fast）；dry_run=True 只统计。
    返回 examined/reaped/skipped/items/dryRun。"""
    runs_root = Path(runs_root)
    out = {"examined": 0, "reaped": 0,
           "skipped": {"settled": 0, "no_order": 0, "pid_evidence": 0,
                       "fresh": 0, "error": 0},
           "items": [], "dryRun": bool(dry_run)}
    only = set(only_run_ids) if only_run_ids is not None else None
    try:
        children = sorted(runs_root.iterdir())
    except OSError:
        return out
    for child in children:
        if only is not None and child.name not in only:
            continue
        if not child.is_dir() or child.name in _RESERVED_RUNS_NAMES:
            continue
        if out["examined"] >= scan_limit:
            out["truncated"] = True
            break
        out["examined"] += 1
        try:
            item = reap_stale_run(child, child.name,
                                  stale_hours=stale_hours, dry_run=dry_run)
        except Exception as exc:
            item = {"runId": child.name, "state": "kept_error",
                    "detail": "%s: %s" % (type(exc).__name__, exc)}
        state = str(item.get("state") or "")
        if state in ("reaped", "would_reap"):
            out["reaped"] += 1
            if len(out["items"]) < 20:
                out["items"].append(item)
        elif state.startswith("kept_"):
            key = state[len("kept_"):]
            if key in out["skipped"]:
                out["skipped"][key] += 1
    return out

# ---------------------------------------------------------------------------
# 6b. repair_dead_runner_terminal：死 pid + 目录静默 → 补写失联收口终态
# ---------------------------------------------------------------------------
# runner 崩溃/被外部结束后不会写回执，run 永久在飞。证据门：按 (pid,
# createTime) 确证原进程已消失 **且** 目录静默 ≥ DEAD_RUNNER_QUIET_MINUTES。
# 探活失败、缺 createTime 一律 fail-closed 不补；有 cancel-request 的 run
# 归取消语义；chain/receipt 在案（含并发落账）绝不覆盖。只写 chain-result，
# 不杀进程、不自动重派、不动 native-reply 与其它产物。

def repair_dead_runner_terminal(run_dir: Path, run_id: str, *,
                                quiet_minutes: int = DEAD_RUNNER_QUIET_MINUTES,
                                now: float | None = None) -> dict:
    """死 runner 静默收口补账（幂等，只写 chain-result.json）。

    state ∈ settled / kept_cancel / kept_no_order / dead_probe_unknown /
    dead_still_alive / dead_not_quiet / repaired。只有 repaired 落盘。
    """
    run_dir = Path(run_dir)
    run_id = str(run_id)
    chain_path = run_dir / "chain-result.json"
    receipt_path = run_dir / "receipt.json"
    if chain_path.is_file() or receipt_path.is_file():
        return {"runId": run_id, "state": "settled",
                "detail": "chain-result.json 或 receipt.json 已在案，保留真实回执"}
    if (run_dir / CANCEL_REQUEST_FILENAME).is_file():
        return {"runId": run_id, "state": "kept_cancel",
                "detail": "存在取消请求：按取消语义收口，不走死 runner 通道"}
    order = _managed_read(run_dir / "order.json")
    if not order or str(order.get("runId") or "") != run_id:
        return {"runId": run_id, "state": "kept_no_order",
                "detail": "order.json 缺失或 runId 不匹配"}
    death = runner_death_verdict(run_dir)
    if death.get("verdict") == "unknown":
        return {"runId": run_id, "state": "dead_probe_unknown",
                "probeError": death.get("probeError"),
                "detail": "pid 身份无法证死（探活失败或缺 createTime）：fail-closed 不补写"}
    if death.get("verdict") != "dead":
        return {"runId": run_id, "state": "dead_still_alive",
                "detail": "原执行进程仍存活：%s" % death.get("detail", "")}
    current = time.time() if now is None else now
    quiet_sec = max(0, int(quiet_minutes)) * 60
    if not directory_quiet_since(run_dir, current - quiet_sec):
        return {"runId": run_id, "state": "dead_not_quiet",
                "detail": "目录仍在产出（静默不足 %d 分钟），先继续观察" % quiet_minutes}
    repaired_at = _iso_now()
    chain = _reap_chain(
        run_id, order, dispatch_state_value="failed", error=E_RUN_STALLED,
        one_line="runner 进程已确证消失且产物目录静默，已按失联收口（unconfirmed）；"
                 "已产出内容保留，如需继续请重派（未杀进程、未自动重派）",
        notification_type="turn_failed", unconfirmed_key="stalledUnconfirmed",
        stop_requested_at=None, repaired_at=repaired_at,
        terminal_repair=DEAD_RUNNER_TERMINAL_REPAIR, stale_hours=0,
        evidence_detail="runner.pid 按 (pid, createTime) 确证原进程已消失，"
                        "且产物目录静默 ≥ %d 分钟" % quiet_minutes)
  # 临界区内复查 chain/receipt：runner 若恰好补账，以真实回执为准，绝不覆盖
    with file_lock(run_dir / TERMINAL_LOCK_FILENAME):
        if chain_path.is_file() or receipt_path.is_file():
            return {"runId": run_id, "state": "settled",
                    "detail": "chain-result.json 或 receipt.json 在补写前已落盘，保留真实回执"}
        _write_json(chain_path, chain)
    return {"runId": run_id, "state": "repaired", "error": E_RUN_STALLED,
            "dispatchState": "failed", "chainFile": str(chain_path),
            "finishedAt": repaired_at,
            "detail": "pid 确死且目录静默 %d 分钟：已按失联收口补账（未杀进程、未自动重派）"
                      % quiet_minutes}

# ---------------------------------------------------------------------------
# 7. 终态裁决与补账单一入口（status / result / stop / GC 共用）
# ---------------------------------------------------------------------------
# 过去 status/result 各自拼"已定态"判定、各自跑取消补账与广域 reap，触发时机
# 与重复工作都失控。本节把裁决收敛到 terminal_verdict（只读）、补账收敛到
# settle_runs（唯一写入口）；广域扫再由 maybe_settle_runs 按小时节流。
# 纪律：证据不齐一律 action=none（fail-closed），补账只在有据且需要时发生；
# 取消宽限内不动、进程存活不动、pid 缺失不动——绝不把在跑任务判成终态，也绝不
# 杀进程。裁决本身纯只读，不产生任何写盘。

REAP_MIN_INTERVAL_SECONDS = 3600  # 广域补账节流：每小时最多一次全树扫
REAP_STATE_FILENAME = "last-reap.json"
REAP_STATE_SCHEMA = "butler-reap/1"


def _effective_receipt(run_dir: Path) -> dict:
    """生效回执：receipt.json 优先、chain-result.receipt 兜底（与查询/stop
    读盘口径同源）；两份都缺或坏 → {}。"""
    receipt = _managed_read(Path(run_dir) / "receipt.json")
    if not receipt:
        receipt = _managed_read(Path(run_dir) / "chain-result.json").get("receipt")
    return receipt if isinstance(receipt, dict) else {}


def terminal_verdict(run_dir: Path, *, run_id: str | None = None,
                     now: float | None = None,
                     grace_seconds: int = CANCEL_GRACE_SECONDS,
                     stale_hours: int = REAP_STALE_HOURS,
                     quiet_minutes: int = DEAD_RUNNER_QUIET_MINUTES) -> dict:
    """单 run 终态裁决（只读，绝不补账/杀进程）：status/result/stop 共用。

    返回：
    - terminal：是否已有终态（settlement_state 非 None，或遗留 chain-only 终账）；
    - state：settlement_state 词表中的终态，chain-only 为 None；
    - action：none / cancel_complete / dead_runner_complete / reap_stale——补账动作；
    - reason：裁决依据（settled / chain_only / cancel_grace / cancel_alive /
      cancel_unknown_pid / cancel_unknown_time / cancel_dead_pid / stale_fresh /
      pid_alive / pid_probe_unknown / dead_not_quiet / dead_runner_quiet /
      no_order / stale_no_pid）。

    有 pid 证据时按身份分级：存活、探活失败、缺 createTime 一律 action=none
    （fail-closed）；按 (pid, createTime) 确证原进程已消失且目录静默足够长
    才给 dead_runner_complete。无 pid 证据仍走 24h 静默通道。取消证据门优先
    于全部通道。unknown 回执仍算在飞，只有回执定态或遗留 chain 才算 terminal。
    """
    run_dir = Path(run_dir)
    run_id = str(run_id or run_dir.name)
    now = time.time() if now is None else now
    state = _settlement_state(_effective_receipt(run_dir))
    if state is not None:
        return {"terminal": True, "state": state, "action": "none",
                "reason": "settled"}
    if ((run_dir / "chain-result.json").is_file()
            and not (run_dir / "receipt.json").is_file()):
        # 仅遗留 chain 的历史终账：不在飞、不补账（与在飞视图/stop 同口径）。
        # receipt 在案但 unknown 时不可据 chain 判终态——查询/stop 都按 receipt
        # 优先，此时仍允许请求取消。
        return {"terminal": True, "state": None, "action": "none",
                "reason": "chain_only"}

    cancel = cancel_request_info(run_dir, now=now)
    if cancel is not None:
        age = cancel.get("ageSeconds")
        if age is None:
            return {"terminal": False, "state": None, "action": "none",
                    "reason": "cancel_unknown_time"}
        if age < grace_seconds:
            return {"terminal": False, "state": None, "action": "none",
                    "reason": "cancel_grace"}
        if cancel.get("pid") is None:
            return {"terminal": False, "state": None, "action": "none",
                    "reason": "cancel_unknown_pid"}
        if cancel.get("processAlive") is not False:
            return {"terminal": False, "state": None, "action": "none",
                    "reason": "cancel_alive"}
        return {"terminal": False, "state": None, "action": "cancel_complete",
                "reason": "cancel_dead_pid"}

    order = _managed_read(run_dir / "order.json")
    if not order or str(order.get("runId") or "") != run_id:
        return {"terminal": False, "state": None, "action": "none",
                "reason": "no_order"}
    pid, _create = _run_pid_identity(run_dir)
    if pid is not None:
      # 取消证据门已在上面优先处理；这里只分级 pid 身份，绝不据此杀进程。
        death = runner_death_verdict(run_dir)
        if death.get("verdict") != "dead":
            reason = ("pid_alive" if death.get("verdict") == "alive"
                      else "pid_probe_unknown")
            return {"terminal": False, "state": None, "action": "none",
                    "reason": reason, "detail": death.get("detail")}
        if not directory_quiet_since(run_dir, now - max(0, int(quiet_minutes)) * 60):
            return {"terminal": False, "state": None, "action": "none",
                    "reason": "dead_not_quiet", "detail": death.get("detail")}
        return {"terminal": False, "state": None,
                "action": "dead_runner_complete", "reason": "dead_runner_quiet",
                "detail": death.get("detail")}
    if not directory_quiet_since(run_dir, now - stale_hours * 3600):
        return {"terminal": False, "state": None, "action": "none",
                "reason": "stale_fresh"}
    return {"terminal": False, "state": None, "action": "reap_stale",
            "reason": "stale_no_pid"}


def settle_runs(runs_root: Path, *, run_ids=None, now: float | None = None,
                grace_seconds: int = CANCEL_GRACE_SECONDS,
                stale_hours: int = REAP_STALE_HOURS,
                quiet_minutes: int = DEAD_RUNNER_QUIET_MINUTES,
                allow_reap: bool = True, scan_limit: int = 2000) -> dict:
    """唯一补账入口：对候选 run 按 terminal_verdict 的裁决补账（有据才补）。

    run_ids=None → 广域扫（由 maybe_settle_runs 节流后才走这里）；否则只扫
    指定 run（result/stop 的单 run 收口）。取消、死 runner、无 pid 僵尸三条
    通道互不重叠（证据门已在裁决里）；广域 reap 只在 allow_reap=True 时执行。
    返回 examined / cancel_repaired / dead_runner_repaired / reaped / skipped /
    items，单 run 异常跳过并计数。
    """
    runs_root = Path(runs_root)
    now = time.time() if now is None else now
    out = {"examined": 0, "cancel_repaired": 0, "dead_runner_repaired": 0,
           "reaped": 0, "skipped": {}, "items": []}
    only = set(str(rid) for rid in run_ids) if run_ids is not None else None
    try:
        children = sorted(runs_root.iterdir())
    except OSError:
        return out
    for child in children:
        if only is not None and child.name not in only:
            continue
        if not child.is_dir() or child.name in _RESERVED_RUNS_NAMES:
            continue
        if out["examined"] >= scan_limit:
            out["truncated"] = True
            break
        out["examined"] += 1
        try:
            verdict = terminal_verdict(child, run_id=child.name, now=now,
                                       grace_seconds=grace_seconds,
                                       stale_hours=stale_hours,
                                       quiet_minutes=quiet_minutes)
            action = verdict["action"]
            if action == "cancel_complete":
                repair = repair_cancelled_terminal(child, child.name,
                                                   grace_seconds=grace_seconds)
                state = "repaired" if repair.get("state") == "repaired" else "kept_" + str(repair.get("state"))
                if repair.get("state") == "repaired":
                    out["cancel_repaired"] += 1
                out["items"].append({"runId": child.name, "state": state,
                                     "reason": verdict["reason"]})
            elif action == "dead_runner_complete":
                repair = repair_dead_runner_terminal(child, child.name,
                                                     quiet_minutes=quiet_minutes, now=now)
                state = "repaired" if repair.get("state") == "repaired" else "kept_" + str(repair.get("state"))
                if repair.get("state") == "repaired":
                    out["dead_runner_repaired"] += 1
                out["items"].append({"runId": child.name, "state": state,
                                     "reason": verdict["reason"]})
            elif action == "reap_stale" and allow_reap:
                reap = reap_stale_run(child, child.name, stale_hours=stale_hours)
                state = str(reap.get("state") or "kept_error")
                if state == "reaped":
                    out["reaped"] += 1
                out["items"].append({"runId": child.name, "state": state,
                                     "reason": verdict["reason"]})
            else:
                reason = verdict["reason"]
                out["skipped"][reason] = out["skipped"].get(reason, 0) + 1
        except Exception as exc:
            out["skipped"]["error"] = out["skipped"].get("error", 0) + 1
            out["items"].append({"runId": child.name, "state": "kept_error",
                                 "detail": "%s: %s" % (type(exc).__name__, exc)})
    return out


def maybe_settle_runs(runs_root: Path, *, now: float | None = None,
                      grace_seconds: int = CANCEL_GRACE_SECONDS,
                      stale_hours: int = REAP_STALE_HOURS,
                      quiet_minutes: int = DEAD_RUNNER_QUIET_MINUTES) -> dict | None:
    """status 挂的广域补账入口：按小时节流，避免每次 status 全树扫。

    节流状态落 data_dir()/last-reap.json（与 GC 的 last-gc.json 同款、互不干扰）；
    首次触发即按有据裁决补账（与 GC 的"先 dry-run 灰度"不同——补账只写有据
    chain-result、不改真实回执，且受 fail-closed 证据门约束）。调用方兜异常。
    """
    runs_root = Path(runs_root)
    if not runs_root.is_dir():
        return None
    now = time.time() if now is None else now
    state_path = runtime_config.data_dir() / REAP_STATE_FILENAME
    state = _managed_read(state_path)
    last = state.get("lastTriggerAt")
    if isinstance(last, (int, float)) and now - last < REAP_MIN_INTERVAL_SECONDS:
        return None
    out = settle_runs(runs_root, now=now, grace_seconds=grace_seconds,
                      stale_hours=stale_hours, quiet_minutes=quiet_minutes)
    _write_json(state_path, {
        "schema": REAP_STATE_SCHEMA,
        "lastTriggerAt": now,
        "lastResult": {key: out[key] for key in
                       ("examined", "cancel_repaired", "dead_runner_repaired", "reaped")},
    })
    return {**out, "triggered": True}
