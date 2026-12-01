# -*- coding: utf-8 -*-
"""butler_lib.runs_gc — 终态 run 目录回收。

纪律：
- 只回收"证据链已闭环且足够陈旧"的 run：receipt/chain-result 在案且
  dispatch_contract.settlement_state 非 None（已定态）、定案距今超过阈值、
  runner.pid 在案时进程确死（pid+createTime 校验，复用
  process_identity）。缺一不可——无回执的在飞 run 一律保留（收口归
  recovery.reap_stale_runs，删除归本模块，两步绝不合并）。
- unknown 不伪造终态，只在有独立失败证据时删证据：facts.execution.status
  已是 failed/not_sent，或 runner.pid 确认进程已死，且定案超窗 → 可删。
  无证据的 unknown 继续保留（可能仍在执行，删除即毁证）。
- 已定态的取消请求不算"未决"：结果已定案，stop 后自然完成的 run
  不因残留 cancel-request 永久滞留。unknown/缺失定态下刚请求停止（未过
  recovery 宽限）的 run 由 recovery 收口，GC 不抢删证据；过了宽限仍无
  回执且进程已死的，按失败证据回收。
- runner.pid 缺失视为满足探活条件：终态 run 无活进程是常态，不能因证据
  文件缺失而永久保留垃圾；但 pid 在案而无法证死（探活失败/身份不符/文件
  损坏）一律保留——与 recovery 的 fail-closed 同款纪律，绝不误删活进程。
- managed-sessions/<runId> 条目（.json 文件或 qoder-home/ 目录树）只随其 run
  目录一起删（绝不独立判断），未定态 run 的条目绝不触碰。直接 rmtree 不归档；
  dry_run 只统计不删。
- 第一层回收只修剪 run 内的可弃临时产物（wb-attempt-*/CLI 原始日志/浏览器中间
  产物）、有 ack 证明的已消费通知、过期 workflow 定位索引、无独有交付的工作流
  副本：证据文件与 run 目录本身不在这里删；判不了的一律保留并计 kept。临时产物
  用独立的 2 小时窗口（TEMP_WORKDIR_MAX_AGE_SECONDS），与续聊/审计骨架的 24 小时
  保留期解耦——骨架（order/receipt/chain-result/native-*/managed-sessions）满
  24 小时才随 run 整体回收。
- 无失败证据的 unknown run 不再永久滞留：无活进程（或无 runner.pid）且定案超过
  UNKNOWN_ORPHAN_MAX_AGE_SECONDS 时按僵尸回收；有活进程/无法证死一律保留。
- 自动触发每小时最多一次（时间戳/触发计数落 data_dir()/last-gc.json）；
  首次触发只 dry_run 统计整目录回收，连续第二次触发才真删——保守灰度；可弃
  临时产物的 2 小时窗口不受灰度限制，自动触发首轮即清理。单目录异常跳过并
  计数，绝不中断整批（fail-fast）。低频磁盘维护（housekeeping）挂在同一触发
  点但按天节流，报告并入返回值，异常不拖垮 GC。
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

from . import dispatch_contract, fs_safety, housekeeping, managed_cli, process_identity, runtime_config
from .dispatch_contract import TERMINAL_DISPATCH_STATES as _TERMINAL_DISPATCH_STATES
from .dispatch_contract import dispatch_state as _derive_dispatch_state
from .recovery import (CANCEL_GRACE_SECONDS, CANCEL_REQUEST_FILENAME,
                       RUNNER_PID_FILENAME)
from .storage import file_lock, iso_epoch, now_iso, write_json

GC_STATE_FILENAME = "last-gc.json"
GC_STATE_SCHEMA = "butler-runs-gc/1"
# 删除范围版本：last-gc.json 跨升级持久，范围变化时 dryRunCount 归零重新
# 灰度——否则旧版本攒下的 dry-run 计数会让升级后首次触发直接真删，"首次
# 触发只统计"的承诺对升级用户落空。范围变更必须重新起算灰度。
GC_SCOPE_VERSION = 5
GC_MIN_INTERVAL_SECONDS = 3600  # 自动触发节流：每小时最多一次
# 第一层临时产物（wb-attempt-*/CLI 原始日志/浏览器中间产物）独立保留窗：run
# 结束后 2 小时即清，续聊/审计骨架仍按 24 小时保留（避免与跨轮 continueFrom 冲突）。
TEMP_WORKDIR_MAX_AGE_SECONDS = 2 * 3600
# 无失败证据的 unknown run 的僵尸兜底窗：超过即按回收处理，防永久滞留。
UNKNOWN_ORPHAN_MAX_AGE_SECONDS = 24 * 3600
# 孤儿清扫的指针新鲜度门：managed_cli.reserve 在锁内写指针后，run 目录要等
# 调用方下一步才创建（毫秒~几十毫秒窗口）——刚写过的指针指向不存在的 run
# 目录 ≠ 链已死，可能是正在建立。指针 1 小时内动过就跳过本轮清扫。
_ORPHAN_SWEEP_MIN_AGE_S = 3600
# 单次真删上限：GC 挂在 status 尾部，一次排空几百个目录会把 status 拖到
# 十秒级；分批（每小时 100 个）让积压平滑排空，单次成本稳定在秒内。
GC_DELETE_CAP_PER_TRIGGER = 100
# 第一层回收（run 目录内临时产物）：只修剪已知可弃的中间态，证据文件与
# 整个 run 目录的删除不在这里（后者由上面的定态判定负责）。
_RUN_TEMP_DIR_PREFIXES = ("wb-attempt-",)  # 单轮 workbuddy 在 run 内建的临时 home
_RUN_TEMP_LOG_PREFIXES = ("workbuddy-cli", "antigravity-cli")  # 原始 CLI 日志前缀
_RUN_TEMP_LOG_SUFFIXES = (".stdout.log", ".stderr.log")  # 原始 CLI 标准输出/错误日志
# 证据文件：任何回收路径都绕开（Qoder 续聊身份核验读 native-io.log，steer-* 是
# 转向账本；其余是回执/验收/监视证据）。按名字前缀判定，避免未来变体被误删。
_RUN_EVIDENCE_NAMES = frozenset({
    "order.json", "receipt.json", "chain-result.json", "native-turn.json",
    "native-reply.txt", "native-io.log", "notification-ack.json",
    "selected-account.json", "runner.pid", "monitor-expected.json",
    "acceptance-diagnostics.json",
})
_RUN_EVIDENCE_PREFIXES = ("steer-",)
# browser/ 内只清中间产物：journal.json 是发送状态机账本、evidence.json 是
# 外部证据、reply.md 是网页 run 的回复正文，三者同样不可再生。
_BROWSER_KEEP_NAMES = frozenset({"evidence.json", "journal.json", "reply.md"})
# workflow 定位索引（cwd 下指针表，mcp_server 维护最新在前/上限 20）：文件名与
# schema 是跨进程文件约定；GC 属 butler_lib 层，不能反向依赖 runtime/mcp，故在
# 这里按同一纪律（file_lock + storage.write_json 原子写）只删过期条目。
_WORKFLOW_INDEX_NAME = ".butler-workflow-index.json"
_WORKFLOW_INDEX_SCHEMA = "butler-workflow-index/1"
_WORKFLOW_DIR_PREFIX = ".butler-workflow-"
# 磁盘维护按天节流：单轮可能遍历数百 MB 缓存，比 GC 本身贵一个量级，
# 挂在每小时触发的 GC 尾部但每天最多跑一次。
HOUSEKEEPING_MIN_INTERVAL_SECONDS = 86400
from .storage import RESERVED_RUNS_NAMES as RESERVED_NAMES
_EXAMPLES_LIMIT = 10
# 已定态全词表：终态三元组 + 真正未发送（requestAccepted 非 True 的 not_sent）。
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
    pids = pid_source() if pid_source is not None else _system_pid_set()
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
    request = managed_cli.read(request_path)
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
    receipt = managed_cli.read(run_dir / "receipt.json")
  # chain-result 是全量大文件（含回复正文），只在 receipt 缺失时才读——receipt
  # 在案而非终态（unknown/not_sent）的 run 本来就必须保留，读 chain 也改变不了
  # 判定，白付大文件读会把每次触发拖到秒级以上。
    chain = None
    if not receipt:
        chain = managed_cli.read(run_dir / "chain-result.json")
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
                pids = pid_source() if pid_source is not None else _system_pid_set()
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


def _system_pid_set() -> set | None:
    """全量系统 PID 表（tasklist 一次 ≈0.5s）：批量预筛替代逐 run 探活——
    逐个 process_identity.is_alive 每次要起一个 tasklist 子进程，几百个
    候选会拖到分钟级。与 process_identity._os_alive 同源同判（同一种
    输出解析），表内缺失即确死；表内命中仍要 is_alive 按 createTime 核
    身份（防 PID 复用）。tasklist 不可用 → None（回退逐个探活，正确性优先）。"""
    try:
        result = subprocess.run(["tasklist", "/NH"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=30,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return None
    if result.returncode != 0:
        return None
    pids = set()
    for line in (result.stdout or "").splitlines():
        tokens = line.split()
        if len(tokens) >= 2 and tokens[1].isdigit():
            pids.add(int(tokens[1]))
    return pids or None


def runner_pid_dead(run_dir: Path, pid_set: set | None) -> bool:
    """runner.pid 在案时进程是否确死。pid 无法解析/探活失败/无法证实死亡
    → False（保留，fail-closed）；pid 文件缺失由调用方视为满足，不进这里。
    createTime 只与 runner.pid 里的 pid 配对（语义同 recovery._run_pid_identity）。"""
    meta = managed_cli.read(run_dir / RUNNER_PID_FILENAME)
    try:
        pid = int(meta.get("pid"))
    except (TypeError, ValueError):
        return False
    try:
        create = int(meta.get("createTime")) if meta.get("createTime") is not None else None
    except (TypeError, ValueError):
        create = None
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
            self._pids = _system_pid_set()
            self._loaded = True
        return self._pids


# ---------------------------------------------------------------------------
# collect_garbage：主入口
# ---------------------------------------------------------------------------

_rmtree_force = fs_safety.rmtree_force


def collect_garbage(runs_root, *, older_than_days: float = 1, dry_run: bool = False,
                    force_temp: bool = False) -> dict:
    """删除满足全部安全条件的已定态 run 目录 + 其 managed-sessions/<runId> 条目。

    安全条件（缺一不可）：receipt.json 或 chain-result.json 在案且
    settlement_state 非 None（completed/failed/cancelled，含真正 not_sent）；
    定案时间（回执文件 mtime/回执内时间戳，绝不取会被 ack 刷新的目录 mtime）
    距今 > older_than_days；runner.pid 存在时进程已死（pid 文件缺失视为满足）。
    unknown 回执不伪造终态：仅当 facts.execution.status ∈ {failed,not_sent}
    或 runner 确认已死时按"删证据"处理。返回 {examined, removed,
    removedSessions, kept, examples}（另附 dryRun/errors/deferred 诊断键，以及
    第一层回收分报告 workdirs/consumedNotifications/workflowIndexes/
    workflowCopies——各自 examined/removed/kept/errors/examples）。
    dry_run 只统计不删；真删按 GC_DELETE_CAP_PER_TRIGGER 分批（最老优先），
    其余计入 deferred 等下一轮触发。force_temp=True 时第一层可弃临时产物不受
    dry_run 灰度限制（自动触发首轮即清 2 小时窗口外的 wb-attempt-*/CLI 日志）。"""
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
    _gc_notifications(runs_root, cutoff, out, dry_run)
    _sweep_run_workdirs(children, temp_cutoff, out, dry_run and not force_temp)
    _sweep_workflow_indexes(cwds, cutoff, out, dry_run)
    _sweep_workflow_copies(cwds, cutoff, out, dry_run)
    return out


def _remove_session_entry(runs_root: Path, run_id: str, out: dict, dry_run: bool) -> None:
    """回收 runs/<runId> 对应的会话条目（qoder-home/ 目录树 + .json 指针 + .lock）。

    多轮管理型会话共用首轮的 sessionId（managed_cli.reserve 的指针文件记
    lastRunId，目录即会话 home，HOME 重定向在里面）：指针指向别的轮次且该轮
    run 目录还在 = 会话仍活跃，删条目/目录会炸 continueFrom/steer，必须拦住。
    只有指针指自己（无后续轮）或指针指向的 run 目录已不存在（后续
    轮已被本 GC 回收）才允许回收；dry_run 只统计不删。
    managed-sessions/<runId>/qoder-home 是 CLI 执行者的完整 home 档（.auth/
    .cache/.exe 等大量文件）——只删 .json 会把目录树整个漏掉，
    会话目录会不断积累。

    删除全程持 <sid>.lock（与 managed_cli.reserve 同锁互斥）：reserve 在锁内
    写指针后 run 目录才由调用方创建，无锁删除会在"指针已写、run 目录未建"
    的窗口里误判孤儿并炸掉刚建立的续聊链；锁内复查指针后再动手。
    删除顺序 = home 树 → 指针：home 树删除失败（杀毒/索引器瞬时占用）时保留
    指针等下轮重试——指针先没了会让孤儿清扫永远摸不到这棵树，"泄漏"换个
    形态回归。.lock 文件最后在锁释放后尽力删（他人持有时 unlink 失败即留给
    下轮）。"""
    ms_entry = runs_root / "managed-sessions" / run_id
    lock_file = runs_root / "managed-sessions" / (run_id + ".lock")
    session_file = runs_root / "managed-sessions" / (run_id + ".json")

    if not ms_entry.exists() and not session_file.is_file():
        return  # 纯 run 回收（该 run 从无会话条目）：进锁即经 storage.site_lock
        # 的 path.parent.mkdir 在 runs 根上凭空创建 managed-sessions/ 空目录
        # 无条目可处理时绝不
        # 进锁/建目录。检查后到锁前条目才出现的窗口无风险：能写本条目的只有
        # reserve（同 <runId>.lock 互斥），而它写的一定是 lastRunId=新 runId
        # 的首轮指针（续轮要求 <sid>.json 已在案，不会走到"两皆缺失"分支），
        # 与刚回收的这个 runId 无关，本就没有要删的东西。

    def _pointer_active() -> bool:
        state = managed_cli.read(session_file) if session_file.is_file() else None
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
            state = managed_cli.read(state_file)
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
    for entry in run_dir.iterdir():
        name = entry.name
        if _is_evidence_name(name) or entry.is_symlink():
            continue  # 证据不碰；链接不跟随（删链接会误伤工作区外目标）
        if entry.is_dir() and name.startswith(_RUN_TEMP_DIR_PREFIXES):
            yield entry
        elif entry.is_file() and (name.startswith(_RUN_TEMP_LOG_PREFIXES)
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
    """修剪超保留窗 run 目录内的临时 home/CLI 日志/浏览器中间产物。

    双闸：run 目录自身 mtime 超窗（活跃 run 的写入会刷新它）且条目 mtime 超窗；
    不删证据文件、不删 run 目录本身（后者只归定态判定）。删除失败如实计
    errors/kept 并保留原路径；真删按 GC_DELETE_CAP_PER_TRIGGER 分批。"""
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
    """订单 cwd 落在 stateDir/workcopies/<task> 时，补上 stateDir 与其父目录
    （提交时的项目 cwd）——workflow 索引与 workcopies 都在那里，仅按订单 cwd
    找会永远找不到。以 `.butler-workflow-` 目录段为唯一锚，路径段对齐才补，
    不做祖先遍历猜测。"""
    for part in (path, *path.parents):
        if part.name.startswith(_WORKFLOW_DIR_PREFIX):
            return [part, part.parent]
    return []


def _workspace_cwds(children) -> list:
    """runs 根可发现的 cwd：读 run 的 order.json `cwd`，去重且目录仍存在。

    索引/工作流副本只在这批 cwd 里找——索引指针的权威来源就是提交时的 order；
    工作流任务的订单 cwd 是副本目录，按 _workflow_owner_cwds 补回项目 cwd。"""
    cwds = {}
    for child in children:
        if not child.is_dir() or child.name in RESERVED_NAMES:
            continue
        raw = managed_cli.read(child / "order.json").get("cwd")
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
    summary = managed_cli.read(state_dir / "workflow-summary.json")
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
    """清理 cwd 下 .butler-workflow-index.json 的过期定位指针。

    写回沿用同一纪律：file_lock(<index>.lock) 内重读再写（并发 _workflow_index_add
    刚插入的条目不会被旧快照覆盖），storage.write_json 原子替换。索引损坏时保留
    原样并计 errors——绝不按猜测重建。"""
    report = {"examined": 0, "removed": 0, "kept": 0, "errors": 0, "examples": []}
    out["workflowIndexes"] = report
    for cwd in cwds:
        idx = Path(cwd) / _WORKFLOW_INDEX_NAME
        if not idx.is_file():
            continue
        report["examined"] += 1
        if dry_run:
            try:
                raw = json.loads(idx.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                report["errors"] += 1
                _example_bucket(report, {"index": str(idx), "reason": "unreadable",
                                         "detail": str(exc)})
                continue
            if not isinstance(raw, dict) or not isinstance(raw.get("workflows"), list):
                report["errors"] += 1
                _example_bucket(report, {"index": str(idx), "reason": "malformed"})
                continue
            keep, dropped = _filter_index_items(raw["workflows"], cutoff)
            report["removed"] += len(dropped)
            report["kept"] += len(keep)
            for entry, reason in dropped[:_EXAMPLES_LIMIT]:
                _example_bucket(report, {"index": str(idx), "reason": reason,
                                         "workflowId": entry.get("workflowId")})
            continue
        try:
            with file_lock(idx.with_suffix(".lock")):
                raw = json.loads(idx.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or not isinstance(raw.get("workflows"), list):
                    raise ValueError("索引结构不可信（workflows 非数组）")
                keep, dropped = _filter_index_items(raw["workflows"], cutoff)
                if dropped:
                    write_json(idx, {"schema": raw.get("schema") or _WORKFLOW_INDEX_SCHEMA,
                                     "workflows": keep})
                    report["removed"] += len(dropped)  # 写回成功后才计数
                    for entry, reason in dropped[:_EXAMPLES_LIMIT]:
                        _example_bucket(report, {"index": str(idx), "reason": reason,
                                                 "workflowId": entry.get("workflowId")})
                report["kept"] += len(keep)
        except (OSError, ValueError) as exc:
            report["errors"] += 1  # 损坏/不可写：保留原样，如实计数
            _example_bucket(report, {"index": str(idx), "reason": "unreadable",
                                     "detail": str(exc)})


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
            summary = managed_cli.read(state_dir / "workflow-summary.json")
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
# run 已不存在的不按已消费删（主会话可能还没读到）。journal.jsonl 仍按保尾截断。
# RESERVED_NAMES 继续挡住主扫描循环（非 run 目录不进 run 判定）。
_NOTIFICATIONS_JOURNAL_KEEP = 300


def _notification_run_id(path: Path) -> str | None:
    """notif-<seq>-<runId>.json（routes._notify 命名约定）→ runId。

    runId 必须是单个目录名（拒绝分隔符/点目录）：文件名驱动路径拼接，绝不允许
    用文件名把 ack 探测带出 runs 根。"""
    stem = path.name[:-len(".json")] if path.name.endswith(".json") else ""
    parts = stem.split("-", 2)
    if len(parts) != 3 or parts[0] != "notif" or not parts[2]:
        return None
    run_id = parts[2]
    if Path(run_id).name != run_id or run_id in (".", ".."):
        return None
    return run_id


def _gc_notifications(runs_root: Path, cutoff: float, out: dict, dry_run: bool) -> None:
    ndir = Path(runs_root) / "notifications"
    report = {"examined": 0, "removed": 0, "kept": 0, "errors": 0, "examples": []}
    out["consumedNotifications"] = report
    try:
        for f in sorted(ndir.glob("notif-*.json")):
            report["examined"] += 1
            run_id = _notification_run_id(f)
            run_dir = (Path(runs_root) / run_id) if run_id else None
            ack = (run_dir / "notification-ack.json") if run_dir is not None else None
            if run_dir is None or not run_dir.is_dir() or not ack.is_file():
                report["kept"] += 1  # 未 ack / run 不在案：不按已消费删
                continue
            try:
                if f.stat().st_mtime > cutoff or ack.stat().st_mtime > cutoff:
                    report["kept"] += 1  # 未到保留窗截止
                    continue
            except OSError as exc:
                report["errors"] += 1
                _example_bucket(report, {"notification": f.name, "reason": "stat-failed",
                                         "detail": str(exc)})
                continue
            notif = managed_cli.read(f)
            ack_data = managed_cli.read(ack)
            event = notif.get("eventId")
            if event and ack_data.get("eventId") and ack_data["eventId"] != event:
                report["kept"] += 1  # 同一 run 的后续轮已重新 ack：旧通知消费证据不成立
                continue
            if not dry_run:
                try:
                    f.unlink()
                except OSError as exc:
                    report["errors"] += 1
                    report["kept"] += 1
                    _example_bucket(report, {"notification": f.name,
                                             "reason": "remove-failed", "detail": str(exc)})
                    print("guanjia: runs gc notification remove failed %s: %s"
                          % (f, exc), file=sys.stderr)
                    continue
            report["removed"] += 1
            _example_bucket(report, {"notification": f.name, "reason": "consumed"})
        nj = ndir / "journal.jsonl"
        if nj.is_file():
          # 与 routes._trim_journal 同款：锁内读改写 + .tmp + os.replace。
          # 裸 open("w") 截断会吞掉并发 _notify 追加的行，进程被杀还可能留
          # 下半截 journal；routes._notify 持同一把 .lock 追加，锁口径一致。
            with file_lock(nj.with_suffix(".lock")):
                with nj.open("r", encoding="utf-8") as fh:
                    lines = fh.readlines()
                if len(lines) > _NOTIFICATIONS_JOURNAL_KEEP:
                    if not dry_run:
                        tmp = nj.with_suffix(".jsonl.tmp")
                        tmp.write_text("".join(lines[-_NOTIFICATIONS_JOURNAL_KEEP:]),
                                       encoding="utf-8")
                        os.replace(tmp, nj)
                    report["removed"] += 1
    except OSError as exc:
        print("guanjia: runs gc notifications failed: %s" % exc, file=sys.stderr)
        report["errors"] += 1
        out["errors"] += 1
        return
    if report["removed"]:
        out["removedNotifications"] = report["removed"]


# ---------------------------------------------------------------------------
# 自动触发（每小时最多一次，灰度先 dry_run）
# ---------------------------------------------------------------------------

def maybe_auto_collect(runs_root, *, now: float | None = None) -> dict | None:
    """status 尾部挂的自动 GC 入口（调用方负责兜异常）：每小时最多一次；
    首次触发只 dry_run 统计、连续第二次触发才真删（灰度：先看统计再动手）。
    磁盘维护（housekeeping）同点挂载但按天节流，报告并入返回值的
    housekeeping 键。触发时间/计数/维护时间落 data_dir()/last-gc.json。不加锁：
    双 MCP 并发同时触发时 rmtree 失败会被按目录计数跳过、状态文件后写覆盖先写，
    代价可忽略；为 GC 加长持锁反而会阻塞并发 status。"""
    runs_root = Path(runs_root)
    if not runs_root.is_dir():
        return None
    now = time.time() if now is None else now
    state = managed_cli.read(runtime_config.data_dir() / GC_STATE_FILENAME)
    last = state.get("lastTriggerAt")
    if isinstance(last, (int, float)) and now - last < GC_MIN_INTERVAL_SECONDS:
        return None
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
    write_json(runtime_config.data_dir() / GC_STATE_FILENAME, {
        "schema": GC_STATE_SCHEMA,
        "scopeVersion": GC_SCOPE_VERSION,
        "lastTriggerAt": now,
        "lastTriggerAtIso": now_iso(),
        "dryRunCount": dry_runs + 1,
        "lastMode": "dry-run" if dry_run else "delete",
        "lastHousekeepingAt": last_housekeeping,
        "lastResult": summary,
    })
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
