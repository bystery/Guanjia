# -*- coding: utf-8 -*-
"""Detached workflow runner integrating Orchestrator DAGs with the unified queue."""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from functools import partial

from . import db, dispatch_queue, recovery, runs_store, workflow_index

from butler_lib.driver_exec import NO_WINDOW
from butler_lib.runtime_config import data_dir, runs_root
from butler_lib.storage import STATE_FILENAME, site_lock, write_json
from butler_lib.tool_errors import ToolError
from butler_lib import orders
from butler_lib.backends import backend_name
from butler_lib.workcopy import workflow_parallelism
from butler_lib.runner_common import (
    exception_chain,
    write_runner_pid,
)

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]

SUMMARY_SCHEMA = "butler-workflow-summary/1"

class _WorkflowAlreadyRunning(Exception):
    pass


@contextlib.contextmanager
def _single_flight(state_dir):
    lock_path = Path(state_dir) / ".runner.lock"
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(site_lock(lock_path, timeout_s=0))
        except TimeoutError as exc:
            raise _WorkflowAlreadyRunning(str(lock_path)) from exc
        yield


def _new_ledger() -> dict:
    return {"lock": threading.Lock(), "results": {}}


def _chain_result_payload(chain: dict, rid: str) -> dict:
    acc = chain.get("acceptance") if isinstance(chain.get("acceptance"), dict) else {}
    arts = [a.get("path") for a in (acc.get("artifacts") or []) if isinstance(a, dict) and a.get("path")]
    ws = chain.get("workspace") if isinstance(chain.get("workspace"), dict) else {}
    changed = [str(p) for p in (ws.get("changedFiles") or []) if isinstance(p, str) and p]
    diff_file = str(ws.get("taskDiffFile") or "")
    return {"changedFiles": changed, "taskDiffFile": diff_file, "artifacts": arts, "run_id": rid,
            "reply": str(chain.get("reply") or "")}


def _upstream_result(dep: str, ctx: dict, ledger: dict):
    with ledger["lock"]:
        hit = ledger["results"].get(dep)
    if hit is not None:
        return hit
    upstream = ctx["verified_tasks"].get(dep)
    rid = upstream[1] if upstream else None
    if not rid:
        return None
    chain = runs_store.result_of(runs_store.get(rid))
    return _chain_result_payload(chain, rid) if chain is not None else None


def _handoff_text(task: dict, ctx: dict, ledger: dict) -> str:
    deps = task.get("deps") or []
    if not deps:
        return ""
    blocks = []
    for dep in deps:
        res = _upstream_result(dep, ctx, ledger)
        if res is None:
            blocks.append(f"【上游任务 {dep} 交付】\n(结果暂不可读，未交接)")
            continue
        changed = res.get("changedFiles") or []
        changed_text = "、".join(changed) if changed else "(无)"
        diff_file = (res.get("taskDiffFile") or "(无)") if changed else "(无)"
        lines = [
            f"【上游任务 {dep} 交付】",
            f"改动文件：{changed_text}",
            f"Diff 路径：{diff_file}",
        ]
        if arts := res.get("artifacts") or []:
            lines.append("产物路径：" + "、".join(arts))
        if not changed and (reply := res.get("reply")):
            # 无文件改动（只读/网页/纯调研上游）时，回复全文就是唯一交付物
            lines.append("回复全文：\n" + reply)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _task_cwd(task: dict, plan: dict, default_cwd: str | None) -> Path:
    cwd = str(task.get("cwd") or plan.get("cwd") or default_cwd or "").strip()
    if not cwd:
        raise ValueError(f"E_MISSING_CWD: task[{task.get('id')}] 无 cwd（task/plan 顶层均未提供）")
    if not os.path.isabs(cwd):
        base = str(plan.get("cwd") or default_cwd or "").strip()
        cwd = os.path.join(base, cwd) if base else cwd
    return Path(cwd).resolve()


