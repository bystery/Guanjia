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
import uuid
from pathlib import Path

from . import db, dispatch_queue, recovery, runs_store

from butler_lib.backend_runtime import NO_WINDOW
from butler_lib.runtime_config import data_dir, runs_root
from butler_lib.storage import file_lock, site_lock, write_json
from butler_lib import orders
from butler_lib.backends import backend_name
from butler_lib.workcopy import workflow_parallelism
from butler_lib.runner_common import (
    cancelled_chain,
    exception_chain,
    prepare_run_input,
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


def _norm_outputs_to_expected(outputs) -> list:
    return [o if isinstance(o, dict) else {"path": str(o)} for o in (outputs or [])]


def _new_ledger() -> dict:
    return {"lock": threading.Lock(), "results": {}}


def _chain_result_payload(chain: dict, rid: str) -> dict:
    acc = chain.get("acceptance") if isinstance(chain.get("acceptance"), dict) else {}
    arts = [a.get("path") for a in (acc.get("artifacts") or []) if isinstance(a, dict) and a.get("path")]
    return {"reply": chain.get("reply") or "", "artifacts": arts, "run_id": rid}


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
            blocks.append(f"== 上游任务 {dep} ==\n(结果暂不可读，未交接)")
            continue
        lines = [
            f"== 上游任务 {dep}（runId={res.get('run_id') or ''}）==",
            "[回复全文]",
            res.get("reply") or "(无文字回复)",
            "[产物路径]",
        ]
        arts = res.get("artifacts") or []
        lines.extend([f"- {p}" for p in arts] if arts else ["(无产物)"])
        blocks.append("\n".join(lines))
    return "【上游任务完整交接（工作流自动传递，请在其基础上继续，勿重复已完成工作）】\n" + "\n".join(blocks)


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
    from butler_lib import project_rules

    backend = backend_name(task.get("backend"))
    if backend is None and task.get("backend"):
        raise ValueError(f"E_UNKNOWN_BACKEND: {task.get('backend')}")
    goal = str(task.get("goal") or "")
    if extra_context:
        goal = goal + "\n\n" + extra_context
    cwd = _task_cwd(task, plan, default_cwd)

    order = orders.build_order(
        backend, goal, cwd, nl=goal, tag="workflow",
        mode="default_auto", include_none_backend=backend is None, run_id=run_id,
    )
    order["requestId"] = "req-mcpwf-" + uuid.uuid4().hex[:8]
    order["goal"] = goal
    order["taskId"] = task.get("id")
    order["readOnly"] = task.get("readOnly", False)
    if task.get("pinnedBackend"):
        pinned = backend_name(task.get("pinnedBackend"))
        if pinned is None:
            raise ValueError(f"E_UNKNOWN_BACKEND: {task.get('pinnedBackend')}")
        order["pinnedBackend"] = pinned
    if plan.get("sessionScope"):
        order["sessionScope"] = plan["sessionScope"]
    if plan.get("ownerSessionId"):
        order["ownerSessionId"] = plan["ownerSessionId"]
    allowed_paths = [str(x) for x in (task.get("allowedPaths") or [])]
    if allowed_paths:
        order["allowedPaths"] = allowed_paths

    expected = task.get("expectedArtifacts")
    if expected is None:
        expected = _norm_outputs_to_expected(task.get("outputs"))
    expected = [e if isinstance(e, dict) else {"path": str(e)} for e in (expected or [])]
    order["expectedArtifacts"] = list(expected)
    art_paths = [str(e.get("path")) for e in expected if isinstance(e, dict) and e.get("path")]
    order["artifacts"] = art_paths if art_paths else list(task.get("artifacts") or [])

    if orders.has_model_settings(task):
        raise ValueError(f"{orders.PANEL_MODEL_SETTINGS_CODE}: task[{task.get('id')}] {orders.PANEL_MODEL_SETTINGS_DETAIL}")
    if backend is None and task.get("account") is not None:
        raise ValueError(f"E_QUEUE_ACCOUNT_FORBIDDEN: task[{task.get('id')}] 队列任务不支持指定 account")

    order_keys = ("acceptance", "expectedReply", "projectContext", "contextWindow", "access")
    if backend is not None:
        order_keys += ("account",)
    for key in order_keys:
        if task.get(key) is not None:
            order[key] = task[key]

    attachments = task.get("attachments")
    if attachments is None:
        attachments = plan.get("attachments")
    if attachments:
        if not isinstance(attachments, list) or not all(
            isinstance(a, str) and a.strip() and os.path.isabs(a) for a in attachments
        ):
            raise ValueError("E_BAD_ATTACHMENTS: attachments 必须是已授权材料的绝对路径字符串数组")
        order["attachments"] = list(attachments)
    if order.get("projectContext") is None and plan.get("projectContext"):
        order["projectContext"] = plan["projectContext"]
    if backend is not None:
        rules = project_rules.path_for(Path(cwd), backend)
        if rules.is_file() and rules.resolve().is_relative_to(Path(cwd)):
            order["projectInstructionsFile"] = rules.name
    if task.get("reportChildren") is True:
        order["reportChildren"] = True
    if task.get("managedSession") or order.get("expectedReply") is not None:
        scope = plan.get("sessionScope") or ""
        owner = scope.removeprefix("owner:") if scope.startswith("owner:") else None
        order["managedSession"] = True
        if owner:
            order["ownerSessionId"] = owner

    valid, errors = orders.validate_order_contract(order)
    if not valid:
        raise ValueError(errors[0]["code"])
    return order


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


def _mark_task_queue_state(state_dir, task_id: str, run_id: str, position) -> None:
    path = Path(state_dir) / "orchestrator-state.json"
    try:
        with file_lock(path.with_suffix(".queue-wait.lock")):
            state = json.loads(path.read_text(encoding="utf-8"))
            row = (state.get("tasks") or {}).get(task_id) if isinstance(state, dict) and isinstance(state.get("tasks"), dict) else None
            if not isinstance(row, dict) or row.get("run_id") != run_id or row["status"] != "dispatched":
                return
            if position is None:
                row.pop("queueWait", None)
            else:
                row["queueWait"] = {
                    "state": "queued",
                    "position": int(position),
                    "runId": run_id,
                    "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
                }
            write_json(path, state)
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"E_WORKFLOW_QUEUE_MARK_FAILED: {type(exc).__name__}: {exc}\n")


