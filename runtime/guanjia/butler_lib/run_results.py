"""Read run results, late completions, and derive the canonical public result view."""
from __future__ import annotations

from . import dispatch_contract

_ARTIFACT_STATES = ("passed", "failed", "skipped")
_CONFIG_STATES = ("match", "mismatch", "unverified")
_OK_FACT_STATES = frozenset({"completed", "passed", "match"})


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
    if dispatch_contract.site_terminal_failure(receipt):
        execution = dispatch_contract.FAILED
    elif not receipt and chain and not chain.get("needs_review"):
        execution = dispatch_contract.NOT_SENT
    else:
        execution = dispatch_contract.dispatch_state(receipt)

    artifact_status = _artifact_from_chain(chain)
    artifact = {"status": artifact_status, "detail": ""}
    raw = receipt.get("facts")
    if isinstance(raw, dict):
        native_artifact = raw.get("artifact")
        if artifact_status == "skipped" and isinstance(native_artifact, dict):
            if native_artifact.get("status") in _ARTIFACT_STATES:
                artifact = {"status": native_artifact["status"], "detail": str(native_artifact.get("detail") or "")}
        native_config = raw.get("config")
        config = (
            {"status": native_config["status"], "detail": str(native_config.get("detail") or "")}
            if isinstance(native_config, dict) and native_config.get("status") in _CONFIG_STATES
            else {"status": "unverified", "detail": ""}
        )
        native_execution = raw.get("execution")
        detail = native_execution.get("detail") if isinstance(native_execution, dict) else None
    else:
        config = _config_fact(receipt, order)
        detail = None
    return _prune_success_details({
        "execution": {"status": execution, "detail": str(detail or receipt.get("error") or "")},
        "artifact": artifact,
        "config": config,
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
    accepted = (
        execution in (dispatch_contract.COMPLETED, dispatch_contract.UNKNOWN) and artifact == "passed"
        or execution == dispatch_contract.COMPLETED and artifact == "skipped"
        and chain.get("accepted", receipt.get("accepted")) is not False
    )
    if accepted:
        status = dispatch_contract.COMPLETED
    elif execution == dispatch_contract.COMPLETED:
        status = dispatch_contract.FAILED
    else:
        status = execution
    reply = next((value for value in (receipt.get("reply"), chain.get("reply"))
                  if isinstance(value, str) and value.strip()), "")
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
