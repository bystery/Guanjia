# -*- coding: utf-8 -*-
"""butler_lib.orchestrator — 编排器（Task Unit 状态机 + 失败阻塞传播）。

依赖 butler_lib.dag.Dag（契约：errors/is_valid/ready/stages/blocked_by/task/all_ids）。

核心规则：
- original_request（原话逐字）写入状态文件后不再改动，含 resume。
- Task Unit 状态机：pending → ready → dispatched → submitted → verified / failed / blocked。
- submitted=True 但 verified=False 记 failed（submitted/verified 分离，不冒称完成）。
- 失败后 blocked_by(failed) 全标 blocked；本阶段剩余照跑，后续阶段不再启动（barrier fail-closed）。
- 状态文件是唯一当前状态入口；写前 .tmp + os.replace 原子替换。
- 状态文件另存 "plan_fingerprint"：对 plan["tasks"] 的稳定 JSON 规范化
  （json.dumps(tasks, ensure_ascii=False, sort_keys=True, separators=(",", ":"))）
  取 sha256 十六进制摘要。plan 内容变而 plan_revision 未 bump 时指纹必变，
  resume 据此检出（与 plan_revision 任一不匹配都报 E_PLAN_REVISION_MISMATCH）。
- resume() 语义 = 恢复未完成工作：对状态文件里所有 status=dispatched 的任务
  （"回执不明"）做**证据门控处置**——构造函数
  可选传入 runs_root 启用安全门：
  ① runs/<runId>/chain-result.json 在案且可解析且含 accepted → 按**业务验收
  事实**补账终态（accepted=True→verified；False→failed）。why：chain.accepted
  才是综合业务验收（accept_order）+弹窗门后的**最终业务结论**，是唯一终态
  补账依据；receipt.accepted 只反映 GUI 驱动执行结果——典型场景 GUI 成功
  创建文件（receipt accepted=True）但业务验收 file_contains 判不满足
  （chain accepted=False），最终任务必须 failed，故不按 receipt 补账；
  ② 仅 receipt 在案（chain 缺失）→ needs_review：不补账、不重置、不重派，
  保持 dispatched 待人工核查（runner 未必结束/最终业务验收结果缺失）；
  ③ chain 在案但损坏或无 accepted → needs_review（文件存在不能单独证明旧
  执行安全停止，无法确认时保持 unknown，禁止自动重派/重置）；
  ④ 无 receipt/chain → 看任务 cwd 产物目录 mtime 是否冻结（recovery.
  directory_frozen，复用 guard_frozen 判定）：已冻结=不能证明执行者已停 →
  needs_escalation（目录静止≠执行者已停，不自动重置）；未冻结=有
  在途执行者 → 保持 dispatched，summary["in_flight"] 列出这些任务，调用方
  不得再动。任何路径（含 runs_root 未传）都不存在自动 reset：runs_root
  未传时证据不可查，一律 fail-closed（needs_escalation/keep）。补账/needs_review/
  needs_escalation 均记 history；再逐阶段不动点恢复——每趟把该
  阶段内 failed/blocked 且全部传递依赖已 verified 的任务重置为 pending
  （attempts+1，原 error 存入 history 数组），派发 verified 后再重扫，直至无新
  重置（每个任务每次 resume 至多重置一次），然后走正常 run 循环（含 barrier
  fail-closed）。
- summary() 只读，不改动任何状态。
- executor 由调用方注入，executor=None 时 run() 返回 E_NO_EXECUTOR。
- 阶段内并行（可选，默认关闭）：run(parallel=True) / resume(parallel=True) 时
  阶段内并行、阶段间 barrier。单 writer 纪律：所有状态变更（含 dispatched
  标记与 _save）只在主线程做，工作线程只跑注入的 executor 并返回结果 dict。
  注入的 executor 必须线程安全：不得共享可变状态（GUI 驱动各任务用独立
  executor 实例，不共享）；orchestrator 保证派发期间不修改 state，executor
  只读 ctx/task。
- 改派=有限换执行者：plan task 可选字段 "fallback_backends": [str]
  （首为主 backend，语义由 executor 解释）。orchestrator 不自行选路，只把
  task 的 fallback_backends 透传进 executor ctx：ctx 含 "backend"（主）、
  "fallback_backends"（列表）、"attempt"（当前尝试序号，1 基），是否换路线
  由 executor（/decider 接线在调用方）决定。
- runId 透传：executor 返回值可带 "run_id"；orchestrator 把它记录在
  任务状态（成功 → task["run_id"]；失败 → history 追加含 run_id 的
  dispatch_failed 轨迹），保证"原 runId 关联"在状态文件 history 中可见。
- 升级语义（needs_escalation 内联，不 import recovery.py 以避免循环
  依赖）：summary 对 attempts>=2 仍 failed 的任务附 "escalate": True
  （summary["escalate"] 为相应 id 列表）；blocked/failed 语义不变。
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import time
from pathlib import Path

from . import dispatch_contract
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
# 权威终态派生（单一权威）：receipt+facts → status/accepted/facts/configCompliant。
# receipt.json / chain-result / guanjia_result / 面板全部消费本派生，禁止各处独立
# 发明终态。execution+artifact 决定完成/产物结论；config 单独标注，不抹掉已验证
# 产物与完成状态（禁止一个过度严格布尔覆盖全部）。
# ---------------------------------------------------------------------------

_EXEC_STATES = ("completed", "failed", "unknown", "not_sent", "cancelled")
_ARTIFACT_STATES = ("passed", "failed", "skipped")
_CONFIG_STATES = ("match", "mismatch", "unverified")

def _artifact_from_chain(chain: dict) -> str:
    acceptance = chain.get("acceptance")
    if not isinstance(acceptance, dict) or not acceptance:
  # 无独立验收记录：不得用业务 accepted 反推产物结论（循环污染：
  # 上一次 unknown 落账的 accepted=False 会把后续恢复抹成 failed）。
  # 完成以原生执行终态为准（skipped 分支）。
        return "skipped"
    verified = acceptance.get("verified")
    if verified is True:
        return "passed"
    if verified is False:
        return "failed"
    return "skipped"

def _config_fact(receipt: dict, order: dict | None) -> dict:
    requested = None
    if isinstance(order, dict):
        requested = order.get("model") or (order.get("butler") or {}).get("model")
    requested = requested or receipt.get("requestedModel")
    effective = receipt.get("effectiveModel") or (receipt.get("effectiveConfig") or {}).get("modelId")
    if not requested or not effective:
        return {"status": "unverified",
                "detail": "缺少请求模型或生效模型回读，无法确认配置符合性（不吞成执行失败）"}
    if dispatch_contract.normalize_model_id(requested) == dispatch_contract.normalize_model_id(effective):
        return {"status": "match", "detail": "模型符合（%s ≡ %s）" % (requested, effective)}
    return {"status": "mismatch",
            "detail": "配置不符合要求：请求 %s，生效 %s（单独标注，不抹掉执行/产物结论）"
                      % (requested, effective)}

def _receipt_facts(receipt: dict, chain: dict, order: dict | None) -> dict:
    raw = receipt.get("facts")
    if isinstance(raw, dict):
        execution = raw.get("execution") if isinstance(raw.get("execution"), dict) else {}
        artifact = raw.get("artifact") if isinstance(raw.get("artifact"), dict) else {}
        config = raw.get("config") if isinstance(raw.get("config"), dict) else {}
        exec_status = execution.get("status")
        if exec_status not in _EXEC_STATES:
            exec_status = dispatch_contract.dispatch_state(receipt)
        art_status = artifact.get("status")
        if art_status not in _ARTIFACT_STATES:
            art_status = _artifact_from_chain(chain)
        cfg_status = config.get("status")
        if cfg_status not in _CONFIG_STATES:
            cfg_status = "unverified"
        return _prune_success_details({
            "execution": {"status": exec_status, "detail": str(execution.get("detail") or "")},
            "artifact": {"status": art_status, "detail": str(artifact.get("detail") or "")},
            "config": {"status": cfg_status, "detail": str(config.get("detail") or "")},
        })
  # 旧 receipt 无 facts：用 dispatch_state/verification_status 现有语义兼容推导，不崩。
  # 站点终态失败（unknown + 终态错误码）如实派生 failed，不冒充"可能仍在执行"。
    execution = ("failed" if dispatch_contract.site_terminal_failure(receipt)
                 else dispatch_contract.dispatch_state(receipt))
    cfg = _config_fact(receipt, order)
  # 成功态的 detail 是写给人的开发注释（如"match"配一段解释），
  # 每次工具返回都烧宿主 token——成功/正常态直接不带 detail，异常态才说话。
    return _prune_success_details({
        "execution": {"status": execution,
                      "detail": str(receipt.get("error") or "")},
        "artifact": {"status": _artifact_from_chain(chain), "detail": ""},
        "config": cfg,
    })


# 成功/正常态的 detail 是开发注释式文案，每次工具返回都烧宿主
# token——成功态不带 detail，异常态才说话。词表与上方三事实权威词表同源：
# execution 成功=completed、artifact 成功=passed、config 成功=match。
_OK_FACT_STATES = frozenset({"completed", "passed", "match"})


def _prune_success_details(facts: dict) -> dict:
    for value in facts.values():
        if isinstance(value, dict) and value.get("status") in _OK_FACT_STATES:
            value.pop("detail", None)
    return facts


def _artifact_details(chain: dict, receipt: dict) -> list:
    out = []
    for a in ((chain.get("acceptance") or {}).get("artifacts") or []):
        if isinstance(a, dict) and a.get("path"):
            out.append({"path": a["path"], "sha256": a.get("sha256"), "bytes": a.get("bytes")})
    if not out:
        for a in (receipt.get("artifacts") or []):
            if isinstance(a, dict) and a.get("path"):
                out.append({"path": a["path"], "sha256": a.get("sha256"), "bytes": a.get("bytes")})
            elif isinstance(a, str) and a:
                out.append({"path": a, "sha256": None, "bytes": None})
    return out

def _reply_summary(reply: str) -> str:
  # 仅展示预览；完整 reply 原样保留在 result["reply"]，不静默截断用户回复。
    text = " ".join(str(reply or "").split())
    return text[:200] + ("…" if len(text) > 200 else "")

def derive_public_result(receipt, chain, order=None) -> dict:
    """唯一权威终态派生（纯函数，可离线单测）。receipt/chain 缺失按 {} 处理。

    status ∈ completed/failed/not_sent/cancelled/unknown；accepted=业务验收
    （execution 完成/未知 且 artifact 通过；config 不符不取消 accepted）。
    facts 三事实各自保留真实结论，config 单独经 configCompliant 标注。"""
    receipt = receipt if isinstance(receipt, dict) else {}
    chain = chain if isinstance(chain, dict) else {}
    facts = _receipt_facts(receipt, chain, order)
    execution = facts["execution"]["status"]
    artifact = facts["artifact"]["status"]
    if execution in (dispatch_contract.COMPLETED, dispatch_contract.UNKNOWN):
        if artifact == "passed":
            accepted = True
        elif artifact == "failed":
            accepted = False
        else:  # skipped：未声明产物验收，完成以原生执行终态为准
            accepted = execution == dispatch_contract.COMPLETED
    else:
        accepted = False
    if accepted:
        status = dispatch_contract.COMPLETED
    elif execution == dispatch_contract.NOT_SENT:
        status = dispatch_contract.NOT_SENT
    elif execution == dispatch_contract.CANCELLED:
        status = dispatch_contract.CANCELLED
    elif execution == dispatch_contract.UNKNOWN:
        status = dispatch_contract.UNKNOWN
    else:
        status = "failed"
    reply = receipt.get("reply") or chain.get("reply") or ""
    reply = reply if isinstance(reply, str) else ""
    details = _artifact_details(chain, receipt)
  # 完成确认按 Backend 能力路由——managed ack 仅限 managed CLI 会话；
  # 网页 reply_only（managedSession 恒 False）走原生回复确认，绝不强制 CLI-only managed ack。
    managed = bool((order or {}).get("managedSession"))
    return {
        "status": status,
        "accepted": accepted,
        "facts": facts,
        "configCompliant": {"match": True, "mismatch": False}.get(facts["config"]["status"]),
        "dispatchState": execution,
        "reply": reply,
        "replySummary": _reply_summary(reply),
        "artifacts": [a["path"] for a in details],
        "artifactDetails": details,
        "backend": receipt.get("backend") or (order or {}).get("backend"),
        "confirmation": {"route": "managed_ack" if managed else "native_reply",
                         "managedAckRequired": managed},
    }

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
        """对 plan["tasks"] 计算内容指纹。

        算法（契约，docstring 固化）：先做稳定 JSON 规范化——
        json.dumps(tasks, ensure_ascii=False, sort_keys=True, separators=(",", ":"))，
        再取 sha256 的十六进制摘要。任何任务字段（id/goal/stage/deps 等）
        的变化都会改变指纹，与 plan_revision 数字无关。
        """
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
        """恢复未完成工作：一律以磁盘状态为准。

        - 无状态文件 → E_NO_STATE。
        - plan_revision 数字或 plan_fingerprint（对 plan["tasks"] 的
          sha256 稳定 JSON 摘要，见 plan_fingerprint() docstring）任一与
          状态文件不符 → E_PLAN_REVISION_MISMATCH（指纹缺失也算不匹配，fail-closed）。
        - 随后进入 run 循环：先对 dispatched 任务做**证据门控处置**（见模块
          docstring 与 _dispatched_disposition()）：chain-result 在案且含
          accepted → 按业务验收事实补账终态（不重派；唯一补账依据）；仅 receipt
          在案 / chain 在案但损坏或无 accepted → needs_review（不补账、不重置、
          不重派，保持 dispatched 待人工核查）；无 receipt/chain 且
          目录冻结 → needs_escalation（不自动重置——目录静止≠执行者已停）；
          无证据且目录未冻结 → 保持 dispatched，返回 summary 附
          "in_flight"（有在途执行者，调用方不得再动）。
          任何路径（含 runs_root 未传）都不存在自动 reset（证据不可查 →
          fail-closed 待人工裁决）。
        - 再逐阶段不动点恢复 failed/blocked 任务（见 _run_loop / _recover_stage）。
        parallel=True 时恢复循环产物（重置为 pending 的任务）同样进入阶段内
        并行派发（见 run() docstring 与模块 docstring）。
        """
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
        import routes  # 账本根唯一权威 routes.runs_root()（延迟 import 防循环）
        return routes.runs_root()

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
        receipt = self._read_json_file(receipt_p)
        chain = self._read_json_file(chain_p)
        order = self._read_json_file(run_dir / "order.json")
        result = derive_public_result(receipt, chain, order)
        return {"runId": run_id, "found": receipt_p.is_file() or chain_p.is_file(), **result}


  # ---------- 内部 ----------

    def _stage_of(self, tid: str) -> int:
        return (self.dag.task(tid) or {}).get("stage", 0)

    def _task_ctx(self, tid: str, state: dict) -> tuple[dict, dict]:
        """主线程构造派发入参：(task 副本, ctx)。ctx 含 plan_revision/state_dir/
        attempt/backend（executor 闭包按 backend 分发路线）；另透传
        fallback_backends（task 可选字段，缺省空列表）。"""
        task = dict(self.dag.task(tid) or {"id": tid})
        ctx = {
            "plan_revision": state.get("plan_revision"),
            "state_dir": str(self.state_dir),
            "attempt": state["tasks"][tid]["attempts"],
            "backend": task.get("backend", ""),
            "fallback_backends": list(task.get("fallback_backends") or []),
  # 授权附件随派工入参透传（executor 组单后以 keyword-only
  # attachments=order.get("attachments") or [] 调 backend，见 rotation/recipes）。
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
        """把单次 executor 结果落到任务终态（串行 _run_loop 与并行 _dispatch_batch
        共用，只在主线程单 writer 调用）。submitted/verified 分离已由 _call_executor
        判定，这里只写终态 + dispatch_failed 轨迹（带 runId）+ done/failed 集合。
        串行/并行两条派发路径共用同一段终态落账（单一事实源，防逐字复制漂移）。
        失败阻塞传播时机由调用方决定（串行即时 / 并行收齐本批后统一），故不在此做。"""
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
        """失败阻塞传播（barrier fail-closed 共用）：blocked_by(failed) 的传递后继中
        仍 pending/ready 的全标 blocked。串行派发即时、并行收齐本批后、resume 补账
        failed 后三处调用，语义一致——抽此一处防漂移。failed 为空集时 blocked_by
        返回空集，本方法自然 no-op。"""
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
        """恢复语义（单趟扫描）：把 stage_no 内 failed/blocked 且全部传递依赖
        已 verified 的任务重置为 pending——attempts+1，原 error 连同当时
        attempts 存入 history 数组，error 字段清空，随后由正常 run 循环重新
        派发。blocked 的解锁条件即其全部传递依赖 verified。
        recovered：本次 resume 已重置过的任务 id 集合——每个任务至多重置一次，
        防止"重置→派发→再失败→再重置"的无限重试。由 _run_loop 迭代调用直至
        不动点（同阶段 A failed→B blocked 时，A verified 后下一轮即解锁 B）。
        no_recover：证据门控补账为 failed 的任务（回执在案），本轮 resume 不重试。"""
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
        """崩溃残留处置（**证据门控**，不盲目重置）。

        status=dispatched 的任务是"回执不明"（两次 _save 之间崩溃会永久停留
        在此状态），但盲目重置会在旧 GUI/异步派工执行者仍在跑时造成重复执行。
        对每个 dispatched 任务调 _dispatched_disposition() 逐个判定：
        - settle_done / settle_failed：chain-result 在案且含 accepted → 按
          **业务验收事实**补账（非重置），按 chain.accepted 改写终态，history 记
          resume_settle_receipt_*（why：chain.accepted 才是最终业务结论，
          receipt.accepted 仅驱动回执，不作终态依据）；
        - needs_review：仅 receipt 在案（chain 缺失）或 chain 在案但
          损坏/无 accepted → 终态不可确认且不能证明旧执行安全停止 → **不补账、
          不重置、不重派**，保持 dispatched，history 记 resume_needs_review，
          id 上浮 summary["needs_review"] 待人工核查；
        - needs_escalation：无 receipt/chain 且目录已冻结 → **不自动重置**（目录
          静止≠执行者已停，GUI 可长时间不写产物）；保持 dispatched，
          id 上浮 summary["needs_escalation"] 待人工裁决；
        - keep：无回执且目录未冻结 → 保持 dispatched（有在途执行者，不动），
          id 进返回值 in_flight，由 resume() 上浮到 summary["in_flight"]。
        任何路径（含 runs_root 未传）都不存在自动 reset（证据不可查 →
        fail-closed 待人工裁决）。
        补账为 failed 的任务本轮 resume 不再自动重试（终态=业务验收事实，不是
        重置），其后继按失败语义传播 blocked；再重试由下一次显式 resume 决定。
        summary() 保持只读，不调用本方法。
        返回 {"reset","settled","in_flight","needs_escalation","needs_review",
        "settled_failed"}。"""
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

    @staticmethod
    def _import_recovery():
        """延迟 import recovery（防循环依赖；升级语义同样不静态 import）。"""
        try:
            from . import recovery as _recovery
        except ImportError:  # 以 `python butler_lib/orchestrator.py` 直接运行时
            import recovery as _recovery  # type: ignore
        return _recovery

    @staticmethod
    def _read_json_file(p: Path):
        """只读 helper：读 JSON 文件；缺失/损坏 → None（是否"文件在案"由调用方
        用 is_file() 单独判定——损坏与缺失需要区分场景，不能混为一谈）。"""
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _dispatched_disposition(self, task: dict, state_dir: Path) -> dict:
        """对单个 dispatched 任务做证据门控判定（纯判定不改状态）。

        task：plan task 与状态记录的合并视图（含 cwd/run_id/history/status 等）；
        state_dir：状态目录（当前仅用于 detail 说明；产物目录以 task["cwd"] 为准）。
        返回 {"action","run_id","error","detail"}，action ∈：
        - "settle_done"/"settle_failed"：runs_root 已启用且 task 最近 run_id 的
          runs/<runId>/chain-result.json 在案且可解析且含 accepted 字段 → 按
          **业务验收事实**补账（accepted=True→verified；False→failed）。这是补账，
          不是重置。why：chain.accepted 才是综合业务验收（accept_order）
          +弹窗门后的**最终业务结论**；receipt.accepted 只反映 GUI 驱动执行结果——
          典型场景 GUI 成功创建文件（receipt accepted=True）但业务验收
          file_contains 判不满足（chain accepted=False），最终任务必须 failed，
          故 chain 是唯一终态补账依据，不按 receipt 补账。
        - "needs_review"：证据不足以确认终态且不能证明旧执行安全停止
          → 不补账、不重置、不重派，保持 dispatched 待人工核查（fail-closed：
          无法确认时保持 unknown，禁止自动重派）。两种触发：
          ① 仅 receipt 在案（chain-result 缺失）——runner 未必结束/最终业务验收
          结果缺失，仅驱动回执不能定终态；
          ② chain-result 在案但损坏或无 accepted 字段——最终业务结论不可读。
        - "needs_escalation"：无 receipt/chain 且产物目录已冻结 → 目录静止**不能
          单独证明执行者已停**（GUI 思考/长任务期间可长时间不写产物），fail-closed
          升级人工裁决，不自动重置。
        - "keep"：无 receipt/chain 且产物目录未冻结（≥5 分钟内有新产物）→ 有在途
          执行者，保持 dispatched，不重派（防重复执行，fail-closed）。
        无 run_id（轨迹里找不到）→ 按无 receipt/chain 处理。recovery 延迟 import。"""
        rid = self._latest_run_id(task)
        if self.runs_root is not None and rid:
  # chain-result（业务验收最终结论）先于 receipt 判定，且是
  # 唯一终态补账依据；receipt.accepted 只反映 GUI 驱动执行结果。
            chain_p = self.runs_root / str(rid) / "chain-result.json"
            receipt_p = self.runs_root / str(rid) / "receipt.json"
            if chain_p.is_file():
                chain = self._read_json_file(chain_p)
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
        frozen = self._import_recovery().directory_frozen(Path(cwd), quiet_minutes=5)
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
        """阶段内并行派发一批同阶段候选（单 writer）。

        纪律（模块 docstring 固化）：
        - 主线程先一次性把本批全部任务置 dispatched 并 _save（防崩溃后无账可查）；
        - 工作线程只跑 executor 并返回结果 dict，不触碰状态；
        - as_completed 逐个回收结果（只存内存），本批全部收齐后由主线程统一
          更新状态、做 blocked 传播并 _save 一次——失败 barrier 语义与串行一致。
        - wall_ms = 主线程 dispatched 时刻 → 回收后统一落账时刻的墙钟耗时。
        返回本批是否有失败。
        """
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