def _execute_task(task: dict, ctx: dict, plan: dict, default_cwd, ledger: dict, *,
                  queued: bool) -> dict:
    from . import managed_cli, orchestrator
    from .fs_safety import rmtree_force

    handoff = _handoff_text(task, ctx, ledger)
    try:
        order = build_task_order(task, plan, default_cwd, extra_context=handoff, run_id=ctx["run_id"])
    except (OSError, ValueError) as exc:
        raise ValueError(f"E_ORDER_BUILD_FAILED: {exc}") from exc
    run_id = order["runId"]
    state_dir = Path(ctx["state_dir"])
    if orchestrator.cancel_path(state_dir, run_id).is_file():
        return _chain_to_task_result(cancelled_chain(order), order)
    root = runs_root()
    admission = dispatch_queue.capture_admission() if queued else None
    directory = prepare_run_input(order)
    try:
        with db.transaction() as conn:
            if order.get("managedSession"):
                managed_cli.reserve(conn, root, order)
            runs_store.insert_run(conn, root, order)
            if admission is not None:
                verdict = dispatch_queue.admit_in_transaction(
                    conn, admission, run_id, pinned_backend=order.get("pinnedBackend"))
                if not verdict["accepted"]:
                    from .runner_common import refused_chain
                    chain = refused_chain(order, verdict["error_code"], verdict["error"])
                    runs_store.finish(conn, run_id, chain)
                    return _chain_to_task_result(chain, order)
    except BaseException:
        rmtree_force(directory)
        raise

    if orchestrator.cancel_path(state_dir, run_id).is_file():
        from . import queue_store

        with db.transaction() as conn:
            queue_store.remove_pending(conn, run_id)
            runs_store.request_cancel(conn, run_id)
            chain = cancelled_chain(order)
            runs_store.finish(conn, run_id, chain)
        return _chain_to_task_result(chain, order)

    def mark(position) -> None:
        _mark_task_queue_state(state_dir, str(task.get("id")), run_id, position)

    chain = _run_worker_subprocess(run_id, root, queued=queued, mark=mark)
    result = _chain_to_task_result(chain, order)
    if result.get("verified"):
        payload = _chain_result_payload(chain, run_id)
        with ledger["lock"]:
            ledger["results"][str(task.get("id"))] = payload
    return result


