# -*- coding: utf-8 -*-
"""butler_lib.runs_gc — 终态 run 目录与可弃临时产物的分层回收。

第一层按 2 小时窗清理 wb-attempt-*/CLI 日志/浏览器中间产物，第二层按天数与
进程探活安全条件回收整条终态 run 及其 managed-sessions 条目；自动触发按小时节流，
首轮仅 dry_run 统计（force_temp=True 时临时产物首轮即清）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from .fs_safety import read_json_dict

from . import (db, dispatch_contract, fs_safety, housekeeping,
               notifications, process_identity, runtime_config, workflow_index)
from .dispatch_contract import TERMINAL_DISPATCH_STATES as _TERMINAL_DISPATCH_STATES
from .dispatch_contract import dispatch_state as _derive_dispatch_state
from .recovery import (CANCEL_GRACE_SECONDS, CANCEL_REQUEST_FILENAME,
                       RUNNER_PID_FILENAME)
from .storage import file_lock, iso_epoch, now_iso

GC_STATE_KEY = "gc.runs"
GC_STATE_SCHEMA = "butler-runs-gc/1"
GC_SCOPE_VERSION = 6  # 范围变更时重置 dryRunCount 灰度
GC_MIN_INTERVAL_SECONDS = 3600
TEMP_WORKDIR_MAX_AGE_SECONDS = 2 * 3600
UNKNOWN_ORPHAN_MAX_AGE_SECONDS = 24 * 3600
_ORPHAN_SWEEP_MIN_AGE_S = 3600  # 避开 managed_cli.reserve 先写指针后建 run 目录的窄窗口
GC_DELETE_CAP_PER_TRIGGER = 100
_RUN_TEMP_LOG_SUFFIXES = (".stdout.log", ".stderr.log")


def _temp_prefixes() -> tuple[tuple[str, ...], tuple[str, ...]]:
    from .backends import REGISTRY

    dirs, logs = [], []
    for adapter in REGISTRY.values():
        dirs.extend(getattr(adapter, "temp_dir_prefixes", ()) or ())
        logs.extend(getattr(adapter, "temp_log_prefixes", ()) or ())
    return tuple(dict.fromkeys(dirs)), tuple(dict.fromkeys(logs))


_RUN_EVIDENCE_NAMES = frozenset({
    "order.json", "receipt.json", "chain-result.json", "native-turn.json",
    "native-reply.txt", "native-io.log", "notification-ack.json",
    "selected-account.json", "runner.pid", "monitor-expected.json",
    "acceptance-diagnostics.json",
})
_RUN_EVIDENCE_PREFIXES = ("steer-",)
_BROWSER_KEEP_NAMES = frozenset({"evidence.json", "journal.json", "reply.md"})
_WORKFLOW_DIR_PREFIX = ".butler-workflow-"
HOUSEKEEPING_MIN_INTERVAL_SECONDS = 86400
from .storage import RESERVED_RUNS_NAMES as RESERVED_NAMES
_EXAMPLES_LIMIT = 10
_SETTLED_DISPATCH_STATES = frozenset(_TERMINAL_DISPATCH_STATES | {"not_sent"})


# ---------------------------------------------------------------------------
# 安全判定（全部只读）
# ---------------------------------------------------------------------------

def _terminal_state(receipt) -> str | None:
    """receipt 的已定态判定（单一事实源 = dispatch_contract.settlement_state）：
    只在已定态词表内返回。settlement_state 未提供时按同一契约回退——原始
    dispatchState 在终态集内原样采信（reap 补账等直接写入的终态绕过派生
    折叠），再回退派生判定（含"真正未发送"的 not_sent）；GC 行为不因两模块
    的装载顺序漂移。"""
    if not isinstance(receipt, dict) or not receipt:
        return None
    resolver = getattr(dispatch_contract, "settlement_state", None)
    if resolver is not None:
        state = resolver(receipt)
        return state if state in _SETTLED_DISPATCH_STATES else None
    state = receipt.get("dispatchState")
    if state in _SETTLED_DISPATCH_STATES and state != "not_sent":
        return state
    derived = _derive_dispatch_state(receipt)
    if derived in _SETTLED_DISPATCH_STATES:
        return derived
    return None


def _execution_status(receipt, chain) -> str | None:
    """facts.execution.status（三事实分离的 execution 事实）：回执/chain 内
    回执/chain 本体依次取首个非空值；缺失 → None。"""
    chain_receipt = chain.get("receipt") if isinstance(chain, dict) else None
    for source in (receipt, chain_receipt, chain):
        if not isinstance(source, dict):
            continue
        facts = source.get("facts")
        execution = facts.get("execution") if isinstance(facts, dict) else None
        status = execution.get("status") if isinstance(execution, dict) else None
        if isinstance(status, str) and status:
            return status
    return None


def _failure_evidence(run_dir: Path, receipt, chain, pid_source) -> str | None:
    """unknown/缺失定态时的独立失败证据：执行事实已是 failed/not_sent，或
    runner.pid 在案且进程确死。只证明"可删证据"，不把 run 改判终态。"""
    status = _execution_status(receipt, chain)
    if status in ("failed", "not_sent"):
        return "facts.execution.status=" + status
    if not (run_dir / RUNNER_PID_FILENAME).is_file():
        return None
    pids = pid_source() if pid_source is not None else process_identity.system_pids()
    try:
        return "runner-pid-dead" if runner_pid_dead(run_dir, pids) else None
    except Exception:
        return None  # 探活通道异常按"无法证死"处理（fail-closed）


def _explicit_terminal(receipt) -> bool:
    """回执是否自带显式终态（未经 facts 派生）。派生状态只用于判定可否删，
    不代表 run 已收口：带未决取消的 run 仍要留给 recovery 定案。"""
    state = receipt.get("dispatchState") if isinstance(receipt, dict) else None
    return state in _TERMINAL_DISPATCH_STATES


def _cancel_pending(run_dir: Path) -> bool:
    """未决取消保护：刚请求停止、未过 recovery 宽限，或请求时间不可判的
    run 留给 recovery 收口，GC 不抢删证据。对派生的 failed 同样生效——
    recovery 还要把取消请求写进终态。"""
    request_path = run_dir / CANCEL_REQUEST_FILENAME
    if not request_path.is_file():
        return False
    request = read_json_dict(request_path)
    requested = iso_epoch(request.get("requestedAt"))
    if requested is None:
        try:
            requested = request_path.stat().st_mtime
        except OSError:
            return True
    return time.time() - requested < CANCEL_GRACE_SECONDS


def _settlement_epoch(run_dir: Path, receipt: dict, chain: dict) -> float:
    """定案时间 = 回执文件（receipt.json/chain-result.json）mtime 与回执内
    recordedAt/repairedAt/finishedAt 取较新者。

    WHY 不用 run 目录 mtime：ack/通知等旁路写盘会刷新目录 mtime，用它当
    定案时间会让"越 ack 越晚删"，僵尸目录因此永久滞留。只有连回执文件都
    不存在时才回退目录 mtime。取不到任何时间 → inf（保留）。"""
    candidates = []
    for name in ("receipt.json", "chain-result.json"):
        try:
            candidates.append((run_dir / name).stat().st_mtime)
        except OSError:
            pass
    chain_receipt = chain.get("receipt") if isinstance(chain, dict) else None
    for raw in ((receipt or {}).get("recordedAt"),
                (receipt or {}).get("repairedAt"),
                (receipt or {}).get("finishedAt"),
                (chain_receipt or {}).get("recordedAt"),
                (chain_receipt or {}).get("repairedAt"),
                (chain_receipt or {}).get("finishedAt"),
                chain.get("finishedAt") if isinstance(chain, dict) else None):
        ts = iso_epoch(raw)
        if ts is not None:
            candidates.append(ts)
    if not candidates:
        try:
            candidates.append(run_dir.stat().st_mtime)
        except OSError:
            pass
    return max(candidates) if candidates else float("inf")


def _gc_candidate(run_dir: Path, cutoff: float, pid_source=None,
                  orphan_cutoff: float | None = None) -> dict | None:
    """安全条件全过 → 删除候选（含定案时间/backend）；任一不满足 → None。

    已定态（settlement_state 非 None）→ 候选；unknown/缺失 → 有独立失败证据
    （facts.execution.status ∈ {failed,not_sent} 或 runner 确死）且超窗才进
    候选——删的是证据，dispatchState 仍如实标 unknown。无失败证据的 unknown
    在 orphan_cutoff（僵尸兜底窗）之外且无活进程/无法证死时才进候选，evidence
    标注 orphan-timeout。无显式终态且带未决取消的 run 一律保留到 recovery 定案。"""
    receipt = read_json_dict(run_dir / "receipt.json")
  # chain-result 是全量大文件（含回复正文），只在 receipt 缺失时才读——receipt
  # 在案而非终态（unknown/not_sent）的 run 本来就必须保留，读 chain 也改变不了
  # 判定，白付大文件读会把每次触发拖到秒级以上。
    chain = None
    if not receipt:
        chain = read_json_dict(run_dir / "chain-result.json")
    state = _terminal_state(receipt)
    if state is None and chain is not None:
        state = (_terminal_state(chain.get("receipt")) if isinstance(chain, dict) else None) \
            or _terminal_state(chain)
    if _cancel_pending(run_dir) and not _explicit_terminal(receipt):
        return None
    evidence = None
    if state is None:
        evidence = _failure_evidence(run_dir, receipt, chain, pid_source)
        if evidence is None and orphan_cutoff is None:
            return None  # 无失败证据且未启用僵尸兜底：保留，绝不毁证
    orphan = state is None and evidence is None
    age_epoch = _settlement_epoch(run_dir, receipt, chain or {})
    if orphan:
        if age_epoch > orphan_cutoff:
            return None  # 僵尸兜底未到窗
        if (run_dir / RUNNER_PID_FILENAME).is_file():
            try:
                pids = pid_source() if pid_source is not None else process_identity.system_pids()
                if not runner_pid_dead(run_dir, pids):
                    return None  # 进程仍活/无法证死：绝不按僵尸删
            except Exception:
                return None  # 探活通道异常按"无法证死"保留（fail-closed）
        evidence = "orphan-timeout"
    elif age_epoch > cutoff:
        return None  # 定态/失败证据路径：距今不足阈值
    backend = None
    for src in (receipt, chain.get("receipt") if isinstance(chain, dict) else None, chain):
        if isinstance(src, dict) and src.get("backend"):
            backend = src["backend"]
            break
    return {"dispatchState": state or "unknown", "ageEpoch": age_epoch,
            "backend": backend, "evidence": evidence}


def runner_pid_dead(run_dir: Path, pid_set: set | None) -> bool:
    """runner.pid 在案时进程是否确死。pid 无法解析/探活失败/无法证实死亡
    → False（保留，fail-closed）；pid 文件缺失由调用方视为满足，不进这里。
    createTime 只与 runner.pid 里的 pid 配对（语义同 process_identity.read_runner_identity）。"""
    pid, create = process_identity.read_runner_identity(run_dir / RUNNER_PID_FILENAME)
    if pid is None:
        return False
    if pid_set is not None and pid not in pid_set:
        return True  # 全量进程表无此 pid：确死，无需再逐个探活
    return process_identity.is_alive(pid, create) is False


class _PidBatch:
    """单轮 GC 的 tasklist 全量 PID 表按需缓存：扫描期判定 unknown 证据与
    落地前的探活复查都要用同一张表，只允许起一次 tasklist；逐 run 探活是
    每次一个子进程的分钟级开销。"""

    def __init__(self):
        self._loaded = False
        self._pids = None

    def __call__(self):
        if not self._loaded:
            self._pids = process_identity.system_pids()
            self._loaded = True
        return self._pids


# ---------------------------------------------------------------------------
# collect_garbage：主入口
# ---------------------------------------------------------------------------

_rmtree_force = fs_safety.rmtree_force


def collect_garbage(runs_root, *, older_than_days: float = 1, dry_run: bool = False,
                    force_temp: bool = False) -> dict:
    """回收满足安全条件的已定态 run、关联 managed-sessions 及可弃临时产物（按 cap 分批）。"""
    runs_root = Path(runs_root)
    now = time.time()
    out = {"examined": 0, "removed": 0, "removedSessions": 0, "kept": 0,
           "examples": [], "dryRun": bool(dry_run), "errors": 0, "deferred": 0}
    cutoff = now - older_than_days * 86400
    orphan_cutoff = now - UNKNOWN_ORPHAN_MAX_AGE_SECONDS
    temp_cutoff = now - TEMP_WORKDIR_MAX_AGE_SECONDS
    try:
        children = sorted(runs_root.iterdir())
    except OSError:
        return out
    cwds = _workspace_cwds(children)  # 索引/副本的 cwd 只从 run 提交时的 order 发现
    pid_source = _PidBatch()  # 懒加载：无探活需求时不起 tasklist
    candidates = []
    for child in children:
        if not child.is_dir() or child.name in RESERVED_NAMES:
            continue
        out["examined"] += 1
        try:
            verdict = _gc_candidate(child, cutoff, pid_source, orphan_cutoff)
        except Exception:
            out["kept"] += 1  # 单目录异常按保留处理，不中断整批（fail-fast）
            continue
        if verdict is None:
            out["kept"] += 1
        else:
            candidates.append((child, verdict))
    _gc_notifications(runs_root, cutoff, out, dry_run)
    candidates.sort(key=lambda pair: pair[1]["ageEpoch"])  # 最老优先：分批排空先清最陈旧
    for child, verdict in candidates:
        if (child / RUNNER_PID_FILENAME).is_file():
            try:
                dead = runner_pid_dead(child, pid_source())
            except Exception:
                dead = False  # 探活通道异常按"无法证死"保留（fail-closed）
            if not dead:
                out["kept"] += 1
                continue
        if not dry_run and out["removed"] >= GC_DELETE_CAP_PER_TRIGGER:
            out["deferred"] += 1
            continue
        example = {"runId": child.name, "dispatchState": verdict["dispatchState"],
                   "backend": verdict.get("backend"),
                   "ageDays": round((time.time() - verdict["ageEpoch"]) / 86400, 1)}
        if verdict.get("evidence"):
            example["evidence"] = verdict["evidence"]
        if dry_run:
            out["removed"] += 1
        else:
            try:
                _rmtree_force(child)
            except OSError as exc:
                out["errors"] += 1
                out["kept"] += 1
                print("guanjia: runs gc remove failed %s: %s" % (child.name, exc),
                      file=sys.stderr)
                continue
            out["removed"] += 1
            _remove_session_entry(runs_root, child.name, out, dry_run)
        if len(out["examples"]) < _EXAMPLES_LIMIT:
            out["examples"].append(example)
    _gc_orphan_sessions(runs_root, out, dry_run)
    _sweep_run_workdirs(children, temp_cutoff, out, dry_run and not force_temp)
    _sweep_workflow_indexes(cwds, cutoff, out, dry_run)
    _sweep_workflow_copies(cwds, cutoff, out, dry_run)
    return out


def _remove_session_entry(runs_root: Path, run_id: str, out: dict, dry_run: bool) -> None:
    """回收 runs/<runId> 对应的托管会话目录与指针（在 <runId>.lock 内先删 home 再删指针）。"""
    ms_entry = runs_root / "managed-sessions" / run_id
    lock_file = runs_root / "managed-sessions" / (run_id + ".lock")
    session_file = runs_root / "managed-sessions" / (run_id + ".json")

    if not ms_entry.exists() and not session_file.is_file():
        return  # 避免无条目时进锁触发 site_lock 凭空建出 managed-sessions/ 目录

    def _pointer_active() -> bool:
        state = read_json_dict(session_file) if session_file.is_file() else None
        last_run = (state or {}).get("lastRunId")
        return (isinstance(last_run, str) and last_run and last_run != run_id
                and (runs_root / last_run).is_dir())

    if _pointer_active():
        return  # 会话仍活跃（后续轮在飞/未回收）：指针与 home 目录绝不动
    if dry_run:
        if ms_entry.exists() or session_file.is_file():
            out["removedSessions"] += 1
        return
    try:
        with file_lock(lock_file):
            if _pointer_active():  # 锁内复查：GC 等锁期间会话被续用则收手
                return
            home_removed = True
            if ms_entry.exists():
                try:
                    _rmtree_force(ms_entry)
                    out["removedSessions"] += 1
                except OSError as exc:
                    home_removed = False
                    print("guanjia: runs gc session home remove failed %s: %s"
                          % (ms_entry, exc), file=sys.stderr)
            if home_removed and session_file.is_file():
                try:
                    session_file.unlink()
                    out["removedSessions"] += 1
                except OSError as exc:
                    print("guanjia: runs gc session entry remove failed %s: %s"
                          % (session_file, exc), file=sys.stderr)
    except OSError as exc:
        print("guanjia: runs gc session lock failed %s: %s" % (lock_file, exc),
              file=sys.stderr)
        return
    try:
        if lock_file.is_file():
            lock_file.unlink()
    except OSError:
        pass  # 他人刚接手该槽（reserve 排队）：留给下轮 GC 再收


def _gc_orphan_sessions(runs_root: Path, out: dict, dry_run: bool) -> None:
    """孤儿会话清扫：指针文件的 lastRunId 指向的 run 目录已不存在 = 整条会话链
    已被 GC（或从未存在）——首轮条目自己永远不会被主循环再摸到（run 目录没了），
    不扫这里就永久滞留（反方向的泄漏，与"误删活跃会话"相对）。
    指针新鲜度门（_ORPHAN_SWEEP_MIN_AGE_S）：刚写过的指针指向不存在的 run 目录
    更可能是 reserve 建立中（指针先落、run 目录后建），不是孤儿——跳过本轮。"""
    ms_dir = Path(runs_root) / "managed-sessions"
    if not ms_dir.is_dir():
        return
    try:
        now = time.time()
        for state_file in ms_dir.glob("*.json"):
            try:
                if now - state_file.stat().st_mtime < _ORPHAN_SWEEP_MIN_AGE_S:
                    continue  # 指针刚动过：可能在建立中，绝不当孤儿
            except OSError:
                pass  # mtime 读不了按老指针处理，交给指针本身的判定
            state = read_json_dict(state_file)
            last_run = (state or {}).get("lastRunId")
            if not isinstance(last_run, str) or not last_run:
                continue
            if (runs_root / last_run).is_dir():
                continue  # 链上还有在案 run：活跃或待回收，不动
            _remove_session_entry(runs_root, state_file.stem, out, dry_run)
    except OSError as exc:
        print("guanjia: runs gc orphan sessions failed: %s" % exc, file=sys.stderr)
        out["errors"] += 1


# ---------------------------------------------------------------------------
# 第一层回收：run 内临时产物 / 已消费通知 / 过期索引 / 可丢弃工作流副本
# ---------------------------------------------------------------------------

def _example_bucket(report: dict, payload: dict) -> None:
    if len(report["examples"]) < _EXAMPLES_LIMIT:
        report["examples"].append(payload)


def _is_evidence_name(name: str) -> bool:
    return name in _RUN_EVIDENCE_NAMES or name.startswith(_RUN_EVIDENCE_PREFIXES)


def _path_within(path: Path, root: Path) -> bool:
    """已 resolve 的 path 是否在 root 之下（含相等）。"""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _resolved_within(path: Path, root: Path) -> bool:
    """resolve 后仍在 root 内（junction/symlink 按真实目标判定）。"""
    return _path_within(path.resolve(), root.resolve())


def _run_temp_targets(run_dir: Path):
    """run 目录内已知可弃的临时条目（只枚举；年龄与边界由调用方判）。"""
    dir_prefixes, log_prefixes = _temp_prefixes()
    for entry in run_dir.iterdir():
        name = entry.name
        if _is_evidence_name(name) or entry.is_symlink():
            continue  # 证据不碰；链接不跟随（删链接会误伤工作区外目标）
        if entry.is_dir() and dir_prefixes and name.startswith(dir_prefixes):
            yield entry
        elif entry.is_file() and ((log_prefixes and name.startswith(log_prefixes))
                                  or name.endswith(_RUN_TEMP_LOG_SUFFIXES)):
            yield entry
    browser = run_dir / "browser"
    if browser.is_dir() and not browser.is_symlink():
        for entry in browser.iterdir():
            if entry.name in _BROWSER_KEEP_NAMES or entry.name.endswith(".lock"):
                continue
            if entry.is_symlink() or not entry.is_file():
                continue  # 只清中间产物文件；未知子目录可能含证据，不猜
            yield entry


def _sweep_run_workdirs(children, cutoff: float, out: dict, dry_run: bool) -> None:
    """按 2 小时窗清理 run 内的临时目录、CLI 日志与浏览器中间产物（不删证据文件与 run 根）。"""
    report = {"examined": 0, "removed": 0, "kept": 0, "errors": 0,
              "deferred": 0, "examples": []}
    out["workdirs"] = report
    for run_dir in children:
        if not run_dir.is_dir() or run_dir.name in RESERVED_NAMES:
            continue
        report["examined"] += 1
        try:
            if run_dir.stat().st_mtime > cutoff:
                continue  # run 仍在活动窗口内：临时产物可能正在写
            targets = list(_run_temp_targets(run_dir))
        except OSError as exc:
            report["errors"] += 1
            _example_bucket(report, {"runId": run_dir.name, "reason": "scan-failed",
                                     "detail": str(exc)})
            continue
        for target in targets:
            try:
                if target.stat().st_mtime > cutoff:
                    continue  # 未到保留窗截止：条目还新
            except OSError as exc:
                report["errors"] += 1
                _example_bucket(report, {"runId": run_dir.name, "reason": "stat-failed",
                                         "path": target.name, "detail": str(exc)})
                continue
            if not _resolved_within(target, run_dir):
                report["errors"] += 1
                _example_bucket(report, {"runId": run_dir.name, "reason": "outside-run",
                                         "path": str(target)})
                continue
            if not dry_run and report["removed"] >= GC_DELETE_CAP_PER_TRIGGER:
                report["deferred"] += 1
                continue
            rel = "%s/%s" % (target.parent.name, target.name) \
                if target.parent != run_dir else target.name
            if dry_run:
                report["removed"] += 1
                _example_bucket(report, {"runId": run_dir.name, "path": rel,
                                         "reason": "dry-run"})
                continue
            try:
                if target.is_dir():
                    _rmtree_force(target)
                else:
                    target.unlink()
            except OSError as exc:
                report["errors"] += 1
                report["kept"] += 1
                _example_bucket(report, {"runId": run_dir.name, "path": rel,
                                         "reason": "remove-failed", "detail": str(exc)})
                print("guanjia: runs gc workdir remove failed %s: %s" % (target, exc),
                      file=sys.stderr)
                continue
            report["removed"] += 1
            _example_bucket(report, {"runId": run_dir.name, "path": rel})


def _workflow_owner_cwds(path: Path) -> list:
    """订单 cwd 落在 .butler-workflow-*/workcopies/<task> 时，补回 stateDir 及其父项目 cwd。"""
    for part in (path, *path.parents):
        if part.name.startswith(_WORKFLOW_DIR_PREFIX):
            return [part, part.parent]
    return []


def _workspace_cwds(children) -> list:
    """从各 run 的 order.json 提取去重且仍存在的项目 cwd。"""
    cwds = {}
    for child in children:
        if not child.is_dir() or child.name in RESERVED_NAMES:
            continue
        raw = read_json_dict(child / "order.json").get("cwd")
        if not isinstance(raw, str) or not raw.strip():
            continue
        if not os.path.isabs(raw):
            continue  # 相对 cwd 的锚点不在这里的进程 cwd：解析即猜，跳过
        try:
            cwd = Path(raw).resolve()
        except OSError:
            continue  # 解析不了就不猜（该 cwd 的索引不处理）
        if not cwd.is_dir():
            continue
        for candidate in (cwd, *_workflow_owner_cwds(cwd)):
            if candidate.is_dir():
                cwds.setdefault(os.path.normcase(str(candidate)), candidate)
    return list(cwds.values())


def _summary_terminal(summary: dict) -> bool:
    """workflow-summary 只在 run/resume 收尾时落盘（异常也落）；仍要求收尾字段
    在位——缺字段的半写文件不当终态，交集宁可保留。"""
    return bool(summary.get("error") or "verified" in summary
                or "incomplete" in summary or "failed" in summary
                or "blocked" in summary or "not_started" in summary)


def _workflow_index_drop_reason(entry: dict, cutoff: float) -> str | None:
    """过期索引条目判定：stateDir 不存在，或 summary 已终态且 finished_at 超窗。
    summary 缺失/损坏/时间不可解析一律保留——索引只是定位指针，宁留不猜。"""
    raw = entry.get("stateDir")
    if not isinstance(raw, str) or not raw.strip():
        return "stateDir-unset"
    state_dir = Path(raw)
    if not state_dir.is_dir():
        return "stateDir-missing"
    summary = read_json_dict(state_dir / "workflow-summary.json")
    if not summary or not _summary_terminal(summary):
        return None
    finished = iso_epoch(summary.get("finished_at"))
    if finished is None or finished > cutoff:
        return None
    return "summary-expired"


def _filter_index_items(items: list, cutoff: float):
    """返回 (keep, dropped[(entry, reason)])；非 dict 条目结构不明，原样保留。"""
    keep, dropped = [], []
    for entry in items:
        if not isinstance(entry, dict):
            keep.append(entry)
            continue
        reason = _workflow_index_drop_reason(entry, cutoff)
        if reason is None:
            keep.append(entry)
        else:
            dropped.append((entry, reason))
    return keep, dropped


def _sweep_workflow_indexes(cwds, cutoff: float, out: dict, dry_run: bool) -> None:
    report = {"examined": 0, "removed": 0, "kept": 0, "errors": 0, "examples": []}
    out["workflowIndexes"] = report
    projects = {os.path.normcase(str(Path(cwd).resolve())): Path(cwd)
                for cwd in [*cwds, *workflow_index.projects()]}
    for cwd in projects.values():
        try:
            result = workflow_index.prune(
                cwd, lambda items: _filter_index_items(items, cutoff), dry_run=dry_run,
            )
        except (OSError, ValueError) as exc:
            report["errors"] += 1
            _example_bucket(report, {"cwd": str(cwd), "reason": "unreadable", "detail": str(exc)})
            continue
        if result is None:
            continue
        keep, dropped = result
        report["examined"] += 1
        report["kept"] += len(keep)
        report["removed"] += len(dropped)
        for entry, reason in dropped[:_EXAMPLES_LIMIT]:
            _example_bucket(report, {"cwd": str(cwd), "reason": reason, "workflowId": entry.get("workflowId")})


def _git_worktree_remove(path: Path) -> bool:
    """副本是 git worktree 时先在主仓注销（.git 文件 → <main>/.git/worktrees/）。
    注销成功目录即被删除；失败则交由 rmtree 并 prune 注册表。"""
    pointer = path / ".git"
    try:
        if not pointer.is_file():
            return False
        text = pointer.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    if not text.startswith("gitdir:"):
        return False
    gitdir = Path(text.partition(":")[2].strip())
    if not gitdir.is_absolute():
        gitdir = (path / gitdir).resolve()
    if gitdir.parent.name != "worktrees":
        return False
    repo_root = gitdir.parent.parent.parent
    try:
        result = subprocess.run(["git", "-C", str(repo_root), "worktree", "remove",
                                 "--force", str(path)], capture_output=True, text=True,
                                timeout=120,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode == 0:
        return True
    try:
        subprocess.run(["git", "-C", str(repo_root), "worktree", "prune"],
                       capture_output=True, text=True, timeout=120,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def _copy_drop_reason(copy_dir: Path, delivered_path: str) -> str | None:
    """工作流副本能否回收：None=可删（无独有交付），否则返回保留原因。

    只有两种可删证据：副本为空/无文件（worktree 的 .git 指针文件不算交付），
    或 summary 的 delivered_path 指向副本之外且路径真实存在（交付已落地别处）。
    delivered_path 为 null/不可读/指向副本内/路径不存在 → 一律保留，绝不按
    目录 mtime/大小/hash 猜交付已落地。"""
    try:
        empty = not any(p.is_file() and p.name != ".git" for p in copy_dir.rglob("*"))
    except OSError:
        return "kept-unreadable"
    if empty:
        return None
    if not delivered_path:
        return "kept-deliverable-unverified"
    try:
        delivered = Path(delivered_path).resolve()
    except OSError:
        return "kept-deliverable-unverified"
    if not delivered.exists():
        return "kept-deliverable-unverified"
    if _path_within(delivered, copy_dir.resolve()):
        return "kept-deliverable-inside-copy"
    return None


def _sweep_workflow_copies(cwds, cutoff: float, out: dict, dry_run: bool) -> None:
    """回收可确认无独有交付的 stateDir/workcopies/<taskId>。

    三个条件缺一不可：stateDir 自身超保留窗、workflow-summary.json 可读、
    副本无独有交付（见 _copy_drop_reason）。stateDir 本身不删（证据与索引
    刷新仍指向它）。"""
    report = {"examined": 0, "removed": 0, "kept": 0, "errors": 0, "examples": []}
    out["workflowCopies"] = report
    for cwd in cwds:
        try:
            state_dirs = sorted(p for p in Path(cwd).glob(_WORKFLOW_DIR_PREFIX + "*")
                                if p.is_dir() and not p.is_symlink())
        except OSError as exc:
            report["errors"] += 1
            _example_bucket(report, {"cwd": str(cwd), "reason": "scan-failed",
                                     "detail": str(exc)})
            continue
        for state_dir in state_dirs:
            try:
                if state_dir.stat().st_mtime > cutoff:
                    continue
            except OSError as exc:
                report["errors"] += 1
                _example_bucket(report, {"stateDir": state_dir.name,
                                         "reason": "stat-failed", "detail": str(exc)})
                continue
            copies_root = state_dir / "workcopies"
            if not copies_root.is_dir():
                continue
            try:
                copies = sorted(p for p in copies_root.iterdir() if p.is_dir())
            except OSError as exc:
                report["errors"] += 1
                _example_bucket(report, {"stateDir": state_dir.name,
                                         "reason": "scan-failed", "detail": str(exc)})
                continue
            summary = read_json_dict(state_dir / "workflow-summary.json")
            final = summary.get("final_delivery") if summary else None
            delivered = str((final or {}).get("delivered_path") or "").strip() \
                if isinstance(final, dict) else ""
            for copy_dir in copies:
                report["examined"] += 1
                if copy_dir.is_symlink():
                    report["kept"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": copy_dir.name, "reason": "kept-symlink"})
                    continue
                if not _resolved_within(copy_dir, state_dir):
                    report["errors"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": str(copy_dir), "reason": "outside-stateDir"})
                    continue
                if not summary:
                    report["kept"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": copy_dir.name,
                                             "reason": "kept-summary-unreadable"})
                    continue
                reason = _copy_drop_reason(copy_dir, delivered)
                if reason is not None:
                    report["kept"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": copy_dir.name, "reason": reason})
                    continue
                if dry_run:
                    report["removed"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": copy_dir.name, "reason": "dry-run"})
                    continue
                try:
                    if not _git_worktree_remove(copy_dir):
                        _rmtree_force(copy_dir)
                except OSError as exc:
                    report["errors"] += 1
                    report["kept"] += 1
                    _example_bucket(report, {"stateDir": state_dir.name,
                                             "copy": copy_dir.name,
                                             "reason": "remove-failed", "detail": str(exc)})
                    print("guanjia: runs gc workcopy remove failed %s: %s" % (copy_dir, exc),
                          file=sys.stderr)
                    continue
                report["removed"] += 1
                _example_bucket(report, {"stateDir": state_dir.name, "copy": copy_dir.name})



# 通知不是账本（回执/chain-result 才是），且"已消费"必须由 ack 证明：只有 run
# 目录在案且有 notification-ack.json、且通知文件与 ack 都超保留窗才删；未 ack /
# run 已不存在的不按已消费删（主会话可能还没读到）。
# RESERVED_NAMES 继续挡住主扫描循环（非 run 目录不进 run 判定）。
def _gc_notifications(runs_root: Path, cutoff: float, out: dict, dry_run: bool) -> None:
    report = {"examined": 0, "removed": 0, "kept": 0, "errors": 0, "examples": []}
    out["consumedNotifications"] = report
    consumed = []
    for seq, run_id, notif, created in notifications.records(runs_root, dry_run=dry_run):
        report["examined"] += 1
        run_dir = runs_root / run_id
        ack = run_dir / "notification-ack.json"
        if fs_safety.is_link_or_junction(run_dir) or fs_safety.is_link_or_junction(ack):
            report["kept"] += 1
            continue
        if created > cutoff or not ack.is_file():
            report["kept"] += 1
            continue
        try:
            if ack.stat().st_mtime > cutoff:
                report["kept"] += 1
                continue
        except FileNotFoundError:
            report["kept"] += 1
            continue
        ack_data = read_json_dict(ack)
        if ack_data.get("acknowledged") is not True or ack_data.get("eventId") != notif["eventId"]:
            report["kept"] += 1
            continue
        consumed.append(seq)
        _example_bucket(report, {"notification": notif["notificationId"], "reason": "consumed"})
    if not dry_run:
        notifications.remove(runs_root, consumed)
    report["removed"] = len(consumed)
    if consumed:
        out["removedNotifications"] = len(consumed)


def maybe_auto_collect(runs_root, *, now: float | None = None) -> dict | None:
    """status 尾部挂的自动 GC 入口（调用方负责兜异常）：每小时最多一次；
    首次触发只 dry_run 统计、连续第二次触发才真删（灰度：先看统计再动手）。
    磁盘维护（housekeeping）同点挂载但按天节流，报告并入返回值的
    housekeeping 键。通过短 SQLite 事务认领这一轮，扫描期间不持数据库写锁。"""
    runs_root = Path(runs_root)
    if not runs_root.is_dir():
        return None
    now = time.time() if now is None else now
    with db.transaction() as conn:
        state = db.read_kv(conn, GC_STATE_KEY, {})
        last = state.get("lastTriggerAt")
        if isinstance(last, (int, float)) and now - last < GC_MIN_INTERVAL_SECONDS:
            return None
        db.write_kv(conn, GC_STATE_KEY, {**state, "lastTriggerAt": now})
    dry_runs = state.get("dryRunCount")
    dry_runs = dry_runs if isinstance(dry_runs, int) and dry_runs >= 0 else 0
    if state.get("scopeVersion") != GC_SCOPE_VERSION:
        dry_runs = 0  # 删除范围变了（升级）：灰度重新起算，新范围首触发必 dry-run
    dry_run = dry_runs < 1  # 首次触发只统计整目录回收，下一轮才真删
    # 可弃临时产物（2 小时窗）不受灰度限制：首轮自动触发即清理，无需人工
    # 连续触发两次才能压下 wb-attempt-* 的磁盘占用。
    result = collect_garbage(runs_root, dry_run=dry_run, force_temp=True)
    housekeeping_report = None
    last_housekeeping = state.get("lastHousekeepingAt")
    if (not isinstance(last_housekeeping, (int, float))
            or now - last_housekeeping >= HOUSEKEEPING_MIN_INTERVAL_SECONDS):
        housekeeping_report = _run_housekeeping(now, runs_root, dry_run)
        last_housekeeping = now
    if housekeeping_report is not None:
        result["housekeeping"] = housekeeping_report
    summary = {key: result.get(key) for key in
               ("examined", "removed", "removedSessions", "kept", "errors", "deferred")}
    finished = {
        "schema": GC_STATE_SCHEMA,
        "scopeVersion": GC_SCOPE_VERSION,
        "lastTriggerAt": now,
        "lastTriggerAtIso": now_iso(),
        "dryRunCount": dry_runs + 1,
        "lastMode": "dry-run" if dry_run else "delete",
        "lastHousekeepingAt": last_housekeeping,
        "lastResult": summary,
    }
    with db.transaction() as conn:
        if db.read_kv(conn, GC_STATE_KEY, {}).get("lastTriggerAt") == now:
            db.write_kv(conn, GC_STATE_KEY, finished)
    print("guanjia: runs gc (%s): %s" % ("dry-run" if dry_run else "delete",
                                         json.dumps(summary, ensure_ascii=False)),
          file=sys.stderr)
    return {**result, "triggered": True}


def _run_housekeeping(now: float, runs_root: Path, dry_run: bool) -> dict:
    """磁盘维护入口：任何异常都收敛成 errors 报告，绝不拖垮 GC 主流程。"""
    try:
        return housekeeping.run_housekeeping(runtime_config.data_dir(), runs_root,
                                             now=now, dry_run=dry_run)
    except Exception as exc:
        print("guanjia: housekeeping failed: %r" % exc, file=sys.stderr)
        return {"dryRun": bool(dry_run), "removed": 0, "errors": 1,
                "detail": "%s: %s" % (type(exc).__name__, exc)}
