# -*- coding: utf-8 -*-
"""butler_lib/mcp_workflow_runner.py — MCP 多任务工作流的分离执行体。

MCP guanjia_dispatch 只单任务派工；多任务工作流接入 butler_lib.orchestrator
（DAG 编排器）。与 mcp_dispatch_runner 同款纪律：ZCode 宿主对 tools/call 有 30 秒
硬超时，而整条工作流（逐个执行任务，常 2 分钟+）必然超时——因此
mcp_server.guanjia_workflow 把 plan 落盘后用本模块作为**分离子进程**执行编排，
服务器立即返回。

用法（由 mcp_server 自动启动；也可手动重放/诊断）：
    python -m butler_lib.mcp_workflow_runner <plan.json> <state_dir> <summary输出路径>
    python -m butler_lib.mcp_workflow_runner --resume <state_dir> <summary输出路径>
       （续跑模式：从 <state_dir>/orchestrator-state.json 读完整 plan
        重放未完成部分；证据门控由 orchestrator.resume() 继承，本模块不另造判定）

plan 结构（对齐 butler_lib.dag / orchestrator）：
    {"original_request": str, "plan_revision": int, "cwd"?: str,
     "projectContext"?: str,
     "tasks": [{"id": str, "backend": str(执行者产品名), "goal": str,
                "deps": [str], "stage": int,
                "outputs"?: [str|dict] | "expectedArtifacts"?: [dict],
                "artifacts"?: [dict|str],
                "acceptance"?: [dict], "allowedPaths"?: [str],
                "projectContext"?: str, "cwd"?: str, "fallback_backends"?: [str]}]}

职责（全部复用现有层，无任何旁路）：
1. 读 plan JSON（UTF-8）；
2. 若设置了 GUANJIA_RUNS_ROOT（与 mcp_server 同款语义：离线测试/隔离运行时根
   重定向），使用公共账本根——receipt/dispatch-journal 与
   mcp_server 读写同一 runs/ 账本（状态源唯一）；
3. 构造 butler_lib.orchestrator.Orchestrator（state_dir=状态目录，
   状态文件 orchestrator-state.json 是唯一编排状态入口），executor=每任务组订单
   调 routes.execute（参考 mcp_server 现有 dispatch 组单逻辑）：
   - promptFile 每任务唯一：cwd/order-prompt-<taskId>-<runId>.md（不互相覆盖）；
   - artifacts / expectedArtifacts 双字段都传（expectedArtifacts 缺省时由
     outputs 归一化：str 条目补 {"path": …}）；
   - 权限门/费用门/契约闸/重复派工闸全部由 routes.execute 继承，无旁路；
4. 默认串行，显式开启后只允许工作目录分离的同阶段任务并行；
5. summary（orchestrator.run 返回值 + 工作流元数据）原子落盘输出路径
   （.tmp + os.replace）；执行异常也落 summary（error=E_WORKFLOW_EXCEPTION，
   防在途态永久卡 running）。

exit code：summary 无 error → 0；有 error（含 E_BAD_PLAN/E_INVALID_PLAN）→ 1；
参数用法错误 → 2。本模块不向控制台打印（stdout/stderr 由启动方重定向到日志）。
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import time
import traceback
import uuid
from pathlib import Path

SUMMARY_SCHEMA = "butler-workflow-summary/1"


class _WorkflowAlreadyRunning(Exception):
    pass


@contextlib.contextmanager
def _single_flight(state_dir):
    """stateDir/.runner.lock 非阻塞排他锁（单飞闸）：并发 run/resume 时第二个
    runner 抢锁失败 → _WorkflowAlreadyRunning，拒绝同目录双执行/状态丢失更新。
    持锁覆盖整个编排生命周期，关闭文件即释放。"""
    lock_path = Path(state_dir) / ".runner.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise _WorkflowAlreadyRunning(str(lock_path))
        yield
    finally:
        fh.close()


def _isolation_groups(plan: dict) -> dict:
    """共享同一源目录的 >=2 个非 reply_only 任务 → 派发时将被独立工作副本隔离。
    提交闸（workflow_parallelism）与惰性隔离计划（isolation_map）共用此判定，
    避免两处口径漂移。返回 {源目录: [task, ...]}（仅含会被隔离的组）。"""
    import routes
    from butler_lib.backends import get_backend
    groups = {}
    for t in plan.get("tasks") or []:
        backend = routes.backend_name(t.get("backend"))
        if backend is None:
            continue
        try:
            if get_backend(backend).reply_only:
                continue
        except Exception:
            continue
        cwd = t.get("cwd") or plan.get("cwd")
        if not cwd:
            continue
        groups.setdefault(str(Path(cwd).resolve()), []).append(t)
    return {src: ts for src, ts in groups.items()
            if len(ts) >= 2 and Path(src).is_dir()}


def workflow_parallelism(plan: dict) -> int:
    workers = plan.get("maxParallel", 1)
    if type(workers) is not int or not 1 <= workers <= 16:
        raise ValueError("maxParallel 必须是 1 到 16 的整数")
    if workers == 1:
        return workers
    isolated = {t.get("id") for ts in _isolation_groups(plan).values() for t in ts}
    stages = {}
    for task in plan["tasks"]:
        raw_cwd = task.get("cwd") or plan.get("cwd")
        if not isinstance(raw_cwd, str) or not Path(raw_cwd).is_absolute():
            raise ValueError("并行任务需要独立的绝对工作目录")
        cwd = Path(raw_cwd).resolve()
        if any(not Path(path).resolve().is_relative_to(cwd) for path in (task.get("allowedPaths") or ())):
            raise ValueError("并行任务的允许路径必须留在各自的工作目录内")
        if task.get("id") in isolated:
  # 运行期将隔离到独立副本：以未来副本路径参与重叠判定
            cwd = cwd / "workcopies" / str(task.get("id"))
        peers = stages.setdefault(task.get("stage", 1), [])
        if any(cwd.is_relative_to(peer) or peer.is_relative_to(cwd) for peer in peers):
            raise ValueError("同阶段并行任务的工作目录不能重叠")
        peers.append(cwd)
    return workers


def workflow_dependency_warnings(plan: dict) -> list[str]:
    """提交期依赖断链预警（只警告不阻断；mcp_tools_workflow 提交回执 warnings 消费）。

    触发条件（三者同时成立）：maxParallel>1、存在共享同目录的多任务
    （_isolation_groups 判定，与运行期 workcopy 隔离同口径）、plan 里有 deps
    依赖边。此时 workcopy 隔离与用户直觉相悖：线性依赖链的产物仅经"副本种子"
    单链继承，未声明依赖的并行兄弟任务产物互相不可见——提交时一句预警，
    免得运行期静默失败几分钟后才暴露。用户就是要并行跑互不相干任务时，
    警告可忽略（不阻断提交）。"""
    workers = plan.get("maxParallel", 1)
    if type(workers) is not int or workers <= 1:
        return []
    groups = _isolation_groups(plan)
    if not groups or not any(t.get("deps") for t in plan.get("tasks") or []):
        return []
    involved = "；".join("%s（任务 %s）" % (src, ", ".join(str(t.get("id")) for t in ts))
                        for src, ts in sorted(groups.items()))
    return ["maxParallel=%d 且多任务共享同一目录（%s）且有 deps 依赖边：并行+共享目录"
            "会做 workcopy 隔离，上游任务产物对下游任务不可见；如需文件传递请改串行"
            "（maxParallel=1）或让各任务用独立目录" % (workers, involved)]


def _bootstrap_sys_path() -> None:
    """支持 `python -m butler_lib.mcp_workflow_runner`（包内）与直接脚本运行
    （此时把 routes.py 所在的上级目录插入 sys.path）。"""
    if __package__ in (None, ""):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _resolve_runs_root() -> Path:
    """runs/ 账本根的确定化解析：
    - GUANJIA_RUNS_ROOT 优先（离线测试/隔离运行时的根重定向，与 mcp_server
      _runs_root() 同一语义）；
    - 未配置时回退 butler_lib 上级的 runs/（guanjia 仓库布局下即 routes.RUNS
      的默认值，与 mcp_server._runs_root() 默认同源）——**绝不返回 None**。

    为什么不能"未配置→None"：orchestrator._dispatched_disposition 只在 runs_root
    已传时启用防重复派工证据门（runs/<runId>/chain-result.json 的 accepted 为最终
    业务验收；仅 receipt → needs_review）。runs_root=None 会静默关闭证据门、
    恢复时无条件重置重派——违反"生产路径零自动 reset"的恢复语义。账本路径必须
    有确定值，证据门必须始终启用。
    """
    import routes
    return routes.runs_root()


def _norm_outputs_to_expected(outputs) -> list:
    """task.outputs（str|dict 混合）→ expectedArtifacts 归一化（str 条目补 {"path": o}）。
    routes.validate_order_contract 对 expectedArtifacts 条目取 .get("path")，
    纯 str 会炸，故统一归一化为 dict。"""
    out = []
    for o in (outputs or []):
        out.append(o if isinstance(o, dict) else {"path": str(o)})
    return out


def task_missing_deliverable(task: dict) -> bool:
    """任务是否未声明任何可验收交付（True=缺声明，运行期组单必被拒）。

    口径 = build_task_order 运行时闸：expectedArtifacts 优先（非 None 即整体
    取代 outputs，哪怕空数组）、否则由 outputs 归一化；acceptance /
    expectedReply 任一 truthy 即算已声明（与 order 字段逐字同源，纯 truthy
    判定，无类型宽窄差异）。提交闸（mcp_tools_workflow）与运行时最后防线
    共用本判定，防两处口径漂移（提交放行、运行期炸车的分叉即缺陷）。"""
    expected = task.get("expectedArtifacts")
    if expected is None:
        expected = _norm_outputs_to_expected(task.get("outputs"))
    return not (expected or task.get("acceptance") or task.get("expectedReply"))


# ---------------------------------------------------------------------------
# 上游完整交接 · 惰性独立工作副本 · 最终收口
# ---------------------------------------------------------------------------

# 工作副本复制时的忽略目录（_wc_ignore 用）。
_COPY_IGNORE_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache",
                     "node_modules", ".venv", "venv", ".tox", ".idea", "workcopies"}
# 敏感凭据文件不进工作副本：副本内文件对执行者完全可读写，凭据类的只该
# 留在原目录（名单按发布约束钉死；大小写不敏感）。
_SENSITIVE_COPY_FILES = (".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*")


def _new_ledger() -> dict:
    """executor 共享账本（线程安全）：results=上游交接源，
    completed_at=各任务完成时刻（time.time()，副本种子完成序的时间线之一）。"""
    import threading
    return {"lock": threading.Lock(), "results": {}, "completed_at": {}}


def _chain_result_payload(chain: dict, rid: str) -> dict:
    acc = chain.get("acceptance") if isinstance(chain.get("acceptance"), dict) else {}
    arts = [a.get("path") for a in (acc.get("artifacts") or [])
            if isinstance(a, dict) and a.get("path")]
    return {"reply": chain.get("reply") or "", "artifacts": arts, "run_id": rid}


def _upstream_result(dep: str, ctx: dict, ledger: dict):
    """上游任务结果（回复全文+产物路径+runId）：优先本轮内存 ledger；缺省回退
    orchestrator-state + runs/<runId>/chain-result.json（跨 resume 仍可完整交接）。"""
    with ledger["lock"]:
        hit = ledger["results"].get(dep)
    if hit is not None:
        return hit
    try:
        state_dir = Path(ctx.get("state_dir") or "")
        state = json.loads((state_dir / "orchestrator-state.json").read_text(encoding="utf-8"))
        rid = str((state.get("tasks", {}).get(dep) or {}).get("run_id") or "")
        if not rid:
            return None
        import routes
        chain = json.loads((routes.runs_root() / rid / "chain-result.json")
                           .read_text(encoding="utf-8"))
        return _chain_result_payload(chain, rid)
    except Exception:
        return None


def _handoff_text(task: dict, ctx: dict, ledger: dict) -> str:
    """上游结果自动完整交接：依赖任务的回复全文+产物路径拼入下游 prompt，
    不要求用户复制报告/handoff.json，不截断。无依赖返回空串。"""
    deps = task.get("deps") or []
    if not deps:
        return ""
    blocks = []
    for dep in deps:
        res = _upstream_result(dep, ctx, ledger)
        if res is None:
            blocks.append("== 上游任务 %s ==\n(结果暂不可读，未交接)" % dep)
            continue
        lines = ["== 上游任务 %s（runId=%s）==" % (dep, res.get("run_id") or ""),
                 "[回复全文]", res.get("reply") or "(无文字回复)", "[产物路径]"]
        arts = res.get("artifacts") or []
        if arts:
            lines.extend("- %s" % p for p in arts)
        else:
            lines.append("(无产物)")
        blocks.append("\n".join(lines))
    return ("【上游任务完整交接（工作流自动传递，请在其基础上继续，勿重复已完成工作）】\n"
            + "\n".join(blocks))


def _wc_ignore(_dir, names) -> set:
    import fnmatch
    out = {n for n in names
           if n in _COPY_IGNORE_DIRS or n.startswith(".butler-workflow") or n == "workcopies"}
    isjunction = getattr(os.path, "isjunction", None)  # Python 3.12+；旧版只查 symlink
    for n in names:
        if n in out:
            continue
        if any(fnmatch.fnmatch(n.lower(), pat) for pat in _SENSITIVE_COPY_FILES):
            out.add(n)
            continue
        try:
            p = Path(_dir) / n
            if p.is_symlink() or (isjunction and isjunction(p)):
                out.add(n)  # 链接不复制不跟随：copytree 缺省解引用，会把工作区外目标整棵拷进副本
        except OSError:
            out.add(n)  # 判不了的性质一律不复制
    return out


def isolation_map(plan: dict) -> dict:
    """惰性隔离计划：{task_id: 源目录}——与 _isolation_groups 同口径
    （共享同一源目录的 >=2 个改码任务都需要副本），但只做**判定不做复制**：
    副本在任务真正派发时才按需创建（_ensure_work_copy）。
    不在编排开始前把每个组内任务从**原始项目**预复制的原因——
    ① 串行依赖任务 B 的副本从原始目录复制，永远不含上游 A 已确认的修改
    （B 自称接着 A 继续，实际从旧代码开工）；② 大项目在首次派工前被全量复制
    多份，明显拖慢首次派工。惰性建副本同时消除这两个问题：无上游 → 从源目录
    复制；有同源上游依赖 → 从上游副本复制（上游派发早于下游，副本已含其修改）。"""
    return {str(t.get("id")): src
            for src, ts in _isolation_groups(plan).items() for t in ts}


def _dep_ids_transitive(task_id: str, tasks_by_id: dict) -> list:
    """task_id 的全部传递依赖 id（按发现序，去重；不含自身）。"""
    seen: list = []
    stack = list((tasks_by_id.get(task_id) or {}).get("deps") or [])
    while stack:
        dep = str(stack.pop())
        if dep in seen or dep not in tasks_by_id:
            continue
        seen.append(dep)
        stack.extend((tasks_by_id.get(dep) or {}).get("deps") or [])
    return seen


def _completion_seq(ctx: dict, ledger: dict) -> dict:
    """任务完成序（值小=更早完成）：ledger（本轮完成，含
    精确 time.time()）与 orchestrator-state.json（含历史轮，秒级 updated_at）
    是**同一条时间线的两段**，必须按时刻归并排序；任何"先 ledger 后 state"的
    拼接都会在 resume 部分重派拓扑下倒置（state 里的旧任务被排到最后）。
    同秒并列按 (时刻, tid) 键序，确定性。"""
    import time as _time
    entries: list = []
    try:
        with ledger["lock"]:
            for tid, ts in (ledger.get("completed_at") or {}).items():
                entries.append((float(ts), str(tid)))
    except Exception:
        pass
    try:
        seen = {tid for _, tid in entries}
        state = json.loads((Path(ctx.get("state_dir") or "")
                            / "orchestrator-state.json").read_text(encoding="utf-8"))
        for tid, t in (state.get("tasks") or {}).items():
            tid = str(tid)
            if not isinstance(t, dict) or t.get("status") != "verified" or tid in seen:
                continue
            try:
                ts = _time.mktime(_time.strptime(str(t.get("updated_at") or ""),
                                                 "%Y-%m-%dT%H:%M:%S"))
            except (TypeError, ValueError):
                continue
            entries.append((ts, tid))
    except Exception:
        pass
    entries.sort(key=lambda e: (e[0], e[1]))
    return {tid: i for i, (_, tid) in enumerate(entries)}


def _ensure_work_copy(task: dict, ctx: dict, iso_map: dict, plan: dict,
                      ledger: dict) -> None:
    """惰性独立工作副本：需要隔离的任务在**自己派发时**才建副本（副本在
    已授权源目录语义内、位于 stateDir/workcopies/<taskId>），并改写本次派发用的
    task.cwd / allowedPaths 指向副本——避免多 Worker 互相覆盖，也避免在途修改
    直接写入用户项目；副本保留，整合与应用由主代理或执行者按任务完成。

    种子选择（上游完整交接的文件层落地）：
    - 传递依赖中同源、副本已存在的任务里，取**完成序最晚**者（完成序见
      _completion_seq：ledger 插入序 + 状态文件 updated_at）。最晚完成的上游
      在自己派发时已从当时最晚的上游继承——归纳可得它包含全部已确认的线性
      上游修改。**不得用目录 mtime 判新旧**：copytree 的 copystat 把源目录
      mtime 原样带给副本根，同源各副本 mtime 恒等，且就地改写文件不动目录
      mtime。
    - 钻石依赖（A→B1/B2→C）语义边界：同源分支的历史只能线性继承，
      C 继承最晚完成的分支（含其全部上游）；其他分支对副本的修改不进 C 的
      副本；需要同时使用各分支修改时，由主代理或执行者明确整合。
    - 无同源上游（或其副本不存在，如被人工清理）→ 回退从原始源目录复制。
    - 副本已存在（同任务重试/续跑）→ 复用既有副本，不重复复制。
    同阶段并行任务在建副本时刻互为独立（均从源目录或共同上游复制）→
    隔离语义不变。task 为 orchestrator 本次派发的专有副本，就地改写只影响
    本次组单；创建/复用均记入 ledger["created"]（summary 上报）。"""
    import shutil
    tid = str(task.get("id") or "")
    src_key = iso_map.get(tid)
    if not src_key:
        return
    wc_root = Path(ctx.get("state_dir") or ".") / "workcopies"
    dest = wc_root / tid
    seed = Path(src_key)
    if not dest.exists():
        tasks_by_id = {str(t.get("id")): t for t in plan.get("tasks") or []}
        seq = _completion_seq(ctx, ledger)
        best: Path | None = None
        best_seq = -1
        for dep in _dep_ids_transitive(tid, tasks_by_id):
            if iso_map.get(dep) != src_key:
                continue
            cand = wc_root / dep
            try:
                if not cand.is_dir():
                    continue
            except OSError:
                continue
            dseq = seq.get(dep, -1)
            if best is None or dseq > best_seq:
                best, best_seq = cand, dseq
        if best is not None:
            seed = best
        wc_root.mkdir(parents=True, exist_ok=True)
        try:
            dest.resolve().relative_to(wc_root.resolve())
        except (OSError, ValueError) as exc:
            raise ValueError("E_BAD_PLAN: 副本路径越界 taskId=%r" % tid) from exc
        shutil.copytree(seed, dest, ignore=_wc_ignore)
    task["cwd"] = str(dest)
    task["allowedPaths"] = []
    with ledger["lock"]:
        ledger.setdefault("created", []).append(
            {"task": tid, "path": str(dest), "seed": str(seed)})


def _queued_order_base(goal: str, cwd: str) -> dict:
    """backend 未定任务的订单骨架：与 routes.build_order 同一 runId/promptFile
    布局，backend 置 None；butler 与队列派工路径（mcp_tools_dispatch._build_queue_order）
    同形，带 model/free_evidence None 占位——routes._notify 会读 butler.model，
    缺键会让每单执行完在通知阶段 KeyError。队列出槽时补齐
    backend/account/projectInstructionsFile 并重渲染 prompt。"""
    import routes
    from butler_lib import parent_chain
    rid = "w-butler-" + uuid.uuid4().hex
    return {
        "runId": rid,
        "turnId": f"turn-{rid}",
        "requestId": f"req-{rid}",
        "round": 1,
        "cwd": str(Path(cwd).resolve()),
        "promptFile": str(routes.runs_root() / rid / f"order-prompt-{rid}.md"),
        "childReportsFile": parent_chain.child_reports_path(Path(cwd), rid),
        "backend": None,
        "butler": {"nl": goal, "goal": goal, "mode": "default_auto", "model": None,
                   "free_evidence": None, "sessions": 1,
                   "review_requested": False, "tag": "workflow"},
    }


def build_task_order(task: dict, plan: dict, default_cwd: str | None = None,
                     extra_context: str = "") -> dict:
    """Build and persist an order for one workflow task.

    extra_context：上游完整交接，追加到 goal 之后。追加而非
    前置/替换，保证原 goal 逐字保留；reply_only 网页执行者只发 goal，故交接必须
    进 goal 才能到达网页复核。无 extra_context 时 goal 原样（兼容旧调用）。
    task.backend 缺省 → 走统一派工队列（order.backend=None，由队列出槽补齐）；
    续聊任务（managedSession/nativeSessionId，需接续特定原生会话）必须显式
    指定 backend，队列只分配新任务；expectedReply 是交付声明（精确回复验收）
    而非续聊意图，声明它的任务照常入统一队列（订单按单任务队列口径带
    managedSession 落账，见下方 managed 标记）。"""
    import routes
    from butler_lib import dispatch_template, managed_cli, project_rules
    from butler_lib.backends import get_backend

    backend = routes.backend_name(task.get("backend"))
    if backend is None and task.get("backend"):
        raise ValueError("E_UNKNOWN_BACKEND: %s" % task.get("backend"))
    goal = str(task.get("goal") or "")
    if extra_context:
        goal = goal + "\n\n" + extra_context
    cwd = str(task.get("cwd") or plan.get("cwd") or default_cwd or "").strip()
    if not cwd:
        raise ValueError("E_MISSING_CWD: task[%s] 无 cwd（task/plan 顶层均未提供）"
                         % task.get("id"))
  # 入队门槛只认续聊/接续原生会话的字段（managedSession/nativeSessionId），
  # 与单任务 dispatch 口径一致（仅显式 managedSession 或 continueFrom 触发钉住）。
  # expectedReply 是交付声明（精确回复验收）而非续聊意图，声明它的新任务照常
  # 入统一队列（mcp_tools_workflow 提交闸推荐 expectedReply 由此重新成立）。
    if backend is None and (task.get("managedSession") or task.get("nativeSessionId")):
        raise ValueError("E_QUEUE_MANAGED_WITHOUT_BACKEND: task[%s] 续聊/管理会话任务"
                         "必须显式指定执行者后端（统一队列只分配新任务）" % task.get("id"))
  # 防御纵深：cwd 相对时以 plan.cwd（次选 default_cwd）为基准 join，再
  # Path.resolve()，保证校验路径=执行路径（routes.build_order 以 runner 进程 cwd
  # 为基准，直接传相对路径会错位）。resolve() 顺带把已存在前缀的 junction/symlink
  # 解析到真实目标。mcp_server 落盘前已把 task.cwd/plan.cwd 改写为绝对真实路径，
  # 此处只兜底旧 plan/手动重放场景，不引入新模块。
    if not os.path.isabs(cwd):
        base = str(plan.get("cwd") or default_cwd or "").strip()
        cwd = os.path.join(base, cwd) if base else cwd
    cwd = str(Path(cwd).resolve())

  # 组订单：runId/order 骨架沿用 routes.build_order（runId 语义与 journal/
  # receipt 一致）；requestId 自动生成；promptFile 每任务唯一（<taskId>-<runId>）。
  # backend 未定任务骨架本地构造（无 decider 元数据），队列出槽时补齐。
    order = (routes.build_order(backend, goal, Path(cwd), nl=goal, tag="workflow")
             if backend is not None else _queued_order_base(goal, cwd))
    order["requestId"] = "req-mcpwf-" + uuid.uuid4().hex[:8]
    order["goal"] = goal
    order["taskId"] = task.get("id")
    if plan.get("sessionScope"):
        order["sessionScope"] = plan["sessionScope"]
    if plan.get("ownerSessionId"):
        order["ownerSessionId"] = plan["ownerSessionId"]
    allowed_paths = [str(x) for x in (task.get("allowedPaths") or [])]
    if allowed_paths:
        order["allowedPaths"] = allowed_paths
  # 双字段映射（与 mcp_server._tool_dispatch 口径一致）——
  # expectedArtifacts（缺省由 outputs 归一化，str 条目补 {"path": …}）= accept_order
  # 验收（mustContain/minBytes）；order.artifacts = GUI 驱动完成判据（按路径轮询
  # 产物存在性）。expectedArtifacts 有路径时 artifacts=路径列表（驱动侧判据不缺位，
  # 不回退 hello-*）；仅当 expected 无路径时才透传 task.artifacts。
    expected = task.get("expectedArtifacts")
    if expected is None:
        expected = _norm_outputs_to_expected(task.get("outputs"))
    expected = [e if isinstance(e, dict) else {"path": str(e)} for e in (expected or [])]
    order["expectedArtifacts"] = list(expected)
    art_paths = [str(e.get("path")) for e in expected
                 if isinstance(e, dict) and e.get("path")]
    order["artifacts"] = art_paths if art_paths else list(task.get("artifacts") or [])
    for key in ("acceptance", "expectedReply", "projectContext", "fallback_backends", "model", "effort", "contextWindow",
                "access", "account", "fallbackBackend"):
        if task.get(key) is not None:
            order[key] = task[key]
  # 附件：task 优先、plan 兜底（与 cwd/projectContext 同模式），原样透传 backend。
    attachments = task.get("attachments")
    if attachments is None:
        attachments = plan.get("attachments")
    if attachments:
        if not isinstance(attachments, list) or not all(
                isinstance(a, str) and a.strip() and os.path.isabs(a) for a in attachments):
            raise ValueError("E_BAD_ATTACHMENTS: attachments 必须是已授权材料的绝对路径字符串数组")
        order["attachments"] = list(attachments)
    if order.get("projectContext") is None and plan.get("projectContext"):
        order["projectContext"] = plan["projectContext"]
    if backend is not None:
      # 项目规则按执行者产品规则文件定位；backend 未定任务由队列出槽时补齐
      #（dispatch_queue._prepare_order 与 dispatch 直派同一逻辑）。
        rules = project_rules.path_for(Path(cwd), backend)
        if rules.is_file() and rules.resolve().is_relative_to(Path(cwd)):
            order["projectInstructionsFile"] = rules.name
    if task.get("reportChildren") is True:
        order["reportChildren"] = True
  # managed 订单标记：managedSession 显式声明，或声明了 expectedReply 精确回复
  # 验收（routes.validate_order_contract 要求 expectedReply 必须
  # managedSession=true，否则 E_BAD_EXPECTED_REPLY；与单任务队列口径一致——
  # 队列订单默认管理型会话）。这只是订单落账标记，不构成入队门槛：
  # 声明 expectedReply 的新任务已在上面放行入统一队列。
    if task.get("managedSession") or order.get("expectedReply") is not None:
        scope = plan.get("sessionScope") or ""
        owner = scope.removeprefix("owner:") if scope.startswith("owner:") else None
        order.update(managedSession=True, ownerSessionId=owner)
    valid, errors = routes.validate_order_contract(order)
    if not valid:
        raise ValueError(errors[0]["code"])
  # CLI workflow dependencies advance only after task checks pass.
  # 最后防线（提交闸前置，见 task_missing_deliverable）：错误必须可操作——
  # 带任务 id 与修法；裸错误码会让 40ms 失败无从下手。backend 未定任务必落
  # CLI 执行者（网页执行者不入队），交付声明同样必查。
    if goal.strip() and (backend is None or not get_backend(backend).reply_only) \
            and task_missing_deliverable(task):
        raise ValueError(
            "E_NO_EXPECTED_ARTIFACTS: task[%s] 未声明任何可验收交付"
            "（outputs / acceptance / expectedReply 至少其一）。修法：给任务声明 "
            "outputs / acceptance / expectedReply 之一（如 \"outputs\": "
            "[\"产物相对路径\"] 或 \"acceptance\": [{\"type\": \"file_not_empty\", "
            "\"path\": \"产物相对路径\"}]" % task.get("id"))
    if order.get("managedSession"):
        managed_cli.reserve(routes.runs_root(), order)

    rendered = dispatch_template.render_dispatch_prompt(order)
    prompt = Path(order["promptFile"])
    prompt.parent.mkdir(parents=True, exist_ok=False)
    routes.write_json(prompt.parent / "order.json", order)
    if rendered:
        prompt.write_text(rendered, encoding="utf-8")
    return order


def _chain_to_task_result(chain, order: dict) -> dict:
    """routes.execute 的 chain → orchestrator executor 返回契约
    {"submitted","verified","artifacts","error"?, "run_id"}（submitted/verified 分离，
    不冒称完成）。"""
    run_id = str(order.get("runId") or "")
    if not isinstance(chain, dict):
        return {"submitted": False, "verified": False, "artifacts": [],
                "error": "E_BAD_CHAIN: %r" % (chain,), "run_id": run_id}
    acc = chain.get("acceptance") if isinstance(chain.get("acceptance"), dict) else {}
    arts = [a.get("path") for a in (acc.get("artifacts") or [])
            if isinstance(a, dict) and a.get("path")]
    submitted = bool(acc.get("submitted", chain.get("accepted")))
    verified = bool(chain.get("accepted"))
    result = {"submitted": submitted, "verified": verified, "artifacts": arts,
              "run_id": run_id}
    if not verified:
        result["error"] = str(chain.get("error") or chain.get("one_line_report")
                              or "not accepted")
    return result


def _persist_chain_result(chain, order: dict) -> str | None:
    """workflow 链结果持久化：把 routes.execute 返回的 chain
    （含 accepted / acceptance / one_line_report）原子写
    runs/<runId>/chain-result.json（.tmp + os.replace，与 write_summary 同款纪律）。

    为什么必须落盘：orchestrator._dispatched_disposition 只认
    runs/<runId>/chain-result.json 的 accepted 为最终业务验收——单任务 dispatch 链
    由 mcp_dispatch_runner 落 chain，workflow 链也必须落，否则 resume 补账/对账无据
    可查（in-flight 任务在恢复时既不能 settle 也只能 needs_review）。run 与 resume
    的证据口径才一致。

    写失败不炸任务：业务验收以内存 chain 为准继续走（_chain_to_task_result），
    只把错误记入返回 result 的 chain_persist_error 字段，绝不静默伪造落账成功。
    返回 None=落账成功；非 None=错误描述。调用方契约：所有终态路径（含取消/
    拒单/异常）必须先合成终态 chain 再调本函数——无 runId/无 chain 时不落账
    也不算错误（仅组单失败等 run 目录尚未创建的场景）。"""
    run_id = str(order.get("runId") or "")
    if not run_id or not isinstance(chain, dict):
        return None  # 无 runId/无 chain（异常路径）不落账也不算错误
    try:
        import routes
        routes.write_json(routes.runs_root() / run_id / "chain-result.json", {**chain, "runId": run_id})
    except Exception as exc:
        return "E_CHAIN_PERSIST_FAILED: %s: %s" % (type(exc).__name__, exc)


def _mark_task_queue_state(state_dir, task_id: str, run_id: str, position) -> None:
    """节点排队标记（**加法字段**，不改编排器状态机词表）：tasks[<id>].queueWait
    = {"state": "queued", "position", "runId", "updatedAt"}；出槽/收尾清除（None）。
    编排器是状态文件的单写者且在 executor 运行窗内不写盘（串行同步调用/并行
    as_completed 等待），此处读-合并-写只与其它排队任务的同类标记并发，用文件锁
    互斥；任务终态落账时编排器以内存副本整体覆盖，标记随之自清。position=None
    表示清除。写失败只报 stderr（观察辅助信号，不影响排队本身）。"""
    path = Path(state_dir) / "orchestrator-state.json"
    try:
        from butler_lib.storage import file_lock
        with file_lock(path.with_suffix(".queue-wait.lock")):
            state = json.loads(path.read_text(encoding="utf-8"))
            row = ((state.get("tasks") or {}).get(task_id)
                   if isinstance(state, dict) and isinstance(state.get("tasks"), dict) else None)
            if not isinstance(row, dict):
                return
            if position is None:
                row.pop("queueWait", None)
            else:
                row["queueWait"] = {"state": "queued", "position": int(position),
                                    "runId": run_id,
                                    "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S",
                                                               time.localtime())}
            import routes
            routes.write_json(path, state)
    except (OSError, ValueError) as exc:
        sys.stderr.write("E_WORKFLOW_QUEUE_MARK_FAILED: %s: %s\n"
                         % (type(exc).__name__, exc))


def _run_queued_task(task: dict, ctx: dict, plan: dict, default_cwd, ledger: dict) -> dict:
    """backend 未定任务：组单后交统一派工队列（dispatch_queue.run_queued）排队/
    出槽/派发。workcopy 隔离不适用（_isolation_groups 跳过无 backend 任务，
    iso_map 恒不含此类任务）；取消沿用 run 目录 cancel-request.json 通道；节点
    排队标记写 queueWait 加法字段（见 _mark_task_queue_state）。链结果落盘与
    任务结果组装与直派路径同源，且**所有终态（取消/拒单/异常/正常）都先落
    chain-result.json 再返回**：取消/拒单合成单任务 runner 同款终态链
    （mcp_dispatch_runner._cancelled_chain / _refused_chain），异常合成
    E_RUNNER_EXCEPTION 链——run 目录在组单时已创建，任何提前 return 不落账
    都会让 guanjia_result / 恢复补账对该 run 恒 unknown（终态落盘纪律与
    mcp_dispatch_runner.main 一致）。组单失败发生在 run 目录落盘之前
    （build_task_order 校验先于 mkdir），无 runId 无账可落，不在其列。"""
    import routes
    from butler_lib import dispatch_queue, mcp_dispatch_runner
    handoff = _handoff_text(task, ctx, ledger)
    try:
        order = build_task_order(task, plan, default_cwd, extra_context=handoff)
    except Exception as exc:  # 组单失败 = 任务 failed，不炸整条工作流（与直派同口径）
        return {"submitted": False, "verified": False, "artifacts": [],
                "error": "E_ORDER_BUILD_FAILED: %s: %s" % (type(exc).__name__, exc)}
    run_id = str(order.get("runId") or "")
    run_dir = Path(order["promptFile"]).parent
    state_dir = ctx.get("state_dir")

    def _mark(position) -> None:
        if state_dir:
            _mark_task_queue_state(state_dir, str(task.get("id")), run_id, position)

    result = None
    try:
        chain = dispatch_queue.run_queued(
            order, run_dir, routes.execute,
            cancel_requested=lambda: (run_dir / "cancel-request.json").is_file(),
            on_launch=lambda: _mark(None),
            on_wait=_mark)
    except Exception as exc:
      # 队列等待/出槽/执行层抛错：与单任务 runner 同纪律，合成 E_RUNNER_EXCEPTION
      # 终态链走统一落账出口，异常原貌留痕（traceback），不吞不伪造成功。
        chain = {"accepted": False, "error": "E_RUNNER_EXCEPTION",
                 "one_line_report": "runner 执行异常：%s: %s" % (type(exc).__name__, exc),
                 "traceback": traceback.format_exc(limit=8)}
        result = {"submitted": False, "verified": False, "artifacts": [],
                  "error": "E_EXECUTION_UNKNOWN: %s: %s" % (type(exc).__name__, exc),
                  "run_id": run_id}
    finally:
        _mark(None)  # 取消/拒单/异常路径也要清排队标记（launch 路径已清，幂等）
    state = chain.get("state") if isinstance(chain, dict) else None
    if result is None and state == "cancelled":
      # 排队中被取消：合成单任务 runner 同款取消终态链（receipt
      # dispatchState=cancelled，未发送已定态），任务结果按既有取消语义返回。
        chain = mcp_dispatch_runner._cancelled_chain(order)
        result = {"submitted": False, "verified": False, "artifacts": [],
                  "error": "E_CANCELLED_BEFORE_SEND", "run_id": run_id}
    if result is None and state == "refused":
      # 从未受理且自愈被拒：合成 not_sent 终态链；错误码/说明取自拒单原貌。
        result = {"submitted": False, "verified": False, "artifacts": [],
                  "error": str(chain.get("error_code") or "E_QUEUE_REFUSED"),
                  "detail": chain.get("error"), "run_id": run_id}
        chain = mcp_dispatch_runner._refused_chain(order, chain.get("error_code"),
                                                   chain.get("error"))
    if result is None:
        result = _chain_to_task_result(chain, order)
    persist_err = _persist_chain_result(chain, order)
    if persist_err:
  # 落账失败不炸任务：业务验收以内存 chain 为准；错误上报供对账
        result["chain_persist_error"] = persist_err
    if result.get("verified"):
  # 仅 verified 结果作为下游交接源（依赖门保证下游只见 verified 上游）
        payload = _chain_result_payload(chain, run_id)
        with ledger["lock"]:
            ledger["results"][str(task.get("id"))] = payload
            ledger["completed_at"][str(task.get("id"))] = time.time()
    return result


def make_workflow_executor(plan: dict, default_cwd: str | None = None, ledger: dict | None = None):
    """orchestrator executor 工厂：每任务组订单调 routes.execute（串行纪律下
    同一时刻只派发一项任务）。execute 返回 chain 后
    原子落 runs/<runId>/chain-result.json（见 _persist_chain_result）。

    派发前自动把上游依赖的回复全文+产物路径完整交接进下游 prompt；
    verified 结果记入共享 ledger 供下游交接。ledger 由
    run_workflow 传入以汇总副本台账（缺省自建，兼容直接调用）。
    先做惰性工作副本隔离（_ensure_work_copy），交接与组单统一使用
    改写后的任务 cwd（副本），口径一致。"""
    import routes
    if ledger is None:
        ledger = _new_ledger()
    iso_map = isolation_map(plan)

    def executor(task: dict, ctx: dict) -> dict:
        backend = task.get("backend") or ctx.get("backend")
        if backend and routes.backend_name(backend) is None:
            return {"submitted": False, "verified": False, "artifacts": [],
                    "error": "E_UNKNOWN_BACKEND: %s" % backend}
        if not backend:
          # backend 未定任务走统一派工队列（出槽时由队列分配 CLI 执行者与账号）；
          # 显式 backend（含网页执行者）保持直派路径不变。
            return _run_queued_task(task, ctx, plan, default_cwd, ledger)
  # 惰性工作副本（先于交接，cwd 改写后两者同口径）；副本路径异常按任务
        # 失败处理，不炸整条工作流
        try:
            _ensure_work_copy(task, ctx, iso_map, plan, ledger)
        except (OSError, ValueError) as exc:
            return {"submitted": False, "verified": False, "artifacts": [],
                    "error": "E_BAD_PLAN: %s" % exc}
  # 上游完整交接（回复全文+产物路径，不截断）
        handoff = _handoff_text(task, ctx, ledger)
        extra = handoff
        try:
            order = build_task_order(task, plan, default_cwd, extra_context=extra)
        except Exception as exc:  # 组单失败 = 任务 failed，不炸整条工作流
            return {"submitted": False, "verified": False, "artifacts": [],
                    "error": "E_ORDER_BUILD_FAILED: %s: %s" % (type(exc).__name__, exc)}
        try:
            chain = routes.execute(order)
        except Exception as exc:
          # 执行层抛错：与队列路径/单任务 runner 同纪律，先合成 E_RUNNER_EXCEPTION
          # 终态链落盘再返回（run 目录已在，不落账 guanjia_result 恒 unknown）。
            chain = {"accepted": False, "error": "E_RUNNER_EXCEPTION",
                     "one_line_report": "runner 执行异常：%s: %s" % (type(exc).__name__, exc),
                     "traceback": traceback.format_exc(limit=8)}
            persist_err = _persist_chain_result(chain, order)
            return {"submitted": False, "verified": False, "artifacts": [],
                    "error": "E_EXECUTION_UNKNOWN: %s: %s" % (type(exc).__name__, exc),
                    "run_id": str(order.get("runId") or ""),
                    **({"chain_persist_error": persist_err} if persist_err else {})}
        persist_err = _persist_chain_result(chain, order)
        result = _chain_to_task_result(chain, order)
        if persist_err:
  # 落账失败不炸任务：业务验收以内存 chain 为准；错误上报供对账
            result["chain_persist_error"] = persist_err
        if result.get("verified"):
  # 仅 verified 结果作为下游交接源（依赖门保证下游只见 verified 上游）
            payload = _chain_result_payload(chain, str(order.get("runId") or ""))
            with ledger["lock"]:
                ledger["results"][str(task.get("id"))] = payload
                ledger["completed_at"][str(task.get("id"))] = time.time()
        return result

    return executor


def write_summary(out_path, summary: dict) -> None:
    """summary 原子落盘（storage.write_json 权威：.tmp + os.replace + Windows 重试）。"""
    import routes
    routes.write_json(Path(out_path), summary)


def _summary_base(plan: dict, state_dir, mode: str = "run") -> dict:
    """summary 公共头（run/resume 两模式共用，字段口径一致）。"""
    return {
        "schema": SUMMARY_SCHEMA,
        "original_request": (plan or {}).get("original_request", ""),
        "plan_revision": (plan or {}).get("plan_revision", 1),
        "stateDir": str(state_dir),
        "mode": mode,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "runner": "butler_lib.mcp_workflow_runner",
    }


def _finalize_summary(summary: dict, result: dict, orch, plan: dict, state_dir,
                      ledger: dict) -> dict:
    """汇总运行状态和产物位置；不执行目标项目测试、自动合并或应用。"""
    incomplete = sorted(set(result.get("failed") or [])
                        | set(result.get("blocked") or [])
                        | set(result.get("not_started") or []))
    if incomplete:
        summary["incomplete"] = incomplete
    if orch is not None:
        wc_root = Path(state_dir) / "workcopies"
        paths = ([str(p.resolve()) for p in sorted(wc_root.iterdir()) if p.is_dir()]
                 if wc_root.is_dir() else [])
        summary["final_delivery"] = {
            "mode": "executor_managed", "applied": False,
            "delivered_path": None, "selected_from": [], "verification": {},
            "notes": ["插件未自动合并、测试或应用产物；需要时由主代理或执行者按任务完成。"],
        }
        summary["work_copies"] = {"created": ledger.get("created") or [],
                                  "paths": paths, "cleaned": False}
    return summary


def run_workflow(plan: dict, state_dir, summary_path=None) -> dict:
    """构造 Orchestrator 串行 run；返回 summary（并若给 summary_path 则原子落盘）。
    任何异常转 error=E_WORKFLOW_EXCEPTION 的 summary（防在途态永久卡 running）。
    多 Worker 改码在**派发时**惰性建独立工作副本（不在编排前全量预复制，
    串行依赖从上游副本继承已确认修改）；结束时报告并保留副本。"""
    from butler_lib.orchestrator import Orchestrator

    state_dir = Path(state_dir)
    orch = None
    ledger = _new_ledger()
    try:
        with _single_flight(state_dir):
          # runner.pid 必须在抢到单飞锁之后才写：若写在锁外，同 state_dir
          # 被重复拉起时第二个 runner 会先覆盖 pid、随后抢锁失败退出，
          # runner.pid 便指向已死进程 → watch_workflow 误判
          # E_WORKFLOW_RUNNER_EXITED。抢锁失败路径不触碰 pid 文件。
            _write_runner_pid(state_dir)
            workers = workflow_parallelism(plan)
  # 副本隔离在 executor 派发时惰性完成（_ensure_work_copy），
  # 不在编排前复制——plan 保持原始 cwd 落盘，续跑侧按同一判定复用副本。
            orch = Orchestrator(plan, state_dir,
                                executor=make_workflow_executor(plan, plan.get("cwd"), ledger),
                                max_parallel=workers,
  # run 也显式传账本根（_resolve_runs_root()
  # 绝不返回 None）——run 与 resume 证据口径一致，
  # dispatch disposition 的证据门不会因环境变量缺失被关闭。
                                runs_root=_resolve_runs_root())
            result = orch.run(parallel=True) if workers > 1 else orch.run()
    except _WorkflowAlreadyRunning:
        result = {"error": "E_WORKFLOW_ALREADY_RUNNING",
                  "detail": "同一 stateDir 已有工作流 runner 在途，拒绝并发重复执行；请等待当前运行结束后重试。"}
    except Exception as exc:
        result = {"error": "E_WORKFLOW_EXCEPTION",
                  "detail": "%s: %s" % (type(exc).__name__, exc),
                  "traceback": traceback.format_exc(limit=8)}
    if not isinstance(result, dict):
        result = {"error": "E_BAD_SUMMARY", "raw": repr(result)}
    summary = _summary_base(plan, state_dir)
    summary.update(result)
    _finalize_summary(summary, result, orch, plan, state_dir, ledger)
    if summary_path:
        write_summary(summary_path, summary)
    return summary


def run_resume(state_dir, summary_path=None) -> dict:
    """续跑模式（新窗口续跑入口的执行体）。从
    <state_dir>/orchestrator-state.json 读完整 plan（缺/坏 → summary
    error=E_BAD_PLAN 并 exit 1——直接报失败，不重造 plan）；构造 Orchestrator 时 runs_root=
    _resolve_runs_root()（账本路径确定化，GUANJIA_RUNS_ROOT 优先、
    缺省回退仓库 runs/，**绝不传 None**——传入后 resume 的证据门控恒生效：
    chain-result accepted 为最终业务验收 / 仅 receipt → needs_review 补账 /
    在途不重派，全部由 orchestrator.resume() 现有逻辑继承，本模块不另造判定）并调
    .resume()。summary 原子落盘；异常也落（E_WORKFLOW_EXCEPTION，防在途态永久卡
    running）。"""
    from butler_lib.orchestrator import Orchestrator

    state_dir = Path(state_dir)
    try:
        state = json.loads((state_dir / "orchestrator-state.json")
                           .read_text(encoding="utf-8"))
        plan = state.get("plan")
        if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list):
            raise ValueError("orchestrator-state.json 缺 plan 或 plan.tasks 非数组")
    except Exception as exc:
        summary = _summary_base({}, state_dir, mode="resume")
        summary.update({"error": "E_BAD_PLAN",
                        "detail": "%s: %s" % (type(exc).__name__, exc)})
        if summary_path:
            write_summary(summary_path, summary)
        return summary
    orch = None
    ledger = _new_ledger()
    try:
        with _single_flight(state_dir):
          # 同 run_workflow：runner.pid 在抢到单飞锁之后才写，重复拉起的
          # 第二个 runner 抢锁失败时不覆盖在途 runner 的 pid 身份。
            _write_runner_pid(state_dir)
            workers = workflow_parallelism(plan)
  # 续跑同口径：plan 保持原始 cwd，隔离由 executor 派发时惰性完成，
  # 既有副本（stateDir/workcopies/<id>）存在即复用，不重复复制。
            orch = Orchestrator(plan, state_dir,
                                executor=make_workflow_executor(plan, plan.get("cwd"), ledger),
                                max_parallel=workers,
  # 不因 GUANJIA_RUNS_ROOT 未配置而传 None
  # 关闭防重复派工证据门——账本根确定化，与 mcp_server
  # _runs_root() 同源。
                                runs_root=_resolve_runs_root())
            result = orch.resume(parallel=True) if workers > 1 else orch.resume()
    except _WorkflowAlreadyRunning:
        result = {"error": "E_WORKFLOW_ALREADY_RUNNING",
                  "detail": "同一 stateDir 已有工作流 runner 在途，拒绝并发重复续跑；请等待当前运行结束后重试。"}
    except Exception as exc:
        result = {"error": "E_WORKFLOW_EXCEPTION",
                  "detail": "%s: %s" % (type(exc).__name__, exc),
                  "traceback": traceback.format_exc(limit=8)}
    if not isinstance(result, dict):
        result = {"error": "E_BAD_SUMMARY", "raw": repr(result)}
    summary = _summary_base(plan, state_dir, mode="resume")
    summary.update(result)
    _finalize_summary(summary, result, orch, plan, state_dir, ledger)
    if summary_path:
        write_summary(summary_path, summary)
    return summary


def _write_runner_pid(state_dir: Path) -> None:
    """把 workflow runner 身份写给 watch_workflow.py 做存活核验。
    只允许在持有 _single_flight 锁后调用（run_workflow/run_resume 锁内
    首行）：锁外写入会让抢锁失败的重复 runner 覆盖在途 runner 的 pid。
    写失败只报 stderr，不阻断真正的编排（summary 仍是终态权威）。"""
    try:
        from butler_lib import process_identity
        from butler_lib.storage import now_iso, write_json
        meta = {"pid": os.getpid(), "startedAt": now_iso()}
        created = process_identity.create_time(os.getpid())
        if created is not None:
            meta["createTime"] = created
        write_json(Path(state_dir) / "runner.pid", meta)
    except Exception as exc:
        sys.stderr.write("E_WORKFLOW_RUNNER_PID_WRITE_FAILED: %r\n" % (exc,))


def main(argv: list) -> int:
    if argv and argv[0] == "--resume":
  # 续跑模式：argv 形如 ["--resume", <state_dir>, <summary输出路径>]
        if len(argv) != 3:
            sys.stderr.write("usage: python -m butler_lib.mcp_workflow_runner "
                             "--resume <state_dir> <summary输出路径>\n")
            return 2
        summary = run_resume(Path(argv[1]), Path(argv[2]))
        return 0 if not summary.get("error") else 1
    if len(argv) != 3:
        sys.stderr.write("usage: python -m butler_lib.mcp_workflow_runner "
                         "<plan.json> <state_dir> <summary输出路径>\n")
        return 2
    plan_path, state_dir, out_path = Path(argv[0]), Path(argv[1]), Path(argv[2])
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list):
            raise ValueError("plan.json 顶层须为含 tasks 数组的 JSON object")
    except Exception as exc:
        write_summary(out_path, {
            "schema": SUMMARY_SCHEMA, "error": "E_BAD_PLAN",
            "detail": "%s: %s" % (type(exc).__name__, exc),
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        })
        return 1

    summary = run_workflow(plan, state_dir, out_path)
    return 0 if not summary.get("error") else 1


if __name__ == "__main__":
    _bootstrap_sys_path()
    sys.exit(main(sys.argv[1:]))
