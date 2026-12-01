"""Read run results, late completions, and derive the canonical public result view."""
from __future__ import annotations

import time
from pathlib import Path

from . import dispatch_contract
from .dispatch_contract import LATE_RESULT_SUFFIX, WATCHDOG_TIMEOUT_CODES, settlement_state
from .fs_safety import read_json_dict

_EXEC_STATES = ("completed", "failed", "unknown", "not_sent", "cancelled")
_ARTIFACT_STATES = ("passed", "failed", "skipped")
_CONFIG_STATES = ("match", "mismatch", "unverified")
_OK_FACT_STATES = frozenset({"completed", "passed", "match"})


def read_chain(run_dir) -> dict:
    return read_json_dict(Path(run_dir) / "chain-result.json")


def read_late_chain(run_dir) -> dict:
    """读迟到正常结果 chain-result.json.normal（缺/坏 → {}）。"""
    return read_json_dict(Path(run_dir) / ("chain-result.json" + LATE_RESULT_SUFFIX))


def is_watchdog_timeout_chain(chain: dict) -> bool:
    """chain 是否为看门狗超时产物（可被子集匹配，不要求完整 timeout 块）。"""
    if not isinstance(chain, dict):
        return False
    codes = {chain.get("error"), chain.get("error_code"),
             (chain.get("receipt") or {}).get("error_code")
             if isinstance(chain.get("receipt"), dict) else None}
    if any(code in WATCHDOG_TIMEOUT_CODES for code in codes):
        return True
    return isinstance(chain.get("timeout"), dict)


def is_valid_late_chain(chain: dict) -> bool:
    """迟到结果是否为合法终态：非空、有效 order+receipt、非坏损、确有终态。"""
    if not isinstance(chain, dict) or not chain:
        return False
    if chain.get("needs_review") or chain.get("error") in (
            "E_RUNNER_EXCEPTION", "E_RUNNER_BAD_CHAIN"):
        return False
    order = chain.get("order")
    receipt = chain.get("receipt")
    if not isinstance(order, dict) or not order.get("runId"):
        return False
    if not isinstance(receipt, dict) or not ("accepted" in receipt or "dispatchState" in receipt):
        return False
    return (receipt.get("accepted") is True
            or settlement_state(receipt) is not None)


def resolve_effective_chain(run_dir) -> dict:
    """只读返回真实终态：合法 .normal 且当前链为看门狗超时（或缺失）时以
    .normal 为准并附审计字段；否则原样返回当前链。永不写盘、完全幂等。"""
    run_dir = Path(run_dir)
    chain = read_chain(run_dir)
    late = read_late_chain(run_dir)
    if not is_valid_late_chain(late) or not (is_watchdog_timeout_chain(chain) or not chain):
        return chain
    timeout_at = (chain.get("finishedAt")
                  or (chain.get("timeout") or {}).get("at")
                  or (chain.get("processCleanup") or {}).get("at"))
    if not timeout_at:
        try:
            timeout_at = time.strftime("%Y-%m-%dT%H:%M:%S",
                                       time.localtime((run_dir / "chain-result.json").stat().st_mtime))
        except OSError:
            timeout_at = None
    effective = {**late, "lateCompleted": True, "supersedesTimeout": True,
                 "originalTimeoutAt": timeout_at}
  # 续聊句柄从迟到结果显式恢复（continueFrom 读 chain.receipt / 顶层两种拼写）。
    receipt = effective.get("receipt") or {}
    sid = (effective.get("native_session_id") or receipt.get("native_session_id")
           or receipt.get("nativeSessionId"))
    if sid and not effective.get("nativeSessionId"):
        effective["nativeSessionId"] = sid
    for key in ("turnCount", "round"):
        if key in receipt and key not in effective:
            effective[key] = receipt[key]
    return effective


def _artifact_from_chain(chain: dict) -> str:
    acceptance = chain.get("acceptance")
    if not isinstance(acceptance, dict) or not acceptance:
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
        return {
            "status": "unverified",
            "detail": "缺少请求模型或生效模型回读，无法确认配置符合性（不吞成执行失败）",
        }
    if dispatch_contract.normalize_model_id(requested) == dispatch_contract.normalize_model_id(effective):
        return {"status": "match", "detail": "模型符合（%s ≡ %s）" % (requested, effective)}
    return {
        "status": "mismatch",
        "detail": "配置不符合要求：请求 %s，生效 %s（单独标注，不抹掉执行/产物结论）"
        % (requested, effective),
    }


def _prune_success_details(facts: dict) -> dict:
    for value in facts.values():
        if isinstance(value, dict) and value.get("status") in _OK_FACT_STATES:
            value.pop("detail", None)
    return facts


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
    execution = (
        "failed"
        if dispatch_contract.site_terminal_failure(receipt)
        else dispatch_contract.dispatch_state(receipt)
    )
    cfg = _config_fact(receipt, order)
    return _prune_success_details({
        "execution": {"status": execution, "detail": str(receipt.get("error") or "")},
        "artifact": {"status": _artifact_from_chain(chain), "detail": ""},
        "config": cfg,
    })


def _artifact_details(chain: dict, receipt: dict) -> list:
    out = []
    for a in ((chain.get("acceptance") or {}).get("artifacts") or []):
        if isinstance(a, dict) and a.get("path"):
            out.append({"path": a["path"]})
    if not out:
        for a in (receipt.get("artifacts") or []):
            if isinstance(a, dict) and a.get("path"):
                out.append({"path": a["path"]})
            elif isinstance(a, str) and a:
                out.append({"path": a})
    return out


def _reply_summary(reply: str) -> str:
    text = " ".join(str(reply or "").split())
    return text[:200] + ("…" if len(text) > 200 else "")


def derive_public_result(receipt, chain, order=None) -> dict:
    """Canonical public result projection for a single run."""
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
        else:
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
        "confirmation": {
            "route": "managed_ack" if managed else "native_reply",
            "managedAckRequired": managed,
        },
    }