def build_task_order(
    task: dict,
    plan: dict,
    default_cwd: str | None = None,
    extra_context: str = "",
    *,
    run_id: str | None = None,
) -> dict:
    backend = backend_name(task.get("backend"))
    if backend is None and task.get("backend"):
        raise ValueError(f"E_UNKNOWN_BACKEND: {task['backend']}")
    pinned_backend = backend_name(task.get("pinnedBackend"))
    if pinned_backend is None and task.get("pinnedBackend"):
        raise ValueError(f"E_UNKNOWN_BACKEND: {task['pinnedBackend']}")
    if override_err := orders.validate_model_override(task, backend or pinned_backend):
        raise ValueError(f"{override_err[0]}: task[{task.get('id')}] {override_err[1]}")
    if backend is None and task.get("account") is not None:
        raise ValueError(f"E_QUEUE_ACCOUNT_FORBIDDEN: task[{task.get('id')}] 队列任务不支持指定 account")
    goal = task.get("goal")
    if (not isinstance(goal, str) or not goal.strip()) and task.get("readOnly") is True:
        goal = (plan or {}).get("original_request")
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError(f"E_BAD_GOAL: task[{task.get('id')}] 任务目标必须是非空文字")
    if extra_context:
        goal = f"{goal}\n\n{extra_context}"

    input_fields = ("readOnly", "allowedPaths", "acceptance", "expectedReply", "projectContext",
                    "model", "effort", "contextWindow", "access", "account", "attachments", "reportChildren",
                    "managedSession", "expectedArtifacts")
    raw = {key: task[key] for key in input_fields if key in task}
    if raw.get("model") is not None:
        raw["explicitModel"] = True
    if raw.get("effort") is not None:
        raw["explicitEffort"] = True
    raw.update(goal=goal, taskId=task.get("id"), sessionScope=plan.get("sessionScope"),
               ownerSessionId=plan.get("ownerSessionId"))
    for key in ("attachments", "projectContext"):
        if raw.get(key) is None:
            raw[key] = plan.get(key)
    expected = raw.get("expectedArtifacts")
    if isinstance(expected, list):
        raw["expectedArtifacts"] = [{"path": item} if isinstance(item, str) else item for item in expected]
    raw["managedSession"] = orders.managed_session(raw, backend or pinned_backend)
    scope = raw.get("sessionScope") or ""
    if raw["managedSession"] and scope.startswith("owner:"):
        raw["ownerSessionId"] = scope.removeprefix("owner:")
    return orders.build_and_validate_order(raw, _task_cwd(task, plan, default_cwd), backend=backend,
                                           pinned_backend=pinned_backend, mode="default_auto",
                                           run_id=run_id, tag="workflow")

def _chain_to_task_result(chain, order: dict) -> dict:
    run_id = str(order.get("runId") or "")
    if not isinstance(chain, dict):
        return {"submitted": False, "verified": False, "artifacts": [], "error": f"E_BAD_CHAIN: {chain!r}", "run_id": run_id}
    acc = chain.get("acceptance") if isinstance(chain.get("acceptance"), dict) else {}
    arts = [a.get("path") for a in (acc.get("artifacts") or []) if isinstance(a, dict) and a.get("path")]
    submitted = bool(acc.get("submitted", chain.get("accepted")))
    verified = bool(chain.get("accepted"))
    result = {"submitted": submitted, "verified": verified, "artifacts": arts, "run_id": run_id}
    if not verified:
        result["error"] = str(chain.get("error") or chain.get("one_line_report") or "not accepted")
        result["cancelled"] = (chain.get("receipt") or {}).get("dispatchState") == "cancelled"
    return result


def _prepare_task(task: dict, ctx: dict, plan: dict, ledger: dict) -> None:
    from . import managed_cli
    from .runner_common import refused_chain

    run_id = ctx["run_id"]
    row = runs_store.get(run_id)
    if row is not None:
        if row["task_id"] != task["id"]:
            raise ValueError(f"E_WORKFLOW_RUN_ID_MISMATCH: {run_id} / {task['id']}")
        return
    handoff = _handoff_text(task, ctx, ledger)
    try:
        order = build_task_order(task, plan, plan.get("cwd"), extra_context=handoff, run_id=run_id)
    except ToolError as exc:
        raise ValueError(f"{exc.code}: {exc.detail}") from exc
    root = runs_root()
    queued = order.get("backend") is None
    admission = dispatch_queue.capture_admission() if queued else None
    with db.transaction() as conn:
        # A stop may settle the task before this admission transaction wins.
        if (runs_store.get(run_id, conn=conn) is not None
                or workflow_index.cancelled_before_start(conn, run_id)):
            return
        if order.get("managedSession"):
            managed_cli.reserve(conn, root, order)
        runs_store.insert_run(conn, root, order)
        if admission is not None:
            override_model = order.get("model") if order.get("explicitModel") else None
            verdict = dispatch_queue.admit_in_transaction(
                conn, admission, run_id, pinned_backend=order.get("pinnedBackend"),
                pinned_account=order.get("pinnedAccount"),
                model_override=override_model,
            )
            if not verdict["accepted"]:
                runs_store.finish(conn, run_id, refused_chain(order, verdict["error_code"], verdict["error"]))


