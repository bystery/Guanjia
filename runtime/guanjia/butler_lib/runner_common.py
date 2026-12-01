# -*- coding: utf-8 -*-
"""Shared runner lifecycle helpers for single-dispatch and workflow runners."""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path

from . import process_identity
from .dispatch_contract import LATE_RESULT_SUFFIX
from .storage import now_iso, write_json




def write_runner_pid(target_dir: Path, *, error_tag: str = "E_RUNNER_PID_WRITE_FAILED") -> None:
    try:
        meta = {"pid": os.getpid(), "startedAt": now_iso()}
        created = process_identity.create_time(os.getpid())
        if created is not None:
            meta["createTime"] = created
        write_json(Path(target_dir) / "runner.pid", meta)
    except Exception as exc:
        sys.stderr.write(f"{error_tag}: {exc!r}\n")


def claim_terminal(out_path: Path, payload: dict) -> bool:
    """Atomically claim terminal chain-result.json via os.link (first writer wins)."""
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    if not data.strip():
        raise ValueError("E_EMPTY_TERMINAL_JSON")
    raw = data.encode("utf-8")
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_bytes(raw)
        try:
            os.link(str(tmp), str(path))
        except FileExistsError:
            return False
        return True
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def commit_normal_result(out_path: Path, chain: dict) -> bool:
    if claim_terminal(out_path, chain):
        return True
    try:
        write_json(Path(str(out_path) + LATE_RESULT_SUFFIX), chain)
    except Exception:
        pass
    return False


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
        "one_line_report": f"runner 执行异常：{type(exc).__name__}: {exc}",
        "traceback": traceback.format_exc(limit=8),
    }


def persist_chain_result(chain, order: dict, runs_root: Path) -> str | None:
    run_id = str(order.get("runId") or "")
    if not run_id or not isinstance(chain, dict):
        return None
    try:
        write_json(Path(runs_root) / run_id / "chain-result.json", {**chain, "runId": run_id})
        return None
    except Exception as exc:
        return f"E_CHAIN_PERSIST_FAILED: {type(exc).__name__}: {exc}"


def sync_runtime_order(order: dict, run_dir: Path, backend: str, account: str) -> str | None:
    """Persist selected backend/account, project rules, and rendered prompt for a dispatch run."""
    from . import dispatch_template, project_rules

    order["backend"] = backend
    order["account"] = account
    cwd = Path(order.get("cwd") or ".")
    rules = project_rules.path_for(cwd, backend)
    if rules.is_file() and not rules.is_symlink():
        order["projectInstructionsFile"] = rules.name
    else:
        order.pop("projectInstructionsFile", None)
    write_json(run_dir / "order.json", order)
    write_json(
        run_dir / "selected-account.json",
        {"backend": backend, "account": account, "selectedAt": now_iso()},
    )
    goal = order.get("goal")
    if isinstance(goal, str) and goal.strip() and order.get("promptFile"):
        rendered = dispatch_template.render_dispatch_prompt(order)
        if rendered:
            Path(order["promptFile"]).write_text(rendered, encoding="utf-8")
            return rendered
    return None
