"""Canonical settlement of a run and projection of its stored outcome."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal

from . import dispatch_contract

_ARTIFACT_STATES = ("passed", "failed", "skipped")
_CONFIG_STATES = ("match", "mismatch", "unverified")
_OK_FACT_STATES = frozenset({"completed", "passed", "match"})


def _prune_success_details(facts: dict) -> dict:
    for value in facts.values():
        if isinstance(value, dict) and value.get("status") in _OK_FACT_STATES:
            value.pop("detail", None)
    return facts


def _receipt_facts(receipt: dict, chain: dict, order: dict | None) -> dict:
    declared_execution = (receipt.get("facts") or {}).get("execution") or {}
    if dispatch_contract.site_terminal_failure(receipt) or (
            dispatch_contract.dispatch_state(receipt) == dispatch_contract.UNKNOWN
            and declared_execution.get("status") == dispatch_contract.FAILED):
        execution = dispatch_contract.FAILED
    elif not receipt and chain and not chain.get("needs_review"):
        execution = dispatch_contract.NOT_SENT
    else:
        execution = dispatch_contract.dispatch_state(receipt)

    artifact = dispatch_contract.artifact_fact(chain.get("acceptance"))
    raw = receipt.get("facts")
    if isinstance(raw, dict):
        native_artifact = raw.get("artifact")
        if artifact["status"] == "skipped" and isinstance(native_artifact, dict):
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
        requested = (order or {}).get("model") or ((order or {}).get("butler") or {}).get("model")
        requested = requested or receipt.get("requestedModel")
        effective = receipt.get("effectiveModel") or (receipt.get("effectiveConfig") or {}).get("modelId")
        config = dispatch_contract.model_config_fact(requested, effective)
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


@dataclass(frozen=True)
class RunOutcome:
    state: Literal["completed", "failed", "cancelled", "uncertain", "not_sent"]
    dispatch_state: str
    accepted: bool
    facts: dict

    @property
    def status(self) -> str:
        return "unknown" if self.state == "uncertain" else self.state

    @classmethod
    def settle(cls, receipt: dict, chain: dict, order: dict | None = None) -> RunOutcome:
        facts = _receipt_facts(receipt, chain, order)
        execution = facts["execution"]["status"]
        artifact = facts["artifact"]["status"]
        accepted = (
            execution in (dispatch_contract.COMPLETED, dispatch_contract.UNKNOWN) and artifact == "passed"
            or execution == dispatch_contract.COMPLETED and artifact == "skipped"
            and chain.get("accepted", receipt.get("accepted")) is not False
        )
        workspace = chain.get("workspace") or {}
        if workspace.get("state") == "conflict":
            facts["integration"] = {"status": "failed", "detail": chain["error"]}
            return cls("failed", execution, False, facts)
        if accepted:
            state = "completed"
        elif execution == dispatch_contract.COMPLETED:
            state = "failed"
        elif execution == dispatch_contract.UNKNOWN:
            state = "uncertain"
        else:
            state = execution
        return cls(state, execution, accepted, facts)

    @classmethod
    def read(cls, receipt: dict, chain: dict, order: dict | None = None) -> RunOutcome:
        stored = receipt.get("runOutcome")
        return cls(**stored) if stored is not None else cls.settle(receipt, chain, order)

    def document(self) -> dict:
        return asdict(self)


def project_result(receipt, chain, order=None) -> dict:
    receipt = receipt or {}
    chain = chain or {}
    outcome = RunOutcome.read(receipt, chain, order)
    reply = next((value for value in (receipt.get("reply"), chain.get("reply"))
                  if isinstance(value, str) and value.strip()), "")
    details = _artifact_details(chain, receipt)
    managed = bool((order or {}).get("managedSession"))
    return {
        "status": outcome.status,
        "accepted": outcome.accepted,
        "facts": outcome.facts,
        "configCompliant": {"match": True, "mismatch": False}.get(outcome.facts["config"]["status"]),
        "dispatchState": outcome.dispatch_state,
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