def _execute_task(task: dict, ctx: dict, ledger: dict) -> dict:
    run_id = ctx["run_id"]
    with db.connect() as conn:
        row = runs_store.get(run_id, conn=conn)
        if row is None and workflow_index.cancelled_before_start(conn, run_id):
            return {"submitted": False, "verified": False, "cancelled": True,
                    "run_id": run_id, "error": workflow_index.CANCELLED_BEFORE_START}
        if row is None or row["task_id"] != task["id"]:
            raise RuntimeError(f"E_WORKFLOW_RUN_NOT_DURABLE: {task['id']} / {run_id}")
    from .runner_common import prepare_run_dir

    order = runs_store.order_of(row)
    chain = runs_store.result_of(row)
    if chain is not None:
        return _chain_to_task_result(chain, order)
    root = Path(row["run_root"])
    prepare_run_dir(order, resume=True)
    chain = _run_worker_subprocess(run_id, root)
    result = _chain_to_task_result(chain, order)
    if result.get("verified"):
        payload = _chain_result_payload(chain, run_id)
        with ledger["lock"]:
            ledger["results"][str(task.get("id"))] = payload
    return result


def _worker_env(root: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["GUANJIA_HOOK_ROLE"] = "worker"
    env["PYTHONUTF8"] = "1"
    env["GUANJIA_RUNS_ROOT"] = str(root)
    env["GUANJIA_DATA_DIR"] = str(data_dir())
    pkg = str(_PACKAGE_ROOT)
    existing = env.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    if pkg not in parts:
        env["PYTHONPATH"] = os.pathsep.join([pkg, *parts])
    return env


def _run_worker_subprocess(run_id: str, root: Path) -> dict:
    log_path = root / run_id / "dispatch-runner.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-X", "utf8", "-m", "butler_lib.dispatch_worker", run_id]
    with log_path.open("ab") as log_fh:
        proc = subprocess.Popen(
            cmd,
            cwd=str(_PACKAGE_ROOT),
            env=_worker_env(root),
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            creationflags=NO_WINDOW,
        )
    proc.wait()
    chain = runs_store.result_of(runs_store.get(run_id))
    if chain is None:
        recovery.settle_runs(root, run_ids=[run_id])
        chain = runs_store.result_of(runs_store.get(run_id))
    if chain is None:
        return {
            "accepted": False,
            "error": f"E_DISPATCH_WORKER_EXIT_{proc.returncode}",
            "one_line_report": f"派工子进程异常退出（exit={proc.returncode}），未写终态回执",
        }
    return chain


def write_summary(out_path, summary: dict) -> None:
    write_json(Path(out_path), summary)


def _summary_base(plan: dict, state_dir, mode: str = "run") -> dict:
    return {
        "schema": SUMMARY_SCHEMA,
        "original_request": (plan or {}).get("original_request", ""),
        "plan_revision": (plan or {}).get("plan_revision", 1),
        "stateDir": str(state_dir),
        "mode": mode,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        "runner": "butler_lib.workflow_runner",
    }


def _finalize_summary(summary: dict, result: dict, orch) -> dict:
    from butler_lib.orchestrator import summary_status

    incomplete = sorted(
        set(result.get("failed") or [])
        | set(result.get("blocked") or [])
        | set(result.get("not_started") or [])
        | set(result.get("cancelled") or [])
    )
    if incomplete:
        summary["incomplete"] = incomplete
    if orch is not None:
        state = orch._load()
        if state is not None:
            delivery = {}
            for task_id, task in state["tasks"].items():
                rid = task.get("run_id")
                chain = runs_store.result_of(runs_store.get(rid)) if rid else None
                if chain and chain.get("workspace"):
                    delivery[task_id] = {"runId": rid, **chain["workspace"]}
            summary["final_delivery"] = delivery
    summary["status"] = summary_status(summary)
    return summary


