# -*- coding: utf-8 -*-
"""Validate, dispatch and settle a single order."""
from __future__ import annotations

import time
from pathlib import Path

from . import acceptance, notifications, orders, parent_chain
from . import dispatch_contract as contract
from .dispatch_runner import orchestrate_order
from .runtime_config import runs_root
from .storage import now_iso, write_json


def _notify(chain: dict, task_dir: Path, accepted: bool) -> dict:
    state = contract.dispatch_state(chain.get("receipt") or {})
    site_failed = contract.site_terminal_failure(chain.get("receipt") or {})
    payload = {
        "eventId": chain["order"]["turnId"],
        "type": (
            "turn_completed"
            if accepted
            else "turn_cancelled"
            if state == contract.CANCELLED
            else "turn_failed"
            if site_failed
            else "turn_unknown"
            if state == contract.UNKNOWN
            else "turn_failed"
        ),
        "createdAt": now_iso(),
        "consumed": False,
        "source": "butler-entry",
        "cwd": str(task_dir),
        "payload": {
            "backend": (chain.get("receipt") or {}).get(
                "backend", (chain.get("order") or {}).get("backend")
            ),
            "model": (chain.get("receipt") or {}).get(
                "requestedModel", (chain.get("order") or {}).get("butler", {}).get("model")
            ),
        },
    }
    return notifications.append(runs_root(), chain['order']['runId'], payload)


def _reject(code: str, errors: list | None = None) -> dict:
    return {"accepted": False, "error": code, "errors": errors or [], "one_line_report": f"派工未执行（{code}）。"}


def execute(order: dict, timeout_s: int | None = None) -> dict:
    # The detached worker rechecks persisted input and current policy before sending.
    root = runs_root()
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
            parent_chain.validate_parent(root, order["parentRunId"], order)
        except ValueError as exc:
            return _reject("E_PARENT_RUN_INVALID", [{"code": str(exc)}])
    if not Path(order["cwd"]).is_dir():
        return _reject("E_CWD_MISSING", [{"code": "E_CWD_MISSING", "detail": f"工作目录不存在（execute 不自动创建目录）: {order['cwd']}"}])

    run_dir = root / order["runId"]
    if (run_dir / ".dispatch-started").exists():
        return {**_reject("E_DUPLICATE_REQUEST"), "same_run": True}
    unique, prior = orders.check_duplicate_request(order, root)
    if not unique:
        return _reject("E_DUPLICATE_REQUEST", [{"prior": prior}])
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        (run_dir / ".dispatch-started").touch(exist_ok=False)
    except FileExistsError:
        return {**_reject("E_DUPLICATE_REQUEST"), "same_run": True}

    prompt = Path(order["promptFile"]).read_text(encoding="utf-8")
    before = acceptance.snapshot_expected(order)
    started = time.time()
    orders.record_dispatch(order, root)

    receipt = orchestrate_order(order, run_dir, prompt, timeout_s=timeout_s)
    write_json(run_dir / "receipt.json", receipt)
    state = contract.dispatch_state(receipt)
    declared = acceptance.has_declared_acceptance(order)
    if declared:
        acc = acceptance.accept_order(order, run_dir, before, receipt=receipt)
    elif receipt["accepted"] and order.get("goal"):
        acc = acceptance.accept_order(order, run_dir, before, receipt=receipt)
    elif receipt["accepted"]:
        acc = acceptance.scan_workspace_artifacts(Path(order["cwd"]), order["butler"], started)
        acc["submitted"] = True
    else:
        acc = {"pass": False, "submitted": False, "artifacts": [], "pass_basis": "not_accepted"}

    accepted = bool(acc["pass"]) and state in (contract.COMPLETED, contract.UNKNOWN)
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
        report = f"{receipt['backend']}：原生回复已收到。"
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
    chain["notification"] = _notify(chain, Path(order["cwd"]), accepted)
    return chain
