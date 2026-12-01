# -*- coding: utf-8 -*-
"""butler_lib.orchestrator — 多阶段 DAG 任务编排器与状态机管理。

状态路径：pending -> ready -> dispatched -> submitted -> verified / failed / blocked。
失败触发同阶段继续、后续阶段 barrier 阻断；resume 按 chain-result.json 证据补账或 fail-closed。
并行模式下遵循单 writer：工作线程仅执行注入的 executor，主线程统一写状态。
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import time
from pathlib import Path

from . import recovery
from .fs_safety import read_json_dict
from .run_results import derive_public_result
from .runtime_config import runs_root
from .storage import STATE_FILENAME as ORCHESTRATOR_STATE_FILENAME, write_json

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
        with open(self.state_path, "r", encoding="utf-8") as fh:
            return json.load(fh)

    def _save(self, state: dict) -> None:
        """原子写（storage.write_json 权威：.tmp + os.replace + Windows 重试）。"""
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
        """唯一权威终态派生入口：读 runs/<runId>/receipt+chain+order → derive_public_result。

        result/wait/status、面板展示全部消费本方法，
        保证同一 run 对外终态一致（消除 receipt=completed 而 chain=unknown 的分裂）。
        只读，不改写任何状态文件；补账落盘由调用方原子执行。"""
        run_id = str(run_id)
        root = self._resolve_runs_root()
        run_dir = root / run_id
        receipt_p = run_dir / "receipt.json"
        chain_p = run_dir / "chain-result.json"
        receipt = read_json_dict(receipt_p)
        chain = read_json_dict(chain_p)
        order = read_json_dict(run_dir / "order.json")
        result = derive_public_result(receipt, chain, order)
        return {"runId": run_id, "found": receipt_p.is_file() or chain_p.is_file(), **result}


  # ---------- 内部 ----------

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
            "backend": task.get("backend", ""),
  # 授权附件随派工入参透传（executor 组单后以 keyword-only
  # attachments=order.get("attachments") or [] 调 backend，见 backends）。
            "attachments": list(task.get("attachments") or []),
        }
        return task, ctx

    @staticmethod
    def _call_executor(task: dict, ctx: dict, executor) -> tuple[bool, str, list, str]:
        """只跑 executor（可在线程中调用，不触状态）。返回 (ok, error, artifacts, run_id)。
        run_id：executor 返回值可携带的 "run_id"（原始 runId 关联），缺省 ""。"""
        run_id = ""
        try:
            result = executor(task, ctx)
        except Exception as exc:  # executor 异常 → failed
            return False, "%s: %s" % (type(exc).__name__, exc), [], run_id
        if not isinstance(result, dict):
            return False, "E_BAD_EXECUTOR_RESULT", [], run_id
        run_id = str(result.get("run_id") or "")
        if not result.get("submitted"):
            return False, str(result.get("error") or "not submitted"), [], run_id
        if not result.get("verified"):
  # submitted/verified 分离：提交了但未验证 = failed，不冒称完成
            return False, str(result.get("error") or "submitted but not verified"), [], run_id
        return True, "", list(result.get("artifacts", [])), run_id

    def _dispatch(self, tid: str, state: dict) -> tuple[bool, str, list, str]:
        """调用注入的 executor。返回 (ok, error, artifacts, run_id)。"""
        task, ctx = self._task_ctx(tid, state)
        return self._call_executor(task, ctx, self.executor)

    def _apply_result(self, st: dict, tid: str, ok: bool, err: str, artifacts: list,
                      run_id: str, done: set, failed: set) -> None:
        """将单次 executor 结果落入任务状态与 history（仅主线程调用，不含 blocked 传播）。"""
        if ok:
            st["status"] = "verified"
            st["artifacts"] = artifacts
            st["error"] = ""
            if run_id:
                st["run_id"] = run_id  # 原 runId 关联落账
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
            d = self._dispatched_disposition(merged, self.state_dir)
            action = d.get("action")
            if action in ("settle_done", "settle_failed"):
                accepted = action == "settle_done"
                t["status"] = "verified" if accepted else "failed"
                t["error"] = "" if accepted else str(d.get("error") or "receipt accepted=False")
                if accepted:
                    t["artifacts"] = list(t.get("artifacts") or [])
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

    def _latest_run_id(self, task: dict) -> str:
        """取该任务最近一次已知 run_id（轨迹）：优先 task["run_id"]（成功落账），
        否则取 history 中最后一条带 run_id 的轨迹（append 序即时间序）。
        找不到 → ""（调用方按无 receipt 处理）。"""
        rid = ""
        for h in task.get("history") or []:
            r = str((h or {}).get("run_id") or "")
            if r:
                rid = r
        if task.get("run_id"):
            rid = str(task["run_id"])
        return rid

    def _dispatched_disposition(self, task: dict, state_dir: Path) -> dict:
        """判定单个 dispatched 任务的恢复动作（settle_done/settle_failed/needs_review/needs_escalation/keep）。"""
        rid = self._latest_run_id(task)
        if self.runs_root is not None and rid:
  # chain-result（业务验收最终结论）先于 receipt 判定，且是
  # 唯一终态补账依据；receipt.accepted 只反映 GUI 驱动执行结果。
            chain_p = self.runs_root / str(rid) / "chain-result.json"
            receipt_p = self.runs_root / str(rid) / "receipt.json"
            if chain_p.is_file():
                chain = read_json_dict(chain_p)
                if (isinstance(chain, dict) and isinstance(chain.get("accepted"), bool)
                        and not str(chain.get("error") or "").startswith("E_EXECUTION_UNKNOWN")):
                    accepted = bool(chain["accepted"])
                    return {
                        "action": "settle_done" if accepted else "settle_failed",
                        "run_id": rid,
                        "error": str(chain.get("error") or "") if not accepted else "",
                        "detail": "chain-result 在案 accepted=%s（runId=%s）→ 按业务"
                                  "验收事实补账终态，不重置（receipt.accepted 仅驱动"
                                  "回执，不作终态依据）" % (accepted, rid),
                    }
  # chain 在案但损坏/无 accepted：文件存在不能单独证明旧执行安全停止，
  # 终态不可确认 → 保持 unknown（needs_review），禁止自动重派/重置
                return {"action": "needs_review", "run_id": rid,
                        "detail": "chain-result 在案但损坏或无 accepted 字段"
                                  "（runId=%s）→ 最终业务结论不可确认，保持 dispatched"
                                  " 待人工核查，不重置不重派" % rid}
            if receipt_p.is_file():
  # 仅驱动回执、缺最终业务验收结果：runner 未必结束 → 不补账不重置，
  # 保持 dispatched 待人工核查（receipt.accepted 不作终态依据）
                return {"action": "needs_review", "run_id": rid,
                        "detail": "仅 receipt 在案、chain-result 缺失（runId=%s）→ "
                                  "有驱动回执但缺最终业务验收结果，保持 dispatched "
                                  "待人工核查，不补账不重置" % rid}
        cwd = task.get("cwd")
        if not cwd:
  # 无产物目录信息 = 无任何执行者证据 → 不能判停，升级人工裁决
            return {"action": "needs_escalation", "run_id": rid,
                    "detail": "无 receipt/chain 且任务无 cwd 产物目录（无执行者证据）"
                              "→ 升级人工裁决，不自动重置"}
        frozen = recovery.directory_frozen(Path(cwd), quiet_minutes=5)
        if frozen:
            return {"action": "needs_escalation", "run_id": rid,
                    "detail": "无 receipt/chain 且产物目录 mtime 已静止（%s）——目录静止"
                              "≠执行者已停（GUI 可长时间不写产物）→ 升级人工裁决，"
                              "不自动重置" % cwd}
        return {"action": "keep", "run_id": rid,
                "detail": "无 receipt/chain 且产物目录未冻结（%s）→ 有在途执行者，保持 dispatched" % cwd}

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
                if st["status"] == "pending":
                    st["status"] = "ready"
                    self._save(state)
                st["status"] = "dispatched"
                st["attempts"] += 1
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

    def _dispatch_batch(self, cand: list, state: dict, done: set, failed: set) -> bool:
        """阶段内并行派发一批同阶段任务：主线程先记 dispatched，回收结果后统一写回并传播 blocked。"""
        tasks = state["tasks"]
        t0: dict = {}
        for tid in cand:
            st = tasks[tid]
            if st["status"] == "pending":
                st["status"] = "ready"
            st["status"] = "dispatched"
            st["attempts"] += 1
            st["updated_at"] = _now()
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
                results[tid] = fut.result()  # _call_executor 不抛异常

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
