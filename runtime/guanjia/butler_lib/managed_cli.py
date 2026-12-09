"""Managed session reservations and per-turn acknowledgments."""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import db, dispatch_contract, runs_store
from .backend_runtime import same_path
from .path_security import same_cwd

_ID = re.compile(r"w-butler-[a-f0-9]{32}")


def read_order(root: Path, run_id: str) -> dict:
    with db.connect() as conn:
        row = runs_store.get(run_id, conn=conn)
        if row is None:
            return {}
        order = runs_store.order_of(row)
        session = runs_store.session(conn, row["session_key"]) if row["session_key"] else None
    backend = (row["backend"] or order.get("backend") or order.get("pinnedBackend")
               or (session["backend"] if session is not None else None))
    account = (row["account"] or order.get("account") or order.get("pinnedAccount")
               or (session["account"] if session is not None else None))
    if backend:
        order["backend"] = backend
    if account:
        order["account"] = account
    if row["session_key"]:
        order["managedAccount"] = order.get("managedAccount") or account
    return order


def prior_order(root: Path, run_id: str) -> dict:
    if not isinstance(run_id, str) or not _ID.fullmatch(run_id):
        raise ValueError("E_BAD_MANAGED_RUN_ID")
    order = read_order(root, run_id)
    if not order.get("managedSession"):
        raise ValueError("E_MANAGED_RUN_NOT_FOUND")
    return order


def resumable_turn(root: Path, previous: dict, *, conn=None) -> tuple[dict, str]:
    if conn is None:
        with db.connect() as reader:
            return resumable_turn(root, previous, conn=reader)
    seen = set()
    order = previous
    while order["runId"] not in seen:
        rid = order["runId"]
        seen.add(rid)
        row = runs_store.get(rid, conn=conn)
        if row is None or row["finished_at"] is None:
            break
        stored = runs_store.order_of(row)
        keys = ("requestId", "turnId", "managedSessionId", "round", "ownerSessionId")
        if any(stored.get(key) != order.get(key) for key in keys) or not same_cwd(stored.get("cwd"), order.get("cwd")):
            break
        receipt = runs_store.decode(row["receipt_json"]) or {}
        meta = runs_store.decode(row["result_meta_json"]) or {}
        if (row["error_code"] == "E_WORKCOPY_CONFLICT"
                or (isinstance(meta.get("workspace"), dict) and meta["workspace"].get("state") == "conflict")):
            break
        state = receipt.get("dispatchState")
        cancelled_before_send = state == "cancelled" and receipt.get("error_code") == "E_CANCELLED_BEFORE_SEND"
        if state == "completed" or (state == "cancelled" and not cancelled_before_send):
            native, _ = runs_store.native_ids(receipt)
            if native:
                return {**receipt, "native_session_id": native}, rid
            break
        if not (state == "not_sent" or cancelled_before_send) or not order.get("nativeSessionId"):
            break
        prior = runs_store.get(order.get("managedPreviousRunId"), conn=conn)
        if (prior is None
                or any(prior[key] != row[key] for key in ("session_key", "owner_session_id"))
                or not same_cwd(prior["cwd"], row["cwd"])):
            break
        if prior["native_session_id"] not in (None, order["nativeSessionId"]):
            break
        order = runs_store.order_of(prior)
    raise ValueError("E_MANAGED_RUN_NOT_RESUMABLE")


def reserve(conn, root: Path, order: dict, previous: dict | None = None) -> None:
    run_id = order["runId"]
    session_id = previous["managedSessionId"] if previous else run_id
    if not _ID.fullmatch(session_id):
        raise ValueError("E_BAD_MANAGED_SESSION_ID")
    order["managedSessionId"] = session_id
    current = runs_store.session(conn, session_id)
    now = time.time()
    if previous is None:
        if current is not None:
            raise ValueError("E_MANAGED_SESSION_EXISTS")
        runs_store.insert_session(conn, order, at=now)
        return
    if current is None or current["last_run_id"] != previous["runId"]:
        raise ValueError("E_MANAGED_RUN_NOT_LATEST")
    receipt, confirmed_run_id = resumable_turn(root, previous, conn=conn)
    confirmed = runs_store.result_of(runs_store.get(confirmed_run_id, conn=conn))
    previous_cwd = confirmed.get("executionCwd") or previous["cwd"]
    if not same_path(previous["cwd"], order["cwd"]):
        raise ValueError("E_MANAGED_SCOPE_MISMATCH")
    backend = order.get("pinnedBackend") or order.get("backend")
    account = receipt.get("account")
    if (receipt.get("backend") != backend or not account
            or not same_path(receipt.get("projectPath"), previous_cwd)
            or previous.get("managedAccount") not in (None, account)):
        raise ValueError("E_MANAGED_IDENTITY_UNVERIFIED")
    order.update(nativeSessionId=receipt["native_session_id"], managedPreviousRunId=previous["runId"],
                 managedAccount=account, pinnedAccount=account, round=current["round"] + 1)
    model = (receipt.get("requestedModel") or receipt.get("effectiveModel")
             or (receipt.get("effectiveConfig") or {}).get("modelId") or previous.get("model"))
    if model:
        order["model"] = model
    _, native_effort = dispatch_contract.effective_model_and_effort(receipt)
    effort = receipt.get("requestedEffort") or previous.get("effort") or native_effort
    if effort:
        order["effort"] = effort
    if receipt.get("managedCredentialFingerprint"):
        order["managedCredentialFingerprint"] = receipt["managedCredentialFingerprint"]
    conn.execute(
        """UPDATE sessions SET last_run_id=?, round=?, status='active', updated_at=?
           WHERE session_key=?""", (run_id, order["round"], now, session_id),
    )


def acknowledge_run(run_id: str) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE run_events SET acked_at=coalesce(acked_at, ?) WHERE run_id=? AND kind LIKE 'turn_%'",
            (time.time(), run_id),
        )


_PENDING_SELECT = """
    SELECT r.*, e.event_id, e.kind, e.payload_json
    FROM runs AS r
    JOIN run_events AS e ON e.event_id = (
        SELECT event_id FROM run_events WHERE run_id=r.run_id AND kind LIKE 'turn_%'
        ORDER BY event_id DESC LIMIT 1
    )
"""


def pending_for_project(conn, root: Path, cwd: Path, owner: str) -> list:
    """Fetch unacknowledged managed results for the first-prompt hook."""
    rows = runs_store.query_by_paths(
        conn,
        _PENDING_SELECT,
        [("r.run_root", "run_root", root), ("r.cwd", "cwd", cwd)],
        where=("r.session_key IS NOT NULL", "r.owner_session_id=?", "e.acked_at IS NULL"),
        params=(owner,),
        order_by="r.created_at DESC",
        limit=20,
        row_key="run_id",
        sort_key=lambda row: row["created_at"],
    )
    return [{
        "runId": row["run_id"],
        "eventId": runs_store.decode(row["payload_json"]).get("eventId"),
        "cursor": row["event_id"], "type": row["kind"],
        "verified": dispatch_contract.verification_status(runs_store.result_of(row)),
    } for row in rows]
