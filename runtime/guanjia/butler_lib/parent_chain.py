# -*- coding: utf-8 -*-
"""butler_lib.parent_chain — 子 run 归属校验与 children 状态汇总。"""
from __future__ import annotations

import re
from pathlib import Path

from . import dispatch_contract, runs_store, session_access

RUN_ID_RE = re.compile(r"w-butler-[a-f0-9]{32}")
CHILD_REPORTS_DIR = ".guanjia"
CHILD_REPORTS_NAME = "child-reports.jsonl"


def child_reports_path(cwd, run_id=None) -> str:
    """项目内约定的子任务回执文件路径（与 dispatch_template 注入文案保持一致）。"""
    if run_id is not None:
        if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
            raise ValueError("E_BAD_PARENT_RUN_ID")
        return str(Path(cwd).resolve() / CHILD_REPORTS_DIR / "children" / (run_id + ".jsonl"))
    return str(Path(cwd).resolve() / CHILD_REPORTS_DIR / CHILD_REPORTS_NAME)


def read_order(root, run_id, *, conn=None) -> dict:
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError("E_BAD_PARENT_RUN_ID")
    row = runs_store.get(run_id, conn=conn)
    if row is None:
        raise ValueError("E_PARENT_RUN_NOT_FOUND")
    return runs_store.order_of(row)


def validate_parent(root, parent_run_id, order: dict, *, conn=None) -> dict:
    """Validate project and scope before linking a child."""
    parent = read_order(root, parent_run_id, conn=conn)
    if Path(parent.get("cwd") or ".").resolve() != Path(order.get("cwd") or ".").resolve():
        raise ValueError("E_PARENT_CWD_MISMATCH")
    try:
        same_owner = session_access.recorded_scope(parent) == session_access.recorded_scope(order)
    except ValueError:
        same_owner = False
    if not same_owner:
        raise ValueError("E_PARENT_OWNER_MISMATCH")
    return parent


def terminal_state(receipt: dict, chain: dict | None = None) -> str:
    """消费 orchestrator.derive_public_result 派生子 run 终态。"""
    if isinstance(chain, dict) and chain.get("accepted") is True:
        return dispatch_contract.COMPLETED
    from .orchestrator import derive_public_result
    result = derive_public_result(receipt, chain)
    if result["accepted"]:
        return dispatch_contract.COMPLETED
    state = result["facts"]["execution"]["status"]
    return state if state in (dispatch_contract.NOT_SENT, dispatch_contract.CANCELLED,
                              dispatch_contract.COMPLETED) else dispatch_contract.UNKNOWN


def _child_entry(row) -> dict:
    chain = runs_store.result_of(row) or {}
    receipt = chain.get("receipt") or {}
    acceptance = chain.get("acceptance") or {}
    artifacts = [{"path": item["path"]} for item in acceptance.get("artifacts", [])
                 if isinstance(item, dict) and item.get("path")]
    return {"runId": row["run_id"], "state": terminal_state(receipt, chain),
            "accepted": bool(row["accepted"]), "backend": row["backend"], "artifacts": artifacts}


def _linked_child_orders(root, parent: dict) -> dict:
    scope = session_access.recorded_scope(parent)
    children = {}
    for row in runs_store.children(parent["runId"]):
        order = runs_store.order_of(row)
        if session_access.owns(order, scope):
            children[row["run_id"]] = order
    return children


def children_summary(root, parent_run_id) -> dict:
    parent = read_order(root, parent_run_id)
    allowed = _linked_child_orders(root, parent)
    children = [_child_entry(row) for row in runs_store.children(parent_run_id) if row["run_id"] in allowed]
    parent_state = _child_entry(runs_store.get(parent_run_id))["state"]
    return {"parentRunId": parent_run_id, "parentState": parent_state,
            "children": children, "total": len(children),
            "childrenIncomplete": parent_state == dispatch_contract.COMPLETED
            and any(child["state"] != dispatch_contract.COMPLETED for child in children)}