def _worker_env(root: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("GUANJIA_HOOK_ROLE", "worker")
    env["GUANJIA_RUNS_ROOT"] = str(root)
    env["GUANJIA_DATA_DIR"] = str(data_dir())
    pkg = str(_PACKAGE_ROOT)
    existing = env.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p] if existing else []
    if pkg not in parts:
        env["PYTHONPATH"] = os.pathsep.join([pkg, *parts])
    return env


def _run_worker_subprocess(run_id: str, root: Path, *, queued: bool, mark) -> dict:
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
    last_pos: object = None
    try:
        while proc.poll() is None:
            if queued:
                row = runs_store.get(run_id)
                if row is not None and row["state"] == "queued":
                    progress = runs_store.decode(row["progress_json"]) or {}
                    pos = progress.get("queuePosition")
                    if pos != last_pos:
                        mark(pos)
                        last_pos = pos
                elif last_pos is not None:
                    mark(None)
                    last_pos = None
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                continue
    finally:
        if queued:
            mark(None)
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


def make_workflow_executor(plan: dict, default_cwd: str | None = None, ledger: dict | None = None):

    if ledger is None:
        ledger = _new_ledger()

    def executor(task: dict, ctx: dict) -> dict:
        backend = task.get("backend") or ctx.get("backend")
        if backend and backend_name(backend) is None:
            return {"submitted": False, "verified": False, "artifacts": [], "error": f"E_UNKNOWN_BACKEND: {backend}"}
        return _execute_task(task, ctx, plan, default_cwd, ledger, queued=not backend)

    return executor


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
                    executor=make_workflow_executor(plan, plan.get("cwd"), ledger),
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
            error="E_WORKFLOW_ALREADY_RUNNING",
            detail=f"同一 stateDir 已有工作流 runner 在途，拒绝并发重复{label}；请等待当前运行结束后重试。",
        )
        sys.stderr.write(summary["detail"] + "\n")
    return summary


def run_workflow(plan: dict, state_dir, summary_path=None) -> dict:
    return _execute_orchestrator(plan, Path(state_dir), mode="run", summary_path=summary_path)


def _legacy_handoffs(state_dir: Path, tasks: dict) -> list[str]:
    if not any(row["status"] not in ("verified", "cancelled") for row in tasks.values()):
        return []
    legacy_root = state_dir.resolve() / "workcopies"
    paths = []
    for task_id, task in tasks.items():
        if task["status"] != "verified":
            continue
        copy = legacy_root / task_id
        if copy.parent != legacy_root:
            raise ValueError(f"E_BAD_TASK_ID: {task_id!r}")
        rid = task.get("run_id")
        row = runs_store.get(rid) if rid else None
        if copy.is_dir() or row is not None and Path(row["cwd"]) == copy:
            paths.append(str(copy))
    return paths


def run_resume(state_dir, summary_path=None) -> dict:
    state_dir = Path(state_dir)
    try:
        state_path = state_dir / "orchestrator-state.json"
        with file_lock(state_path.with_suffix(".queue-wait.lock")):
            state = json.loads(state_path.read_text(encoding="utf-8"))
        plan = state.get("plan") if isinstance(state, dict) else None
        if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list) or not isinstance(state.get("tasks"), dict):
            raise ValueError("orchestrator-state.json 需要 plan、plan.tasks 与任务状态")
        legacy = _legacy_handoffs(state_dir, state["tasks"])
    except (ValueError, FileNotFoundError) as exc:
        summary = _summary_base({}, state_dir, mode="resume")
        summary.update({"error": "E_BAD_PLAN", "detail": f"{type(exc).__name__}: {exc}"})
        if summary_path:
            write_summary(summary_path, summary)
        return summary
    if legacy:
        summary = _summary_base(plan, state_dir, mode="resume")
        summary.update(error="E_WORKFLOW_LEGACY_WORKCOPIES",
                       detail="旧版工作副本缺少可验证的集成基线。请先核对并整合旧副本中的交付，再为剩余任务提交工作流。",
                       legacyWorkcopies=legacy)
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
        return 0 if not summary.get("error") else 1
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
                "error": "E_BAD_PLAN",
                "detail": f"{type(exc).__name__}: {exc}",
                "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            },
        )
        return 1
    summary = run_workflow(plan, state_dir, out_path)
    return 0 if not summary.get("error") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
