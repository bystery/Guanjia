# -*- coding: utf-8 -*-
"""Validate, dispatch and settle a single order."""
from __future__ import annotations

from pathlib import Path

from . import acceptance, orders, parent_chain, run_control, runs_store
from .run_outcome import RunOutcome
from . import dispatch_contract as contract
from .dispatch_runner import orchestrate_order
from .runner_common import write_run_prompt
from .storage import now_iso


def _reject(code: str, errors: list | None = None) -> dict:
    return {"accepted": False, "error": code, "errors": errors or [], "one_line_report": f"派工未执行（{code}）。"}


class _InvalidOrder(Exception):
    def __init__(self, chain: dict):
        self.chain = chain


def _validate_execution(order: dict, root: Path) -> dict | None:
    ok, errors = orders.validate_order(order)
    if not ok:
        return _reject("order_invalid", errors)
    backend = order["backend"]
    if error := orders.validate_options(order, backend):
        return _reject(error)
    ok, errors = orders.validate_order_contract(order)
    if not ok:
        return _reject(errors[0]["code"], errors)
    if order.get("parentRunId"):
        try:
            project_order = {**order, "cwd": order.get("originalCwd") or order["cwd"]}
            parent_chain.validate_parent(root, order["parentRunId"], project_order)
        except ValueError as exc:
            return _reject("E_PARENT_RUN_INVALID", [{"code": str(exc)}])
    if not Path(order["cwd"]).is_dir():
        return _reject("E_CWD_MISSING", [{"code": "E_CWD_MISSING", "detail": f"工作目录不存在（execute 不自动创建目录）: {order['cwd']}"}])

    return None


def execute(order: dict, timeout_s: int | None = None, *, prepare_workspace=None, on_wait=None) -> dict:
    # The detached worker rechecks persisted input and current policy before sending.
    row = runs_store.get(order["runId"])
    if row is None:
        raise ValueError(f"No durable order for {order['runId']}")
    root = Path(row["run_root"])
    run_dir = root / order["runId"]
    before = None
    def prepare(selected: dict) -> tuple[dict, str]:
        nonlocal order, before
        order = selected
        if rejected := _validate_execution(order, root):
            raise _InvalidOrder(rejected)
        if prepare_workspace is not None:
            order = prepare_workspace(order)
        before = acceptance.snapshot_expected(order)
        return order, write_run_prompt(order)

    try:
        receipt = orchestrate_order(order, run_dir, "", timeout_s=timeout_s, prepare=prepare, on_wait=on_wait)
    except _InvalidOrder as exc:
        return exc.chain
    if control := run_control.current():
        control.finish_dispatch()
    if before is None:
        from .runner_common import cancelled_chain, refused_chain

        if receipt["dispatchState"] == contract.CANCELLED:
            return cancelled_chain(order)
        refusal = refused_chain(order, receipt["error_code"], receipt["error"])
        refusal["receipt"] = receipt
        return refusal
    acc = acceptance.accept_order(order, run_dir, before, receipt=receipt)

    outcome = RunOutcome.settle(
        receipt, {"acceptance": acc, "reply": receipt.get("reply"), "accepted": acc["pass"]}, order
    )
    receipt["runOutcome"] = outcome.document()
    accepted, state = outcome.accepted, outcome.dispatch_state
    uncertain = contract.delivery_uncertain(receipt)
    error = None
    if not accepted:
        if state == contract.UNKNOWN and uncertain:
            error = contract.DELIVERY_UNCERTAIN
        elif state == contract.UNKNOWN:
            error = "E_EXECUTION_UNKNOWN"
        else:
            error = receipt.get("error_code") or "E_ACCEPTANCE_FAILED"
    usage = {"cost_usd": "unknown", "credits": "unknown", **(receipt.get("usage") or {})}
    if accepted and uncertain:
        report = f"{receipt['backend']}：产物已验证，但原生回复未被本地证实（可继续查询同一 runId 只读补证，不要重新派工）。"
    elif accepted and state == contract.UNKNOWN:
        report = f"{receipt['backend']}：产物已验证，执行终态未确认（可继续查询同一 runId）。"
    elif accepted and acc.get("verified", True) is None:
        report = f"{receipt['backend']}：原生任务已完成。"
    elif accepted:
        report = f"{receipt['backend']}：验收通过。"
    elif uncertain:
        report = f"{receipt['backend']}：已确认发送，结果未被本地证实（{error}）；继续查询同一 runId 只读补证，不要重新派工。"
    else:
        human = str(receipt.get("error") or "").strip()
        report = f"{receipt['backend']}：未验收通过（{error}{'：' + human if human else ''}）。"

    integrity = acceptance.reply_integrity(receipt)
    if accepted and integrity == "partial":
        report += "；原生回复为流式累计残缺文本（replyComplete=false），回复须人工核对"
    elif accepted and integrity == "empty":
        report += "；原生无文本回复，回复完整性未证实"
    usage_parts = [
        f"{key}={usage[key]}"
        for key in ("cost_usd", "credits")
        if usage.get(key) not in (None, "") and not str(usage[key]).startswith("unknown")
    ]
    if usage_parts:
        report += " 费用 " + "，".join(usage_parts) + "。"
    chain = {
        "schema": "butler-entry-execution/1",
        "order": order,
        "receipt": receipt,
        "reply": receipt.get("reply"),
        "usage": usage,
        "native_session_id": receipt.get("nativeSessionId") or receipt.get("native_session_id"),
        "accepted": accepted,
        "acceptance": acc,
        "error": error,
        "deliveryUncertain": uncertain,
        "one_line_report": report,
        "finished_at": now_iso(),
        **({"parentRunId": order["parentRunId"]} if order.get("parentRunId") else {}),
    }
    return chain
