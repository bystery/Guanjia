"""Managed session reservations and per-turn acknowledgments."""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import db, dispatch_contract, runs_store
from .backend_runtime import same_path
from .storage import now_iso

_ID = re.compile(r"w-butler-[a-f0-9]{32}")


def read_order(root: Path, run_id: str) -> dict:
    row = runs_store.get(run_id)
    if row is None:
        return {}
    order = runs_store.order_of(row)
    if row["backend"]:
        order["backend"] = row["backend"]
    if row["account"]:
        order["account"] = row["account"]
    if row["session_key"]:
        order["managedAccount"] = order.get("managedAccount") or row["account"]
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
        keys = ("requestId", "turnId", "managedSessionId", "round", "cwd", "ownerSessionId")
        if any(stored.get(key) != order.get(key) for key in keys):
            break
        receipt = runs_store.decode(row["receipt_json"]) or {}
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
        if prior is None or any(prior[key] != row[key] for key in ("session_key", "cwd", "owner_session_id")):
            break
        if prior["native_session_id"] not in (None, order["nativeSessionId"]):
            break
        order = runs_store.order_of(prior)
    raise ValueError("E_MANAGED_RUN_NOT_RESUMABLE")


def reserve(conn, root: Path, order: dict, previous: dict | None = None) -> None:
    import time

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
    receipt, _ = resumable_turn(root, previous, conn=conn)
    backend = order.get("pinnedBackend") or order.get("backend")
    account = receipt.get("account")
    if (receipt.get("backend") != backend or not account
            or not same_path(receipt.get("projectPath"), order["cwd"])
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


def pending_notifications(root: Path, run_ids: list, owner: str | None, limit: int = 20) -> list:
    pending = []
    with db.connect() as conn:
        for run_id in dict.fromkeys(reversed(run_ids)):
            row = runs_store.get(run_id, conn=conn)
            if row is None or not row["session_key"] or (owner is not None and row["owner_session_id"] != owner):
                continue
            event = conn.execute(
                """SELECT * FROM run_events WHERE run_id=? AND kind LIKE 'turn_%'
                   ORDER BY event_id DESC LIMIT 1""", (run_id,),
            ).fetchone()
            if event is not None and event["acked_at"] is None:
                payload = runs_store.decode(event["payload_json"])
                pending.append({"runId": run_id, "eventId": payload.get("eventId"),
                                "cursor": event["event_id"], "type": event["kind"],
                                "verified": dispatch_contract.verification_status(runs_store.result_of(row))})
                if len(pending) == limit:
                    break
    return pending


def pending_for_project(root: Path, cwd: Path, owner: str | None) -> list:
    with db.connect() as conn:
        rows = conn.execute("SELECT run_id FROM runs WHERE cwd=? ORDER BY created_at", (str(cwd.resolve()),)).fetchall()
    return pending_notifications(root, [row[0] for row in rows], owner)


def append_steer(root: Path, run_id: str, entry: dict) -> dict:
    payload = {**entry, "runId": run_id, "at": now_iso()}
    with db.transaction() as conn:
        runs_store.add_event(conn, run_id, "steer", payload)
    return payload