def _execute_orchestrator(plan: dict, state_dir: Path, *, mode: str, summary_path=None) -> dict:
    from butler_lib.orchestrator import Orchestrator

    summary = _summary_base(plan, state_dir, mode=mode)
    ledger = _new_ledger()
    try:
        with _single_flight(state_dir):
            orch = None
            try:
                write_runner_pid(state_dir)
                workers = workflow_parallelism(plan)
                orch = Orchestrator(
                    plan,
                    state_dir,
                    executor=partial(_execute_task, ledger=ledger),
                    prepare=partial(_prepare_task, plan=plan, ledger=ledger),
                    max_parallel=workers,
                    runs_root=runs_root(),
                )
                fn = orch.resume if mode == "resume" else orch.run
                result = fn(parallel=workers > 1)
            except Exception as exc:
                result = {
                    "error": "E_WORKFLOW_EXCEPTION",
                    "detail": f"{type(exc).__name__}: {exc}",
                    "traceback": exception_chain(exc)["traceback"],
                }
            summary.update(result)
            _finalize_summary(summary, result, orch)
            summary["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
            if summary_path:
                write_summary(summary_path, summary)
    except _WorkflowAlreadyRunning:
        label = "续跑" if mode == "resume" else "执行"
        summary.update(
            status="failed",
            error="E_WORKFLOW_ALREADY_RUNNING",
            detail=f"同一 stateDir 已有工作流 runner 在途，拒绝并发重复{label}；请等待当前运行结束后重试。",
        )
        sys.stderr.write(summary["detail"] + "\n")
    return summary


def run_workflow(plan: dict, state_dir, summary_path=None) -> dict:
    return _execute_orchestrator(plan, Path(state_dir), mode="run", summary_path=summary_path)


def run_resume(state_dir, summary_path=None) -> dict:
    state_dir = Path(state_dir)
    try:
        state = json.loads((state_dir / STATE_FILENAME).read_text(encoding="utf-8"))
        plan = state.get("plan") if isinstance(state, dict) else None
        if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list) or not isinstance(state.get("tasks"), dict):
            raise ValueError("orchestrator-state.json 需要 plan、plan.tasks 与任务状态")
    except (ValueError, FileNotFoundError) as exc:
        summary = _summary_base({}, state_dir, mode="resume")
        summary.update({"status": "failed", "error": "E_BAD_PLAN", "detail": f"{type(exc).__name__}: {exc}"})
        if summary_path:
            write_summary(summary_path, summary)
        return summary
    return _execute_orchestrator(plan, state_dir, mode="resume", summary_path=summary_path)


def main(argv: list) -> int:
    if argv and argv[0] == "--resume":
        if len(argv) != 3:
            sys.stderr.write("usage: python -m butler_lib.workflow_runner --resume <state_dir> <summary输出路径>\n")
            return 2
        summary = run_resume(Path(argv[1]), Path(argv[2]))
        return 0 if summary.get("status") == "completed" and not summary.get("error") else 1
    if len(argv) != 3:
        sys.stderr.write("usage: python -m butler_lib.workflow_runner <plan.json> <state_dir> <summary输出路径>\n")
        return 2
    plan_path, state_dir, out_path = Path(argv[0]), Path(argv[1]), Path(argv[2])
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list):
            raise ValueError("plan.json 顶层须为含 tasks 数组的 JSON object")
    except (ValueError, FileNotFoundError) as exc:
        write_summary(
            out_path,
            {
                "schema": SUMMARY_SCHEMA,
                "status": "failed",
                "error": "E_BAD_PLAN",
                "detail": f"{type(exc).__name__}: {exc}",
                "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            },
        )
        return 1
    summary = run_workflow(plan, state_dir, out_path)
    return 0 if summary.get("status") == "completed" and not summary.get("error") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
