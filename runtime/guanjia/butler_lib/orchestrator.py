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

from . import db, orders, recovery, runs_store, workflow_index
from .secrets import redact
from .run_outcome import project_result
from .runtime_config import runs_root
from .storage import STATE_FILENAME as ORCHESTRATOR_STATE_FILENAME, write_json

from .dag import Dag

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
        "cancelled": by("cancelled"),
        "not_started": sorted(by("pending") + by("ready")),
        "escalate": sorted(
            t for t, x in tasks.items()
            if isinstance(x, dict) and x.get("status") == "failed"
            and x.get("attempts", 0) >= 2),
    }

def summary_status(summary: dict) -> str:
    """Derive a truthful workflow status from task buckets and gate outputs."""
    if summary.get("in_flight"):
        return "in_flight"
    if summary.get("needs_review") or summary.get("needs_escalation"):
        return "needs_attention"
    if (
        summary.get("error")
        or summary.get("failed")
        or summary.get("blocked")
        or summary.get("cancelled")
        or summary.get("not_started")
        or summary.get("incomplete")
    ):
        return "failed"
    return "completed"


class Orchestrator:
    SCHEMA = "butler-orchestrator/1"
    STATE_FILENAME = ORCHESTRATOR_STATE_FILENAME

    def __init__(self, plan: dict, state_dir: Path, executor=None, max_parallel: int = 2,
                 runs_root: Path | None = None, *, prepare=None):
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
        self.prepare = prepare
        self.max_parallel = max(1, int(max_parallel))
        self.state_dir = Path(state_dir)
        self.state_path = self.state_dir / self.STATE_FILENAME
        self.runs_root = Path(runs_root) if runs_root else None
        self.plan_revision = plan.get("plan_revision", 1)
        self._original_request = plan.get("original_request", "")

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
                "run_id": orders.new_run_id(),
                "goal": info.get("goal") or (self._original_request if info.get("readOnly") is True else ""),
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
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def _save(self, state: dict) -> None:
        state["updated_at"] = _now()
        write_json(self.state_path, state)

    def initialize(self) -> dict:
        state = self._load()
        if state is None:
            state = self._new_state()
            self._save(state)
        return state

    def run(self, max_stages: int | None = None, parallel: bool = False) -> dict:
        """parallel=False（默认）= 串行语义；parallel=True 走阶段内
        并行（阶段间 barrier、单 writer 状态写，见模块 docstring）。"""
        if self.executor is None:
            return {"error": "E_NO_EXECUTOR"}
        if not self.dag.is_valid():
            return {"error": "E_INVALID_PLAN", "details": self.dag.errors()}
        return self._run_loop(self.initialize(), max_stages, parallel=parallel)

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
        summary["status"] = summary_status(summary)
        return summary

    def _resolve_runs_root(self) -> Path:
        if self.runs_root is not None:
            return Path(self.runs_root)
        return runs_root()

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
            "required_dependencies": self._all_deps(tid),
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
    def _call_executor(task: dict, ctx: dict, executor) -> tuple[str, str, list, str]:
        """Execute a task and return its terminal status, error, artifacts and run ID."""
        result = executor(task, ctx)
        if not isinstance(result, dict):
            raise TypeError("E_BAD_EXECUTOR_RESULT: executor 必须返回任务回执")
        run_id = str(result.get("run_id") or ctx["run_id"])
        if result.get("cancelled"):
            return "cancelled", str(result["error"]), [], run_id
        if not result.get("submitted"):
            return "failed", str(result.get("error") or "not submitted"), [], run_id
        if not result.get("verified"):
            return "failed", str(result.get("error") or "submitted but not verified"), [], run_id
        return "verified", "", list(result.get("artifacts", [])), run_id

    @staticmethod
    def _executor_failure(task_state: dict, exc: Exception) -> tuple[str, str, list, str]:
        trace = redact(traceback.format_exc())
        run_id = task_state["run_id"]
        row = runs_store.get(run_id)
        code = "E_WORKFLOW_TASK_EXCEPTION"
        if row is not None:
            chain = runs_store.result_of(row)
            if chain is None or project_result(
                chain.get("receipt"), chain, runs_store.order_of(row)
            )["status"] == "unknown":
                code = "E_EXECUTION_UNKNOWN"
        error = f"{code}: {type(exc).__name__}: {redact(str(exc))}"
        Orchestrator._trace(task_state, "executor_exception", run_id=run_id,
                            detail=error, traceback=trace)
        return "failed", error, [], run_id

    def _apply_result(self, st: dict, tid: str, status: str, err: str, artifacts: list,
                      run_id: str, done: set, failed: set) -> None:
        """将单次 executor 结果落入任务状态与 history（仅主线程调用，不含 blocked 传播）。"""
        st["run_id"] = run_id
        st.update(status=status, artifacts=artifacts, error=err, updated_at=_now())
        if status == "verified":
            done.add(tid)
            failed.discard(tid)
        else:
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
                bt["error"] = "blocked by %s" % sorted(failed.intersection(self._all_deps(bid)))
                bt["updated_at"] = _now()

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
            if str(t.get("error") or "").startswith(("E_EXECUTION_UNKNOWN", "E_RUNNER_IDLE_TIMEOUT", "E_RUNNER_TIMEOUT")):
                continue
            deps = self._all_deps(tid)
            if not deps.issubset(done):
                continue
            history = t.setdefault("history", [])
            history.append(
                {"run_id": t.get("run_id"), "status": t["status"],
                 "error": t.get("error", ""), "attempts": t.get("attempts", 0), "at": _now()}
            )
            t["status"] = "pending"
            run_id = orders.new_run_id()
            workflow_index.register_retry(t.get("run_id"), run_id)
            t["run_id"] = run_id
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
        run_ids = {task["run_id"] for task in tasks.values()
                   if task["status"] in ("pending", "ready", "dispatched") and task.get("run_id")}
        if run_ids:
            recovery.settle_runs(self._resolve_runs_root(), run_ids=run_ids)
        changed = False
        for tid in sorted(tasks):
            t = tasks[tid]
            status = t["status"]
            if status in ("pending", "ready"):
                rid = t.get("run_id")
                row = runs_store.get(rid) if rid else None
                if row is None or row["task_id"] != tid:
                    continue
                t["status"] = "dispatched"
                changed = True
            elif status != "dispatched":
                continue
            # 合并 plan task（补 cwd/backend 等 plan 字段）与状态记录（status/history 等）
            merged = dict(self.dag.task(tid) or {"id": tid})
            merged.update(t)
            d = self._dispatched_disposition(merged)
            action = d.get("action")
            if action in ("settle_done", "settle_failed"):
                accepted = action == "settle_done"
                if not accepted and d.get("safe_to_retry"):
                    t["status"] = "pending"
                    t["error"] = ""
                    t.pop("run_id", None)
                    self._trace(t, "resume_retry_unsent", run_id=d.get("run_id", ""))
                    out["reset"] += 1
                    changed = True
                    continue
                t["status"] = "verified" if accepted else d["status"]
                t["error"] = "" if accepted else str(d.get("error") or "receipt accepted=False")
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
            elif action == "start_queued":
                self._trace(t, "resume_start_unclaimed_run", run_id=d["run_id"])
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
        run_id = task.get("run_id")
        with db.connect() as conn:
            row = runs_store.get(run_id, conn=conn) if run_id else None
            if row is None and run_id and workflow_index.cancelled_before_start(conn, run_id):
                return {"action": "settle_failed", "run_id": run_id, "status": "cancelled",
                        "error": workflow_index.CANCELLED_BEFORE_START}
        if row is None or row["task_id"] != task["id"]:
            return {"action": "needs_escalation", "run_id": run_id,
                    "detail": "缺少与当前任务关联的 SQLite 派工记录，保持原任务等待核对。"}
        if row["finished_at"] is None:
            if self.prepare is not None and row["runner_pid"] is None and runs_store.latest_attempt(run_id) is None:
                return {"action": "start_queued", "run_id": run_id}
            return {"action": "keep", "run_id": run_id, "detail": "派工仍在途，等待同一 runId。"}
        chain = runs_store.result_of(row)
        result = project_result(chain.get("receipt"), chain, chain["order"])
        if result["status"] == "unknown":
            return {"action": "needs_review", "run_id": run_id, "detail": "投递终态未知，保持原任务等待核对。"}
        return {"action": "settle_done" if result["accepted"] else "settle_failed", "run_id": run_id,
                "status": "cancelled" if result["status"] == "cancelled" else "failed",
                "error": chain.get("error"), "artifacts": result["artifacts"],
                "safe_to_retry": row["state"] == "not_sent" and row["error_code"] == "E_RUNNER_EXIT_BEFORE_SEND"}

    def _run_loop(self, state: dict, max_stages: int | None, recover: bool = False,
                  parallel: bool = False, no_recover: set | None = None) -> dict:
        tasks = state["tasks"]
        done = {tid for tid, task in tasks.items() if task["status"] == "verified"}
        failed = {tid for tid, task in tasks.items() if task["status"] in ("failed", "cancelled")}
        recovered: set = set()
        workers = self.max_parallel if parallel else 1
        stages = self.dag.stages()[:max_stages]
        in_flight = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for stage in stages:
                while True:
                    cancelled = set()
                    with db.connect() as conn:
                        for tid, task in tasks.items():
                            if task["status"] not in ("pending", "ready") or not task.get("run_id"):
                                continue
                            error = workflow_index.task_cancellation(conn, task["run_id"], tid)
                            if error is not None:
                                task.update(status="cancelled", error=error, updated_at=_now())
                                cancelled.add(tid)
                    if cancelled:
                        failed.update(cancelled)
                        self._propagate_blocked(tasks, cancelled)
                        self._save(state)
                    if recover:
                        self._recover_stage(stage, state, done, recovered, no_recover)
                    self._propagate_blocked(tasks, failed - recovered)
                    ready = [
                        tid for tid in self.dag.ready(done)
                        if self._stage_of(tid) == stage and tasks[tid]["status"] in ("pending", "ready")
                    ]
                    available = workers - len(in_flight)
                    for tid in ready[:available]:
                        task_state = tasks[tid]
                        if not task_state.get("run_id"):
                            task_state["run_id"] = orders.new_run_id()
                            self._save(state)
                        task, ctx = self._task_ctx(tid, state)
                        task_state["attempts"] += 1
                        ctx["attempt"] = task_state["attempts"]
                        if self.prepare is not None:
                            try:
                                self.prepare(task, ctx)
                            except Exception as exc:
                                self._apply_result(task_state, tid, *self._executor_failure(task_state, exc), done, failed)
                                self._propagate_blocked(tasks, {tid})
                                self._save(state)
                                continue
                        task_state.update(status="dispatched", updated_at=_now())
                        self._save(state)
                        future = pool.submit(self._call_executor, task, ctx, self.executor)
                        in_flight[future] = tid, time.monotonic()
                    if not in_flight:
                        break
                    finished, _ = concurrent.futures.wait(
                        in_flight, timeout=0.25, return_when=concurrent.futures.FIRST_COMPLETED
                    )
                    for future in finished:
                        tid, started = in_flight.pop(future)
                        task = tasks[tid]
                        try:
                            result = future.result()
                        except Exception as exc:
                            result = self._executor_failure(task, exc)
                        self._apply_result(task, tid, *result, done, failed)
                        if result[0] != "verified":
                            self._propagate_blocked(tasks, {tid})
                        task["wall_ms"] = int((time.monotonic() - started) * 1000)
                        self._save(state)
                if any(tasks[tid]["status"] == "failed" and self._stage_of(tid) == stage for tid in failed):
                    for tid, task in tasks.items():
                        if self._stage_of(tid) > stage and task["status"] in ("pending", "ready"):
                            task.update(status="blocked", error=f"blocked by stage {stage}", updated_at=_now())
                    self._save(state)
                    break
                if any(self._stage_of(tid) == stage and task["status"] == "dispatched"
                       for tid, task in tasks.items()):
                    break
        return self._summary_from_state(state)

    def _summary_from_state(self, state: dict) -> dict:
        tasks = state.get("tasks", {})
        # per-task duration：wall_ms = dispatched → 主线程统一回收落账的墙钟耗时
        durations = {
            tid: t["wall_ms"]
            for tid, t in tasks.items()
            if isinstance(t.get("wall_ms"), (int, float))
        }
        # 分桶/升级语义复用 task_buckets 单一权威（MCP guanjia_status 同源）
        summary = {
            **task_buckets(tasks),
            "durations": {tid: durations[tid] for tid in sorted(durations)},
        }
        summary["status"] = summary_status(summary)
        return summary
