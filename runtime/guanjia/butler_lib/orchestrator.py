# -*- coding: utf-8 -*-
"""butler_lib.orchestrator — 多阶段 DAG 任务编排器与状态机管理。

状态路径：pending -> ready -> dispatched -> submitted -> verified / failed / blocked。
失败触发同阶段继续、后续阶段 barrier 阻断；resume 按 SQLite 终态补账或 fail-closed。
并行模式下遵循单 writer：工作线程仅执行注入的 executor，主线程统一写状态。
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import time
import traceback
from pathlib import Path

from . import orders, runs_store
from .run_results import derive_public_result
from .runtime_config import runs_root
from .storage import STATE_FILENAME as ORCHESTRATOR_STATE_FILENAME, file_lock, write_json

try:
    from .dag import Dag
except ImportError:  # 以 `python butler_lib/orchestrator.py` 直接运行时
    from dag import Dag  # type: ignore

def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())

def task_buckets(tasks: dict) -> dict:
    """任务状态分桶的单一权威（编排器 summary 与 MCP guanjia_status 共用，
    防两套判定漂移）：verified / failed / blocked / not_started(pending+ready) /
    escalate(failed 且 attempts>=2)。容忍非 dict 条目（损坏状态不炸，只读）。"""
    def by(status: str) -> list:
        return sorted(t for t, x in tasks.items()
                      if isinstance(x, dict) and x.get("status") == status)
    return {
        "verified": by("verified"),
        "failed": by("failed"),
        "blocked": by("blocked"),
        "not_started": sorted(by("pending") + by("ready")),
        "escalate": sorted(
            t for t, x in tasks.items()
            if isinstance(x, dict) and x.get("status") == "failed"
            and x.get("attempts", 0) >= 2),
    }

# ---------------------------------------------------------------------------
# 权威终态派生（单一权威，定义在 butler_lib.run_results，此处保留导出）。
# ---------------------------------------------------------------------------

class Orchestrator:
    SCHEMA = "butler-orchestrator/1"
    STATE_FILENAME = ORCHESTRATOR_STATE_FILENAME

    def __init__(self, plan: dict, state_dir: Path, executor=None, max_parallel: int = 2,
                 runs_root: Path | None = None):
  # executor: callable(task: dict, ctx: dict) -> dict，
  # 返回 {"submitted":bool,"verified":bool,"artifacts":[...],"checks":[...],"error":str?}
  # parallel=True 时 executor 会被多线程并发调用：必须线程安全
  # （不得共享可变状态；GUI 驱动各用独立实例）。
  # runs_root（可选）：runs/ 账本根目录。传入后
  # resume 对 dispatched 任务启用证据门控（chain 业务验收补账 + needs_review
  # + 产物目录冻结判定）；None 时证据不可查，同样 fail-closed 不自动 reset。
        self.plan = plan
        self.dag = Dag(plan)
        self.executor = executor
        self.max_parallel = max(1, int(max_parallel))
        self.state_dir = Path(state_dir)
        self.state_path = self.state_dir / self.STATE_FILENAME
        self.runs_root = Path(runs_root) if runs_root else None
        self.plan_revision = plan.get("plan_revision", 1)
        self._original_request = plan.get("original_request", "")

  # ---------- 状态文件 ----------

    @staticmethod
    def plan_fingerprint(tasks) -> str:
        """计算 plan["tasks"] 规范化 JSON 的 SHA-256 指纹。"""
        canon = json.dumps(tasks, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canon.encode("utf-8")).hexdigest()

    def _new_state(self) -> dict:
        now = _now()
        tasks = {}
        for tid in self.dag.all_ids():
            info = self.dag.task(tid) or {}
            tasks[tid] = {
                "status": "pending",
                "goal": info.get("goal", ""),
                "stage": info.get("stage", 0),
                "attempts": 0,
                "artifacts": [],
                "error": "",
                "updated_at": now,
            }
        return {
            "schema": self.SCHEMA,
            "original_request": self._original_request,  # 原话逐字，创建后不再改动
            "plan_revision": self.plan_revision,
            "plan_fingerprint": self.plan_fingerprint(self.plan.get("tasks", [])),
            "plan": json.loads(json.dumps(self.plan, ensure_ascii=False)),  # 完整计划持久化（状态文件不存 plan 则新窗口永远无法保真 resume）
            "created_at": now,
            "updated_at": now,
            "tasks": tasks,
        }

    def _load(self) -> dict | None:
        if not self.state_path.exists():
            return None
        with file_lock(self.state_path.with_suffix(".queue-wait.lock")):
            if not self.state_path.exists():
                return None
            with open(self.state_path, "r", encoding="utf-8") as fh:
                return json.load(fh)

    def _save(self, state: dict) -> None:
        """原子写（与 workflow_runner._mark_task_queue_state 共用 .queue-wait.lock，消除并发覆盖）。"""
        with file_lock(self.state_path.with_suffix(".queue-wait.lock")):
            state["updated_at"] = _now()
            write_json(self.state_path, state)

  # ---------- 执行 ----------

    def run(self, max_stages: int | None = None, parallel: bool = False) -> dict:
        """parallel=False（默认）= 串行语义；parallel=True 走阶段内
        并行（阶段间 barrier、单 writer 状态写，见模块 docstring）。"""
        if self.executor is None:
            return {"error": "E_NO_EXECUTOR"}
        if not self.dag.is_valid():
            return {"error": "E_INVALID_PLAN", "details": self.dag.errors()}
        state = self._load()
        if state is None:
            state = self._new_state()
            self._save(state)
        return self._run_loop(state, max_stages, parallel=parallel)

    def resume(self, parallel: bool = False) -> dict:
        """校验 plan_revision 与 plan_fingerprint 后处置 dispatched 任务并逐阶段不动点恢复。"""
        state = self._load()
        if state is None:
            return {"error": "E_NO_STATE"}
        if state.get("plan_revision") != self.plan_revision:
            return {"error": "E_PLAN_REVISION_MISMATCH"}
        if state.get("plan_fingerprint") != self.plan_fingerprint(self.plan.get("tasks", [])):
            return {"error": "E_PLAN_REVISION_MISMATCH"}
        if "plan" not in state:  # 旧 schema 迁移：把完整 plan 落进状态文件
            state["plan"] = json.loads(json.dumps(self.plan, ensure_ascii=False))
            self._save(state)
        if self.executor is None:
            return {"error": "E_NO_EXECUTOR"}
        if not self.dag.is_valid():
            return {"error": "E_INVALID_PLAN", "details": self.dag.errors()}
        gate = self._reset_dispatched_zombies(state)
        summary = self._run_loop(state, None, recover=True, parallel=parallel,
                                 no_recover=set(gate.get("settled_failed") or []))
  # 证据门控结果上浮：in_flight = 有在途执行者、本次 resume 未动的 dispatched 任务；
  # needs_escalation = 无执行者证据但目录静止（不能判停），待人工裁决，同样未动；
  # needs_review：仅驱动回执或 chain 不可用，终态不可确认，
  # 待人工核查，同样不补账不重置不重派（fail-closed）
        summary["in_flight"] = sorted(gate.get("in_flight") or [])
        summary["needs_escalation"] = sorted(gate.get("needs_escalation") or [])
        summary["needs_review"] = sorted(gate.get("needs_review") or [])
        return summary

  # ---------- 权威终态 ----------

    def _resolve_runs_root(self) -> Path:
        if self.runs_root is not None:
            return Path(self.runs_root)
        return runs_root()

    def public_result(self, run_id) -> dict:
        row = runs_store.get(str(run_id))
        chain = runs_store.result_of(row)
        order = runs_store.order_of(row) if row is not None else {}
        receipt = chain.get("receipt") if chain is not None else None
        return {"runId": str(run_id), "found": chain is not None, **derive_public_result(receipt, chain, order)}

    def _stage_of(self, tid: str) -> int:
        return (self.dag.task(tid) or {}).get("stage", 0)

    def _task_ctx(self, tid: str, state: dict) -> tuple[dict, dict]:
        """主线程构造派发入参：(task 副本, ctx)。ctx 含 plan_revision/state_dir/
        attempt/backend（executor 闭包按 backend 分发路线）和 attachments。"""
        task = dict(self.dag.task(tid) or {"id": tid})
        ctx = {
            "plan_revision": state.get("plan_revision"),
            "state_dir": str(self.state_dir),
            "attempt": state["tasks"][tid]["attempts"],
            "run_id": state["tasks"][tid]["run_id"],
            "backend": task.get("backend", ""),
            "verified_tasks": {
                dep: (row["updated_at"], row.get("run_id"))
                for dep, row in state["tasks"].items() if row["status"] == "verified"
            },
  # 授权附件随派工入参透传（executor 组单后以 keyword-only
  # attachments=order.get("attachments") or [] 调 backend，见 backends）。
            "attachments": list(task.get("attachments") or []),
        }
        return task, ctx

    @staticmethod
    def _call_executor(task: dict, ctx: dict, executor) -> tuple[bool, str, list, str]:
        """只跑 executor（可在线程中调用，不触状态）。返回 (ok, error, artifacts, run_id)。
        run_id：executor 返回值可携带的 "run_id"（原始 runId 关联），缺省 ""。"""
        result = executor(task, ctx)
        if not isinstance(result, dict):
            raise TypeError("E_BAD_EXECUTOR_RESULT: executor 必须返回任务回执")
        run_id = str(result.get("run_id") or ctx["run_id"])
        if not result.get("submitted"):
            return False, str(result.get("error") or "not submitted"), [], run_id
        if not result.get("verified"):
  # submitted/verified 分离：提交了但未验证 = failed，不冒称完成
            return False, str(result.get("error") or "submitted but not verified"), [], run_id
        return True, "", list(result.get("artifacts", [])), run_id

    def _dispatch(self, tid: str, state: dict) -> tuple[bool, str, list, str]:
        """调用注入的 executor。返回 (ok, error, artifacts, run_id)。"""
        task, ctx = self._task_ctx(tid, state)
        try:
            return self._call_executor(task, ctx, self.executor)
        except Exception as exc:
            return self._executor_failure(state["tasks"][tid], exc)

    @staticmethod
    def _executor_failure(task_state: dict, exc: Exception) -> tuple[bool, str, list, str]:
        trace = traceback.format_exc()
        run_id = task_state["run_id"]
        row = runs_store.get(run_id)
        code = "E_WORKFLOW_TASK_EXCEPTION"
        if row is not None:
            chain = runs_store.result_of(row)
            if chain is None or derive_public_result(
                chain.get("receipt"), chain, runs_store.order_of(row)
            )["status"] == "unknown":
                code = "E_EXECUTION_UNKNOWN"
        error = f"{code}: {type(exc).__name__}: {exc}"
        Orchestrator._trace(task_state, "executor_exception", run_id=run_id,
                            detail=error, traceback=trace)
        return False, error, [], run_id

    def _apply_result(self, st: dict, tid: str, ok: bool, err: str, artifacts: list,
                      run_id: str, done: set, failed: set) -> None:
        """将单次 executor 结果落入任务状态与 history（仅主线程调用，不含 blocked 传播）。"""
        st["run_id"] = run_id
        st.pop("queueWait", None)
        if ok:
            st["status"] = "verified"
            st["artifacts"] = artifacts
            st["error"] = ""
            done.add(tid)
        else:
            st["status"] = "failed"
            st["error"] = err
            failed.add(tid)
  # attempts 轨迹带 runId，原 runId 关联在状态文件 history 可见
            st.setdefault("history", []).append(
                {"reason": "dispatch_failed", "attempt": st["attempts"],
                 "run_id": run_id, "error": err, "at": _now()}
            )

    def _propagate_blocked(self, tasks: dict, failed: set) -> None:
        """将 failed 集合的传递后继 pending/ready 任务标为 blocked。"""
        for bid in self.dag.blocked_by(failed):
            bt = tasks.get(bid)
            if bt and bt["status"] in ("pending", "ready"):
                bt["status"] = "blocked"
                bt["error"] = "blocked by %s" % sorted(failed)

    def _all_deps(self, tid: str) -> set:
        """tid 的全部传递依赖 id 集合（不含自身）。"""
        seen: set = set()
        stack = list((self.dag.task(tid) or {}).get("deps", []))
        while stack:
            dep = stack.pop()
            if dep in seen:
                continue
            seen.add(dep)
            stack.extend((self.dag.task(dep) or {}).get("deps", []))
        return seen

    def _recover_stage(self, stage_no: int, state: dict, done: set, recovered: set,
                       no_recover: set | None = None) -> None:
        """单趟重置 stage_no 内可恢复（传递依赖均已 verified）的 failed/blocked 任务为 pending。"""
        tasks = state["tasks"]
        no_recover = no_recover or set()
        for tid in self.dag.all_ids():
            if self._stage_of(tid) != stage_no or tid in recovered or tid in no_recover:
                continue
            t = tasks.get(tid)
            if not t or t["status"] not in ("failed", "blocked"):
                continue
            if str(t.get("error") or "").startswith("E_EXECUTION_UNKNOWN"):
                continue
            deps = self._all_deps(tid)
            if not deps.issubset(done):
                continue
            history = t.setdefault("history", [])
            history.append(
                {"error": t.get("error", ""), "attempts": t.get("attempts", 0), "at": _now()}
            )
            t["attempts"] = t.get("attempts", 0) + 1
            t["status"] = "pending"
            t["error"] = ""
            t["updated_at"] = _now()
            recovered.add(tid)
            self._save(state)

    @staticmethod
    def _trace(t: dict, reason: str, **extra) -> None:
        """resume 处置 history 轨迹的单一落账入口（五种处置分支共用，防漂移）：
        reason + 当时 attempts + 时间戳；extra 按需附 run_id/detail。
        注意：_apply_result 的 dispatch_failed 轨迹用 "attempt" 键（历史数据
        契约），与本入口的 "attempts" 不同，不得混并。"""
        t.setdefault("history", []).append(
            {"reason": reason, "attempts": t.get("attempts", 0), "at": _now(), **extra})

    def _reset_dispatched_zombies(self, state: dict) -> dict:
        """按 _dispatched_disposition 证据门控处置崩溃残留的 dispatched 任务（不自动重置）。"""
        out = {"reset": 0, "settled": 0, "in_flight": [], "needs_escalation": [],
               "needs_review": [], "settled_failed": []}
        tasks = state["tasks"]
        changed = False
        for tid in sorted(tasks):
            t = tasks[tid]
            if t.get("status") != "dispatched":
                continue
  # 合并 plan task（补 cwd/backend 等 plan 字段）与状态记录（status/history 等）
            merged = dict(self.dag.task(tid) or {"id": tid})
            merged.update(t)
            d = self._dispatched_disposition(merged)
            action = d.get("action")
            if action in ("settle_done", "settle_failed"):
                accepted = action == "settle_done"
                t["status"] = "verified" if accepted else "failed"
                t["error"] = "" if accepted else str(d.get("error") or "receipt accepted=False")
                t.pop("queueWait", None)
                if accepted:
                    t["artifacts"] = d["artifacts"]
                if d.get("run_id"):
                    t["run_id"] = d["run_id"]  # 补账同时落 runId 关联
                self._trace(t, "resume_settle_receipt_done" if accepted
                            else "resume_settle_receipt_failed",
                            run_id=d.get("run_id", ""))
                out["settled"] += 1
                if not accepted:
                    out["settled_failed"].append(tid)
                changed = True
            elif action == "reset":
                self._trace(t, "resume_reset_from_dispatched")
                t["status"] = "pending"
                t["error"] = ""
                changed = True
                out["reset"] += 1
            elif action == "needs_review":  # 终态不可确认，fail-closed 待人工核查
                self._trace(t, "resume_needs_review", detail=d.get("detail", ""))
                out["needs_review"].append(tid)
                changed = True
            elif action == "needs_escalation":  # 目录静止不足以判停，升级人工裁决
                self._trace(t, "resume_needs_escalation", detail=d.get("detail", ""))
                out["needs_escalation"].append(tid)
                changed = True
            else:  # keep：在途执行者，明确不动
                self._trace(t, "resume_keep_in_flight", detail=d.get("detail", ""))
                out["in_flight"].append(tid)
                changed = True
            t["updated_at"] = _now()
        if out["settled_failed"]:
  # 失败阻塞传播：补账 failed 的后继全标 blocked（与派发失败语义一致）
            self._propagate_blocked(tasks, set(out["settled_failed"]))
        if changed:
            self._save(state)
        return out

    def _dispatched_disposition(self, task: dict) -> dict:
        run_id = task.get("run_id") or (task.get("queueWait") or {}).get("runId")
        row = runs_store.get(run_id) if run_id else None
        if row is None or row["task_id"] != task["id"]:
            return {"action": "needs_escalation", "run_id": run_id,
                    "detail": "缺少与当前任务关联的 SQLite 派工记录，保持原任务等待核对。"}
        if row["finished_at"] is None:
            return {"action": "keep", "run_id": run_id, "detail": "派工仍在途，等待同一 runId。"}
        chain = runs_store.result_of(row)
        result = derive_public_result(chain.get("receipt"), chain, chain["order"])
        if result["status"] == "unknown":
            return {"action": "needs_review", "run_id": run_id, "detail": "投递终态未知，保持原任务等待核对。"}
        return {"action": "settle_done" if result["accepted"] else "settle_failed", "run_id": run_id,
                "error": chain.get("error"), "artifacts": result["artifacts"]}

    def _run_loop(self, state: dict, max_stages: int | None, recover: bool = False,
                  parallel: bool = False, no_recover: set | None = None) -> dict:
        tasks = state["tasks"]
        done = {tid for tid, t in tasks.items() if t["status"] == "verified"}
        failed = {tid for tid, t in tasks.items() if t["status"] == "failed"}
  # 本次恢复已重置过的任务（每个至多重置一次，防无限重试）
        recovered: set = set()
  # 证据门控补账为 failed 的任务：本轮 resume 不再自动重试（终态=回执事实）
        no_recover = no_recover or set()

        stages = self.dag.stages()
        if max_stages is not None:
            stages = stages[:max_stages]

        barrier_down = False  # fail-closed：失败后不再启动后续阶段
        for stage_no in stages:
            while True:
                if recover:
  # 仅 resume：逐趟重扫本阶段 failed/blocked（不动点迭代）——
  # 同阶段 A failed→B blocked（B deps A）时，A 派发 verified 后
  # 下一趟即解锁 B；每个任务由 recovered 保证至多重置一次。
                    self._recover_stage(stage_no, state, done, recovered, no_recover)
                ready_now = set(self.dag.ready(done))
                cand = [
                    tid
                    for tid in self.dag.all_ids()
                    if tid in ready_now
                    and self._stage_of(tid) == stage_no
                    and tasks[tid]["status"] in ("pending", "ready")
                ]
                if not cand:
                    break
                if parallel:
  # 阶段内并行（候选含恢复循环产物），收齐后统一写状态；
  # 本批有失败 → barrier 下，本阶段剩余照跑、后续阶段不再启动。
                    if self._dispatch_batch(cand, state, done, failed):
                        barrier_down = True
                    continue
                tid = cand[0]
                st = tasks[tid]
                self._begin_dispatch(st)
                self._save(state)

                ok, err, artifacts, run_id = self._dispatch(tid, state)
                self._apply_result(st, tid, ok, err, artifacts, run_id, done, failed)
                if not ok:
                    barrier_down = True
  # 失败阻塞传播：blocked_by(failed) 全标 blocked（含后续阶段）
                    self._propagate_blocked(tasks, failed)
                st["updated_at"] = _now()
                self._save(state)
  # barrier 已下：同阶段剩余 ready 照跑（while 循环继续），循环自然结束后不再进下一阶段
            if barrier_down:
                break
        return self._summary_from_state(state)

    @staticmethod
    def _begin_dispatch(task_state: dict) -> None:
        task_state.pop("queueWait", None)
        task_state.update(status="dispatched", run_id=orders.new_run_id(), updated_at=_now())
        task_state["attempts"] += 1

    def _dispatch_batch(self, cand: list, state: dict, done: set, failed: set) -> bool:
        """阶段内并行派发一批同阶段任务：主线程先记 dispatched，回收结果后统一写回并传播 blocked。"""
        tasks = state["tasks"]
        t0: dict = {}
        for tid in cand:
            self._begin_dispatch(tasks[tid])
            t0[tid] = time.monotonic()
        self._save(state)

        workers = max(1, min(len(cand), self.max_parallel))
        results: dict = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {}
            for tid in cand:
                task, ctx = self._task_ctx(tid, state)  # 主线程构造，线程不读 state
                futs[pool.submit(self._call_executor, task, ctx, self.executor)] = tid
            for fut in concurrent.futures.as_completed(futs):
                tid = futs[fut]
                try:
                    results[tid] = fut.result()
                except Exception as exc:
                    results[tid] = self._executor_failure(tasks[tid], exc)

        any_failed = False
        for tid in cand:
            ok, err, artifacts, run_id = results[tid]
            st = tasks[tid]
            self._apply_result(st, tid, ok, err, artifacts, run_id, done, failed)
            if not ok:
                any_failed = True
            st["wall_ms"] = int((time.monotonic() - t0[tid]) * 1000)
            st["updated_at"] = _now()
        if any_failed:
  # 失败阻塞传播：收齐本批后统一做（barrier 语义不变）
            self._propagate_blocked(tasks, failed)
        self._save(state)
        return any_failed

    def _summary_from_state(self, state: dict) -> dict:
        tasks = state.get("tasks", {})
  # per-task duration：wall_ms = dispatched → 主线程统一回收落账的墙钟耗时
        durations = {
            tid: t["wall_ms"]
            for tid, t in tasks.items()
            if isinstance(t.get("wall_ms"), (int, float))
        }
  # 分桶/升级语义复用 task_buckets 单一权威（MCP guanjia_status 同源）
        return {**task_buckets(tasks),
                "durations": {tid: durations[tid] for tid in sorted(durations)}}
