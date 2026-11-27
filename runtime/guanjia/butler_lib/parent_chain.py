# -*- coding: utf-8 -*-
"""butler_lib.parent_chain — 父子回执链（真实父子回执验收）。

外部执行者自己派原生子智能体时，管家以真实父子回执链验收，不能只在提示词里
声称"派过"：
- order.json 支持可选 parentRunId（本 run 归属的父 run）/ children（本 run 的
  子 runId 清单）字段；chain-result.json 继承 parentRunId（routes.execute）。
- 子 run 派工时校验 parentRunId：父订单必须真实存在，cwd（resolved）与
  ownerSessionId 必须与子订单一致，防伪造归属。错误码：
  E_BAD_PARENT_RUN_ID / E_PARENT_RUN_NOT_FOUND / E_PARENT_CWD_MISMATCH /
  E_PARENT_OWNER_MISMATCH。
- 子 run 复用现有 receipt/ack 链，不另造第二套回执；本模块只做汇总与对账：
  - children_summary：给定父 run，汇总 children 终态与产物清单；父 completed
    而任一 child 非 completed → childrenIncomplete:true（不推翻父的 native 回执，
    只如实标注）。
  - reconcile_child_reports：读取项目内约定文件 .guanjia/child-reports.jsonl
    （路径经 dispatch_template 注入派工 prompt 的【回报格式】段），外部执行者
    派子 agent 后把子任务清单写进该文件；管家与真实派工记录对账，差异如实
    上报（claimed-but-unverified / unclaimed-dispatched / parse_errors）。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import dispatch_contract, managed_cli, session_access
from .storage import file_lock, write_json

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


def read_order(root, run_id) -> dict:
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError("E_BAD_PARENT_RUN_ID")
    directory = Path(root) / run_id
    path = directory / "order.json"
    if directory.resolve() != Path(root).resolve() / run_id or path.is_symlink():
        raise ValueError("E_PARENT_RUN_NOT_FOUND")
    order = managed_cli.read(path)
    if order.get("runId") != run_id:
        raise ValueError("E_PARENT_RUN_NOT_FOUND")
    return order


def validate_parent(root, parent_run_id, order: dict) -> dict:
    """Validate project and scope before linking a child."""
    parent = read_order(root, parent_run_id)
    if Path(parent.get("cwd") or ".").resolve() != Path(order.get("cwd") or ".").resolve():
        raise ValueError("E_PARENT_CWD_MISMATCH")
    try:
        same_owner = session_access.recorded_scope(parent) == session_access.recorded_scope(order)
    except ValueError:
        same_owner = False
    if not same_owner:
        raise ValueError("E_PARENT_OWNER_MISMATCH")
    return parent


def register_child(root, parent_run_id, child_run_id) -> list:
    """把子 runId 原子追加进父订单的 children 清单（幂等，file_lock 保护）。"""
    path = Path(root) / parent_run_id / "order.json"
    with file_lock(path.with_suffix(".lock")):
        order = managed_cli.read(path)
        if order.get("runId") != parent_run_id:
            raise ValueError("E_PARENT_RUN_NOT_FOUND")
        children = [c for c in (order.get("children") or [])
                    if isinstance(c, str) and c]
        if child_run_id not in children:
            children.append(child_run_id)
        order["children"] = children
        write_json(path, order)
    return children


def terminal_state(receipt: dict, chain: dict | None = None) -> str:
    """子 run 终态：消费 orchestrator.derive_public_result 唯一权威派生（
    不独立发明终态）。accepted=True → completed；否则按 execution 事实映射到
    dispatch_contract 状态词表（failed 归 unknown，与 dispatch_state 语义一致）。
    缺失回执 → unknown。"""
    if isinstance(chain, dict) and chain.get("accepted") is True:
        return dispatch_contract.COMPLETED
    from .orchestrator import derive_public_result
    result = derive_public_result(receipt, chain)
    if result["accepted"]:
        return dispatch_contract.COMPLETED
    state = result["facts"]["execution"]["status"]
    return state if state in (dispatch_contract.NOT_SENT, dispatch_contract.CANCELLED,
                              dispatch_contract.COMPLETED) else dispatch_contract.UNKNOWN


def _child_entry(root, run_id: str) -> dict:
    run_dir = Path(root) / run_id
    order = managed_cli.read(run_dir / "order.json")
    receipt = managed_cli.read(run_dir / "receipt.json")
    chain = managed_cli.read(run_dir / "chain-result.json")
    acceptance = chain.get("acceptance") or {} if isinstance(chain, dict) else {}
    artifacts = [{"path": a.get("path"), "sha256": a.get("sha256"), "bytes": a.get("bytes")}
                 for a in (acceptance.get("artifacts") or [])
                 if isinstance(a, dict) and a.get("path")]
    return {"runId": run_id, "state": terminal_state(receipt, chain),
            "accepted": bool(isinstance(chain, dict) and chain.get("accepted") is True),
            "backend": order.get("backend"),
            "artifacts": artifacts}


def _linked_child_orders(root, parent: dict) -> dict:
    scope = session_access.recorded_scope(parent)
    children = {}
    for child_id in parent.get("children") or []:
        if not isinstance(child_id, str) or not RUN_ID_RE.fullmatch(child_id):
            continue
        try:
            order = read_order(root, child_id)
        except ValueError:
            if scope is None and not (Path(root) / child_id).exists():
                children[child_id] = {}
            continue
        if (session_access.owns(order, scope)
                and (scope is None or order.get("parentRunId") == parent["runId"])):
            children[child_id] = order
    return children


def children_summary(root, parent_run_id) -> dict:
    """父 run 的 children 终态与产物汇总。
    childrenIncomplete 仅在父 completed 而任一 child 非 completed 时为 True
    （不推翻父的 native 回执，只如实标注）。"""
    parent = read_order(root, parent_run_id)
    children = [_child_entry(root, cid) for cid in _linked_child_orders(root, parent)]
    parent_receipt = managed_cli.read(Path(root) / parent_run_id / "receipt.json")
    parent_chain_result = managed_cli.read(Path(root) / parent_run_id / "chain-result.json")
    parent_state = terminal_state(parent_receipt, parent_chain_result)
    any_incomplete = any(c["state"] != dispatch_contract.COMPLETED for c in children)
    return {"parentRunId": parent_run_id, "parentState": parent_state,
            "children": children, "total": len(children),
            "childrenIncomplete": bool(children) and parent_state == dispatch_contract.COMPLETED
            and any_incomplete}


def reconcile_child_reports(root, parent_run_id, cwd=None) -> dict:
    """对账 .guanjia/child-reports.jsonl 与真实派工记录。
    匹配规则：claimed 行的 runId 命中父订单 children → 直接匹配；
    否则 childTaskId 与子订单 taskId 匹配。匹配后子 run 终态非 completed，
    或无任何匹配派工记录 → claimedButUnverified；有派工记录但未被任何
    claimed 行认领 → unclaimedDispatched。差异如实上报，不推测。"""
    parent = read_order(root, parent_run_id)
    project = Path(cwd or parent.get("cwd") or ".")
    expected = child_reports_path(project, parent_run_id)
    declared = parent.get("childReportsFile")
    scoped = session_access.recorded_scope(parent) is not None
    report_path = Path(expected if scoped or declared == expected else child_reports_path(project))
    if not report_path.resolve().is_relative_to(project.resolve()):
        return {"parentRunId": parent_run_id, "reportFile": str(report_path),
                "reconciled": False, "error": "E_PATH_ESCAPES"}
    entries, parse_errors = [], 0
    if report_path.is_file():
        for line in report_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                parse_errors += 1
                continue
            if isinstance(entry, dict):
                entries.append(entry)
            else:
                parse_errors += 1
    children = _linked_child_orders(root, parent)
    matched, claimed_but_unverified, native_claims = set(), [], []
    for entry in entries:
        if entry.get("parentRunId") not in (None, parent_run_id):
            claimed_but_unverified.append({"reason": "parent-run-mismatch"})
            continue
        claim_run = entry.get("runId")
        claim_task = entry.get("childTaskId")
        if entry.get("kind") == "native" or entry.get("nativeChildSessionId"):
            native_claims.append({**entry, "verified": False,
                                  "reason": "native-tool-evidence-required"})
            continue
        child_id = None
        if isinstance(claim_run, str) and claim_run in children:
            child_id = claim_run
        elif isinstance(claim_task, str) and claim_task:
            for cid, order in children.items():
                if cid not in matched and order.get("taskId") == claim_task:
                    child_id = cid
                    break
        if child_id and child_id not in matched:
            matched.add(child_id)
            state = terminal_state(managed_cli.read(Path(root) / child_id / "receipt.json"),
                                   managed_cli.read(Path(root) / child_id / "chain-result.json"))
            if state != dispatch_contract.COMPLETED:
                claimed_but_unverified.append({"childTaskId": claim_task, "runId": child_id,
                                               "reason": "child-not-completed", "state": state})
        else:
            claimed_but_unverified.append({"childTaskId": claim_task, "runId": claim_run,
                                           "reason": "no-matching-dispatch-record"})
    unclaimed = [cid for cid in children if cid not in matched]
    return {"parentRunId": parent_run_id, "reportFile": str(report_path),
            "reportExists": report_path.is_file(),
            "claimed": len(entries), "children": len(children), "matched": len(matched),
            "claimedButUnverified": claimed_but_unverified,
            "nativeChildrenReported": native_claims,
            "unclaimedDispatched": unclaimed, "parseErrors": parse_errors,
            "reconciled": not claimed_but_unverified and not unclaimed and not parse_errors and not native_claims}
