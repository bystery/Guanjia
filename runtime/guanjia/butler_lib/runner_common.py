# -*- coding: utf-8 -*-
"""Shared runner lifecycle helpers for single-dispatch and workflow runners."""
from __future__ import annotations

import os
import traceback
import uuid
from pathlib import Path

from . import process_identity, runs_store
from .backend_runtime import redact
from .storage import now_iso, write_atomic_text, write_json




def write_runner_pid(target_dir: Path) -> None:
    """Workflow coordinator identity in its project state directory."""
    pid = os.getpid()
    meta = {"pid": pid, "startedAt": now_iso(), "createTime": process_identity.create_time(pid)}
    write_json(Path(target_dir) / "runner.pid", meta)


def prepare_run_input(order: dict, *, resume=False) -> Path:
    from . import dispatch_template
    from .fs_safety import rmtree_force

    prompt = Path(order["promptFile"])
    rendered = dispatch_template.render_dispatch_prompt(order)
    if rendered is None:
        raise ValueError(f"Unable to render prompt for {order['runId']}")
    prompt.parent.mkdir(parents=True, exist_ok=resume)
    try:
        write_atomic_text(prompt, rendered)
    except BaseException:
        rmtree_force(prompt.parent)
        raise
    return prompt.parent


def cancelled_chain(order: dict) -> dict:
    return {
        "runId": order.get("runId"),
        "requestId": order.get("requestId"),
        "backend": order.get("backend"),
        "order": order,
        "accepted": False,
        "state": "cancelled",
        "error": "E_CANCELLED_BEFORE_SEND",
        "one_line_report": "任务在派工队列等待期间被取消，未发送任何执行者。",
        "receipt": {
            "accepted": False,
            "dispatchState": "cancelled",
            "error_code": "E_CANCELLED_BEFORE_SEND",
            "error": "任务在统一派工队列等待期间被取消，未发送任何执行者",
        },
        "processCleanup": {"by": "dispatch_queue", "kind": "cancelled"},
    }


def refused_chain(order: dict, error_code, error) -> dict:
    code = error_code or "E_QUEUE_REFUSED"
    msg = error or "统一队列拒收该任务"
    return {
        "runId": order.get("runId"),
        "requestId": order.get("requestId"),
        "backend": order.get("backend"),
        "order": order,
        "accepted": False,
        "state": "refused",
        "error": code,
        "one_line_report": f"统一队列拒收该任务（{code}）：{msg}",
        "receipt": {
            "accepted": False,
            "dispatchState": "not_sent",
            "error_code": code,
            "error": msg,
        },
    }


def exception_chain(exc: BaseException) -> dict:
    return {
        "accepted": False,
        "error": "E_RUNNER_EXCEPTION",
        "one_line_report": f"runner 执行异常：{type(exc).__name__}: {redact(str(exc))}",
        "traceback": redact(traceback.format_exc()),
    }


def persist_chain_result(chain: dict, order: dict) -> bool:
    run_id = order["runId"]
    latest = runs_store.latest_attempt(run_id)
    return runs_store.settle_run(run_id, chain,
                                 attempt_id=latest["attempt_id"] if latest is not None else None)


def sync_runtime_order(order: dict, run_dir: Path, backend: str, account: str) -> str | None:
    """Resolve the execution order and update its rendered prompt."""
    from . import dispatch_template, project_rules

    order["backend"] = backend
    order["account"] = account
    cwd = Path(order.get("cwd") or ".")
    rules = project_rules.path_for(cwd, backend)
    if rules.is_file() and not rules.is_symlink():
        order["projectInstructionsFile"] = rules.name
    else:
        order.pop("projectInstructionsFile", None)
    goal = order.get("goal")
    if isinstance(goal, str) and goal.strip() and order.get("promptFile"):
        rendered = dispatch_template.render_dispatch_prompt(order)
        if rendered:
            prompt = run_dir / f"order-prompt-{uuid.uuid4().hex}.md"
            write_atomic_text(prompt, rendered)
            order["promptFile"] = str(prompt)
            runs_store.update_order(order)
            return rendered
    return None
