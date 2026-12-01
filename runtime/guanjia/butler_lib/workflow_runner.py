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
from butler_lib.storage import write_json
from butler_lib import orders
from butler_lib.backends import backend_name
from butler_lib import workcopy
from butler_lib.runner_common import (
    exception_chain,
    write_runner_pid,
)

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]

SUMMARY_SCHEMA = "butler-workflow-summary/1"

# Re-export workcopy isolation primitives for callers & tests.
_isolation_groups = workcopy.isolation_groups
isolation_map = workcopy.isolation_map
workflow_parallelism = workcopy.workflow_parallelism
workflow_dependency_warnings = workcopy.workflow_dependency_warnings
_wc_ignore = workcopy.wc_ignore


class _WorkflowAlreadyRunning(Exception):
    pass


@contextlib.contextmanager
def _single_flight(state_dir):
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


def _norm_outputs_to_expected(outputs) -> list:
    return [o if isinstance(o, dict) else {"path": str(o)} for o in (outputs or [])]


def _new_ledger() -> dict:
    return {"lock": threading.Lock(), "results": {}, "completed_at": {}}


def _chain_result_payload(chain: dict, rid: str) -> dict:
    acc = chain.get("acceptance") if isinstance(chain.get("acceptance"), dict) else {}
    arts = [a.get("path") for a in (acc.get("artifacts") or []) if isinstance(a, dict) and a.get("path")]
    return {"reply": chain.get("reply") or "", "artifacts": arts, "run_id": rid}


def _upstream_result(dep: str, ctx: dict, ledger: dict):
    with ledger["lock"]:
        hit = ledger["results"].get(dep)
    if hit is not None:
        return hit
    state_dir = ctx.get("state_dir")
    if state_dir is None:
        return None
    try:
        state = json.loads((Path(state_dir) / "orchestrator-state.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    rid = (state.get("tasks", {}).get(dep) or {}).get("run_id")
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


def build_task_order(
    task: dict,
    plan: dict,
    default_cwd: str | None = None,
    extra_context: str = "",
) -> dict:
    from butler_lib import dispatch_template, project_rules
    from butler_lib.backends import get_backend

    backend = backend_name(task.get("backend"))
    if backend is None and task.get("backend"):
        raise ValueError(f"E_UNKNOWN_BACKEND: {task.get('backend')}")
    goal = str(task.get("goal") or "")
    if extra_context:
        goal = goal + "\n\n" + extra_context
    cwd = str(task.get("cwd") or plan.get("cwd") or default_cwd or "").strip()
    if not cwd:
        raise ValueError(f"E_MISSING_CWD: task[{task.get('id')}] 无 cwd（task/plan 顶层均未提供）")
    if not os.path.isabs(cwd):
        base = str(plan.get("cwd") or default_cwd or "").strip()
        cwd = os.path.join(base, cwd) if base else cwd
    cwd = str(Path(cwd).resolve())

    order = (
        orders.build_order(backend, goal, Path(cwd), nl=goal, tag="workflow")
        if backend is not None
        else orders.build_order(None, goal, Path(cwd), nl=goal, tag="workflow", mode="default_auto", include_none_backend=True)
    )
    order["requestId"] = "req-mcpwf-" + uuid.uuid4().hex[:8]
    order["goal"] = goal
    order["taskId"] = task.get("id")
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
        order.update(managedSession=True, ownerSessionId=owner)

    valid, errors = orders.validate_order_contract(order)
    if not valid:
        raise ValueError(errors[0]["code"])
    rendered = dispatch_template.render_dispatch_prompt(order)
    prompt = Path(order["promptFile"])
    prompt.parent.mkdir(parents=True, exist_ok=False)
    if rendered:
        prompt.write_text(rendered, encoding="utf-8")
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
    return result


def _mark_task_queue_state(state_dir, task_id: str, run_id: str, position) -> None:
    path = Path(state_dir) / "orchestrator-state.json"
    try:
        from butler_lib.storage import file_lock, write_json

        with file_lock(path.with_suffix(".queue-wait.lock")):
            state = json.loads(path.read_text(encoding="utf-8"))
            row = (state.get("tasks") or {}).get(task_id) if isinstance(state, dict) and isinstance(state.get("tasks"), dict) else None
            if not isinstance(row, dict):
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


def _execute_task(task: dict, ctx: dict, plan: dict, default_cwd, ledger: dict, *, queued: bool) -> dict:
    from . import managed_cli

    handoff = _handoff_text(task, ctx, ledger)
    try:
        order = build_task_order(task, plan, default_cwd, extra_context=handoff)
    except (OSError, ValueError) as exc:
        return {"submitted": False, "verified": False, "artifacts": [],
                "error": f"E_ORDER_BUILD_FAILED: {type(exc).__name__}: {exc}"}
    run_id = order["runId"]
    root = runs_root()
    try:
        with db.transaction() as conn:
            if order.get("managedSession"):
                managed_cli.reserve(conn, root, order)
            runs_store.insert_run(conn, root, order)
            if queued:
                verdict = dispatch_queue.admit_in_transaction(conn, run_id, pinned_backend=order.get("pinnedBackend"))
                if not verdict["accepted"]:
                    from .runner_common import refused_chain
                    chain = refused_chain(order, verdict["error_code"], verdict["error"])
                    runs_store.finish(conn, run_id, chain)
                    return _chain_to_task_result(chain, order)
    except Exception:
        import shutil
        shutil.rmtree(root / run_id, ignore_errors=True)
        raise

    state_dir = ctx.get("state_dir")

    def mark(position) -> None:
        if state_dir:
            _mark_task_queue_state(state_dir, str(task.get("id")), run_id, position)

    chain = _run_worker_subprocess(run_id, root, queued=queued, mark=mark)
    result = _chain_to_task_result(chain, order)
    if result.get("verified"):
        payload = _chain_result_payload(chain, run_id)
        with ledger["lock"]:
            ledger["results"][str(task.get("id"))] = payload
            ledger["completed_at"][str(task.get("id"))] = time.time()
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
    iso_map = isolation_map(plan)

    def executor(task: dict, ctx: dict) -> dict:
        backend = task.get("backend") or ctx.get("backend")
        if backend and backend_name(backend) is None:
            return {"submitted": False, "verified": False, "artifacts": [], "error": f"E_UNKNOWN_BACKEND: {backend}"}
        try:
            workcopy.ensure_work_copy(task, ctx, iso_map, plan, ledger)
        except (OSError, ValueError) as exc:
            return {"submitted": False, "verified": False, "artifacts": [], "error": f"E_BAD_PLAN: {exc}"}
        return _execute_task(task, ctx, plan, default_cwd, ledger, queued=not backend)

    return executor


def write_summary(out_path, summary: dict) -> None:
    from butler_lib.storage import write_json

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


def _finalize_summary(summary: dict, result: dict, orch, state_dir, ledger: dict) -> dict:
    incomplete = sorted(
        set(result.get("failed") or [])
        | set(result.get("blocked") or [])
        | set(result.get("not_started") or [])
    )
    if incomplete:
        summary["incomplete"] = incomplete
    if orch is not None:
        wc_root = Path(state_dir) / "workcopies"
        paths = [str(p.resolve()) for p in sorted(wc_root.iterdir()) if p.is_dir()] if wc_root.is_dir() else []
        delivered_candidates: list[str] = []
        if not incomplete:
            with ledger["lock"]:
                entries = list((ledger.get("results") or {}).values())
            wc_resolved = wc_root.resolve()
            for item in entries:
                for raw_path in (item.get("artifacts") or []):
                    try:
                        resolved = Path(raw_path).resolve()
                    except OSError:
                        continue
                    if resolved.is_file() and not resolved.is_relative_to(wc_resolved):
                        delivered_candidates.append(str(resolved))
        delivered_candidates = list(dict.fromkeys(delivered_candidates))
        summary["final_delivery"] = {
            "mode": "executor_managed",
            "applied": bool(delivered_candidates),
            "delivered_path": delivered_candidates[0] if delivered_candidates else None,
            "selected_from": delivered_candidates,
            "verification": {},
            "notes": ["插件未自动合并、测试或应用产物；需要时由主代理或执行者按任务完成。"],
        }
        summary["work_copies"] = {"created": ledger.get("created") or [], "paths": paths, "cleaned": False}
    return summary


def _execute_orchestrator(plan: dict, state_dir: Path, *, mode: str, summary_path=None) -> dict:
    from butler_lib.orchestrator import Orchestrator

    orch = None
    ledger = _new_ledger()
    try:
        with _single_flight(state_dir):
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
            result = fn(parallel=True) if workers > 1 else fn()
    except _WorkflowAlreadyRunning:
        label = "续跑" if mode == "resume" else "执行"
        result = {
            "error": "E_WORKFLOW_ALREADY_RUNNING",
            "detail": f"同一 stateDir 已有工作流 runner 在途，拒绝并发重复{label}；请等待当前运行结束后重试。",
        }
    except Exception as exc:
        result = {
            "error": "E_WORKFLOW_EXCEPTION",
            "detail": f"{type(exc).__name__}: {exc}",
            "traceback": exception_chain(exc)["traceback"],
        }
    if not isinstance(result, dict):
        result = {"error": "E_BAD_SUMMARY", "raw": repr(result)}
    summary = _summary_base(plan, state_dir, mode=mode)
    summary.update(result)
    _finalize_summary(summary, result, orch, state_dir, ledger)
    if summary_path:
        write_summary(summary_path, summary)
    return summary


def run_workflow(plan: dict, state_dir, summary_path=None) -> dict:
    return _execute_orchestrator(plan, Path(state_dir), mode="run", summary_path=summary_path)


def run_resume(state_dir, summary_path=None) -> dict:
    state_dir = Path(state_dir)
    try:
        state = json.loads((state_dir / "orchestrator-state.json").read_text(encoding="utf-8"))
        plan = state.get("plan")
        if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list):
            raise ValueError("orchestrator-state.json 缺 plan 或 plan.tasks 非数组")
    except Exception as exc:
        summary = _summary_base({}, state_dir, mode="resume")
        summary.update({"error": "E_BAD_PLAN", "detail": f"{type(exc).__name__}: {exc}"})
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
    except Exception as exc:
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
