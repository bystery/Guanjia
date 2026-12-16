"""Transactional storage for Guanjia runs and their Outbox."""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

from . import db, dispatch_contract
from .path_security import canonical_display, same_cwd
from .run_outcome import RunOutcome
from .storage import now_iso

LIVE_STATES = ("queued", "running")
TERMINAL_STATES = ("completed", "failed", "cancelled", "not_sent", "unknown")
_NOTIFY_KINDS = {
    "completed": "turn_completed", "failed": "turn_failed", "cancelled": "turn_cancelled",
    "not_sent": "turn_failed", "unknown": "turn_unknown",
}


def encode(record) -> str:
    return json.dumps(record, ensure_ascii=False, allow_nan=False)


def decode(value):
    return json.loads(value) if value is not None else None


def order_of(row) -> dict:
    return decode(row["order_json"])


def result_of(row) -> dict | None:
    if row is None or row["finished_at"] is None:
        return None
    meta = decode(row["result_meta_json"]) or {}
    return {
        **meta, "runId": row["run_id"], "requestId": row["request_id"],
        "order": meta.get("order") or order_of(row), "accepted": bool(row["accepted"]),
        "reply": row["reply"], "error": row["error_code"], "native_session_id": row["native_session_id"],
        **({"receipt": decode(row["receipt_json"])} if row["receipt_json"] is not None else {}),
        **({"acceptance": decode(row["acceptance_json"])} if row["acceptance_json"] is not None else {}),
    }


def directory(row) -> Path:
    return Path(row["run_root"]) / row["run_id"]


def stall_seconds(backend: str | None) -> float:
    raw = os.environ.get("GUANJIA_STALL_SECONDS", "").strip()
    if raw:
        override = float(raw)
        if override <= 0:
            raise ValueError("GUANJIA_STALL_SECONDS must be positive")
        return override
    from .backends import REGISTRY

    return getattr(REGISTRY.get(backend), "stall_seconds", None) or 180


def observation(row, *, now=None) -> dict:
    now = time.time() if now is None else now
    last = row["heartbeat_at"] or row["started_at"] or row["created_at"]
    age = max(0, int(now - last))
    return {
        "state": row["state"], "runnerPid": row["runner_pid"], "heartbeatAt": row["heartbeat_at"],
        "quietSeconds": age, "stalled": row["state"] == "running" and age >= stall_seconds(row["backend"]),
        "detail": decode(row["progress_json"]) or {},
    }


def get(run_id: str, *, conn=None):
    if conn is None:
        with db.connect() as reader:
            return get(run_id, conn=reader)
    return conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()


def find_request(request_id: str, *, conn=None):
    if conn is None:
        with db.connect() as reader:
            return find_request(request_id, conn=reader)
    return conn.execute("SELECT * FROM runs WHERE request_id = ?", (request_id,)).fetchone()


def prefix(run_id: str):
    with db.connect() as conn:
        return conn.execute(
            "SELECT * FROM runs WHERE run_id >= ? AND run_id < ? ORDER BY run_id",
            (run_id, run_id + "\U0010ffff"),
        ).fetchall()


def children(run_id: str):
    with db.connect() as conn:
        return conn.execute("SELECT * FROM runs WHERE parent_run_id = ? ORDER BY created_at, run_id",
                            (run_id,)).fetchall()


def path_clause(column: str) -> str:
    """Return a SQL equality predicate for a path column (case-insensitive on Windows)."""
    return f"{column}=? COLLATE NOCASE" if os.name == "nt" else f"{column}=?"


def query_by_paths(
    conn,
    select_from: str,
    path_filters,
    *,
    where: tuple[str, ...] = (),
    params: tuple = (),
    order_by: str = "",
    limit: int | None = None,
    row_key: str | None = None,
    sort_key=None,
    predicate=None,
) -> list:
    """Run a path-filtered SELECT with Windows short-path/symlink fallback.

    ``path_filters`` is a sequence of ``(sql_column, row_field, target_path)``.
    """
    resolved = [
        (col, field, canonical_display(target) or str(Path(target).resolve()))
        for col, field, target in path_filters
    ]
    fast_where = [*(path_clause(col) for col, _, _ in resolved), *where]
    fast_params = [*(target for _, _, target in resolved), *params]
    order_sql = f" ORDER BY {order_by}" if order_by else ""
    limit_sql = " LIMIT ?" if limit is not None else ""
    if limit is not None:
        fast_params.append(limit)
    rows = conn.execute(
        f"{select_from} WHERE {' AND '.join(fast_where)}{order_sql}{limit_sql}",
        fast_params,
    ).fetchall()
    if os.name != "nt":
        return [row for row in rows if predicate(row)] if predicate else rows

    def matches(row) -> bool:
        return all(same_cwd(row[field], target) for _, field, target in resolved) and (
            predicate is None or predicate(row)
        )

    rows = [row for row in rows if matches(row)]
    if (limit is not None and len(rows) >= limit) or (limit is None and predicate is not None and rows):
        return rows

    fallback_limit = max(limit * 10, 200) if limit is not None else 500
    fallback_where = [*(f"{col} IS NOT NULL" for col, _, _ in resolved), *where]
    fallback_params = list(params)
    for col, _, target in resolved:
        drive, _ = os.path.splitdrive(target)
        if drive:
            fallback_where.append(f"{col} LIKE ?")
            fallback_params.append(drive + "%")
    fallback_params.append(fallback_limit)
    fallback = conn.execute(
        f"{select_from} WHERE {' AND '.join(fallback_where)}{order_sql} LIMIT ?",
        fallback_params,
    ).fetchall()
    key_of = (lambda r: r[row_key]) if row_key is not None else tuple
    seen = {key_of(row) for row in rows}
    for row in fallback:
        key = key_of(row)
        if key not in seen and matches(row):
            rows.append(row)
            seen.add(key)
            if limit is not None and len(rows) >= limit:
                break
    if sort_key is not None:
        rows.sort(key=sort_key, reverse=True)
    return rows


def list_runs(*, states=(), finished_before=None, limit=None):
    conditions, params = [], []
    if states:
        conditions.append("state IN (" + ", ".join("?" for _ in states) + ")")
        params.extend(states)
    if finished_before is not None:
        conditions.append("finished_at < ?")
        params.append(finished_before)
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    cap = " LIMIT ?" if limit is not None else ""
    if limit is not None:
        params.append(limit)
    with db.connect() as conn:
        return conn.execute("SELECT * FROM runs" + where + " ORDER BY created_at DESC, run_id" + cap,
                            params).fetchall()


def add_event(conn, run_id, kind: str, payload: dict, *, at=None, acked_at=None) -> int:
    return conn.execute(
        "INSERT INTO run_events (run_id, kind, payload_json, created_at, acked_at) VALUES (?, ?, ?, ?, ?)",
        (run_id, kind, encode(payload), time.time() if at is None else at, acked_at),
    ).lastrowid


def events(run_id: str, *, after=0, kind=None, pending=False):
    with db.connect() as conn:
        return conn.execute(
            """SELECT * FROM run_events WHERE run_id=? AND event_id > ?
               AND (? IS NULL OR kind=?) AND (?=0 OR acked_at IS NULL) ORDER BY event_id""",
            (run_id, after, kind, kind, int(pending)),
        ).fetchall()


def session(conn, key: str):
    return conn.execute("SELECT * FROM sessions WHERE session_key=?", (key,)).fetchone()


def workspace_runs(conn, workspace_id: str):
    return conn.execute(
        """SELECT run_id, session_key, finished_at, runner_pid, runner_create_time
           FROM runs WHERE session_key=? OR (run_id=? AND session_key IS NULL)""",
        (workspace_id, workspace_id),
    ).fetchall()


def insert_session(conn, order: dict, *, at: float, status="active") -> None:
    cwd = order.get("cwd")
    resolved_cwd = canonical_display(cwd) or cwd
    conn.execute(
        """INSERT INTO sessions (session_key, backend, account, cwd, owner_session_id, native_session_id,
                                 credential_fingerprint, last_run_id, round, status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (order["managedSessionId"], order.get("pinnedBackend") or order.get("backend"),
         order.get("managedAccount"), resolved_cwd, order.get("ownerSessionId"),
         order.get("nativeSessionId"), order.get("managedCredentialFingerprint"), order["runId"],
         order["round"], status, at, at),
    )


def insert_run(conn, root: Path, order: dict, *, at=None, record_created=True) -> None:
    at = time.time() if at is None else at
    cwd = order.get("cwd")
    resolved_cwd = canonical_display(cwd) or cwd
    resolved_root = canonical_display(root) or str(Path(root).resolve())
    conn.execute(
        """INSERT INTO runs (run_id, request_id, run_root, task_id, parent_run_id, session_key,
                 round, owner_session_id, cwd, backend, account, model, goal, order_json,
                 state, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
        (order["runId"], order["requestId"], resolved_root, order.get("taskId"),
         order.get("parentRunId"), order.get("managedSessionId"), order.get("round"), order.get("ownerSessionId"),
         resolved_cwd, order.get("backend"), order.get("account"), order.get("model"), order.get("goal"),
         encode(order), at, at),
    )
    if record_created:
        add_event(conn, order["runId"], "status", {"state": "queued"}, at=at)


def claim(run_id: str, pid: int, create_time: int | None) -> bool:
    now = time.time()
    with db.transaction() as conn:
        return conn.execute(
            """UPDATE runs SET runner_pid=?, runner_create_time=?, heartbeat_at=?, updated_at=?
               WHERE run_id=? AND runner_pid IS NULL AND state='queued'""",
            (pid, create_time, now, now, run_id),
        ).rowcount == 1


def update_order(order: dict) -> None:
    with db.transaction() as conn:
        if order.get("originalCwd"):
            stored = dict(order_of(get(order["runId"], conn=conn)))
            for key in ("backend", "account", "promptFile", "managedAccount"):
                if key in order:
                    stored[key] = order[key]
            order = stored
        changed = conn.execute(
            """UPDATE runs SET order_json=?, backend=?, account=?, updated_at=?
               WHERE run_id=? AND finished_at IS NULL""",
            (encode(order), order["backend"], order["account"], time.time(), order["runId"]),
        ).rowcount
        if changed != 1:
            raise RuntimeError(f"No live run to update: {order['runId']}")


def set_queue_state(run_id: str, state: str, *, position=None, backend=None, account=None) -> None:
    now = time.time()
    with db.transaction() as conn:
        conn.execute(
            """UPDATE runs SET state=?, backend=coalesce(?, backend), account=coalesce(?, account),
                       started_at=CASE WHEN ?='running' THEN coalesce(started_at, ?) ELSE started_at END,
                       heartbeat_at=?, progress_json=?, updated_at=?
               WHERE run_id=? AND state IN ('queued', 'running')""",
            (state, backend, account, state, now, now, encode({"queuePosition": position}), now, run_id),
        )


def observe(run_dir: Path, progress: dict) -> None:
    run_id = Path(run_dir).name
    now = time.time()
    with db.transaction() as conn:
        conn.execute(
            """UPDATE runs SET heartbeat_at=?, progress_json=?, updated_at=?
               WHERE run_id=? AND state='running'""",
            (now, encode(progress), now, run_id),
        )
        sender = latest_attempt(run_id, conn=conn)
        if sender is not None and progress.get("requestAccepted") is True:
            _confirm(conn, sender, progress, now)


def touch_heartbeat(run_id: str, *, at: float | None = None) -> None:
    now = time.time() if at is None else at
    with db.transaction() as conn:
        conn.execute(
            "UPDATE runs SET heartbeat_at=?, updated_at=? WHERE run_id=? AND state='running'",
            (now, now, run_id),
        )


def cancel_requested(run_id: str) -> bool:
    with db.connect() as conn:
        return conn.execute(
            "SELECT 1 FROM runs WHERE run_id=? AND cancel_state != ''", (run_id,),
        ).fetchone() is not None


def request_cancel(conn, run_id: str) -> float | None:
    now = time.time()
    row = conn.execute(
        """UPDATE runs SET cancel_state='requested', cancel_requested_at=coalesce(cancel_requested_at, ?),
                   updated_at=? WHERE run_id=? AND state IN ('queued','running')
           RETURNING cancel_requested_at""", (now, now, run_id),
    ).fetchone()
    return row[0] if row is not None else None


def latest_attempt(run_id: str, *, conn=None):
    if conn is None:
        with db.connect() as reader:
            return latest_attempt(run_id, conn=reader)
    return conn.execute("SELECT * FROM attempts WHERE run_id=? ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()


def prepare_attempt(run_id: str, backend: str, account: str, model: str | None) -> str | None:
    with db.transaction() as conn:
        run = get(run_id, conn=conn)
        if run is None:
            raise ValueError(f"Unknown run {run_id}")
        if run["cancel_state"] or run["state"] not in LIVE_STATES:
            return None
        previous = latest_attempt(run_id, conn=conn)
        if previous is not None and (previous["delivery"] != "settled"
                                     or decode(previous["evidence_json"]).get("outcome") != "not_sent"):
            raise RuntimeError(f"Run {run_id} already crossed the delivery boundary")
        seq = previous["seq"] + 1 if previous is not None else 1
        attempt_id = uuid.uuid4().hex
        now = time.time()
        conn.execute(
            """INSERT INTO attempts (attempt_id, run_id, seq, delivery, backend, account, model)
               VALUES (?, ?, ?, 'not_sent', ?, ?, ?)""", (attempt_id, run_id, seq, backend, account, model),
        )
        conn.execute(
            """UPDATE runs SET backend=?, account=?, model=?, state='running', started_at=coalesce(started_at, ?),
                       heartbeat_at=?, updated_at=? WHERE run_id=?""", (backend, account, model, now, now, now, run_id),
        )
        return attempt_id


def mark_maybe_sent(attempt_id: str) -> bool:
    with db.transaction() as conn:
        attempt = _attempt(conn, attempt_id)
        run = get(attempt["run_id"], conn=conn)
        if run["cancel_state"] or run["state"] not in LIVE_STATES:
            return False
        if attempt["delivery"] != "not_sent":
            raise RuntimeError(f"Attempt {attempt_id} is already {attempt['delivery']}")
        conn.execute("UPDATE attempts SET delivery='maybe_sent' WHERE attempt_id=?", (attempt_id,))
        return True


def _attempt(conn, attempt_id: str):
    row = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown attempt {attempt_id}")
    return row


def native_ids(receipt: dict) -> tuple:
    return (receipt.get("native_session_id") or receipt.get("nativeSessionId")
            or receipt.get("thread_id") or receipt.get("threadId") or receipt.get("sessionId"),
            receipt.get("nativeTurnId") or receipt.get("turnId") or receipt.get("turn_id"))


def _confirm(conn, row, receipt: dict, at: float) -> None:
    if row["delivery"] not in ("maybe_sent", "confirmed"):
        raise RuntimeError(f"Attempt {row['attempt_id']} cannot be confirmed from {row['delivery']}")
    native, turn = native_ids(receipt)
    conn.execute(
        """UPDATE attempts SET delivery='confirmed', native_session_id=coalesce(native_session_id, ?),
                   turn_id=coalesce(turn_id, ?) WHERE attempt_id=?""", (native, turn, row["attempt_id"]),
    )


def record_attempt_return(attempt_id: str, receipt: dict, *, proved_unsent: bool) -> bool:
    """Return whether the adapter proved it safe to try a different target."""
    with db.transaction() as conn:
        row = _attempt(conn, attempt_id)
        if row["delivery"] not in ("not_sent", "maybe_sent", "confirmed"):
            raise RuntimeError(f"Attempt {attempt_id} returned after settlement")
        now = time.time()
        retry = proved_unsent and row["delivery"] != "confirmed"
        evidence = {**decode(row["evidence_json"]), "receipt": receipt}
        if retry:
            evidence["outcome"] = "not_sent"
            conn.execute(
                "UPDATE attempts SET delivery='settled', evidence_json=? WHERE attempt_id=?",
                (encode(evidence), attempt_id),
            )
        else:
            native, turn = native_ids(receipt)
            if row["delivery"] != "not_sent" and any((native, turn, receipt.get("requestAccepted") is True)):
                _confirm(conn, row, receipt, now)
            conn.execute("UPDATE attempts SET evidence_json=? WHERE attempt_id=?", (encode(evidence), attempt_id))
        return retry


def settle_run(run_id: str, chain: dict, *, attempt_id=None, provisional=False) -> bool:
    with db.transaction() as conn:
        return finish(conn, run_id, chain, attempt_id=attempt_id, provisional=provisional)


def finish(conn, run_id: str, chain: dict, *, attempt_id=None, provisional=False, at=None,
           emit_event=True) -> bool:
    row = get(run_id, conn=conn)
    if row is None:
        raise ValueError(f"Unknown run {run_id}")
    latest = latest_attempt(run_id, conn=conn)
    if (latest["attempt_id"] if latest is not None else None) != attempt_id:
        return False
    receipt = chain.get("receipt") or {}
    order = order_of(row)
    outcome = RunOutcome.read(receipt, chain, chain.get("order") or order)
    state = outcome.status
    has_native_receipt = bool(receipt)
    receipt = {**receipt, "runOutcome": outcome.document()}
    if row["finished_at"] is not None and (row["state"] != "unknown" or provisional
                                           or attempt_id is None or state == "unknown"):
        return False
    now = time.time() if at is None else at
    if row["finished_at"] is not None:
        chain = {**chain, **({"lateCompleted": True} if state == "completed" else {}),
                 "supersedesTimeout": True, "originalTimeoutAt": row["finished_at"]}
    native = chain.get("native_session_id") or native_ids(receipt)[0]
    meta = {key: value for key, value in chain.items() if key not in {
        "runId", "requestId", "receipt", "reply", "error", "acceptance", "accepted", "native_session_id",
    }}
    if meta.get("order") == order:
        meta.pop("order")
    elif not meta.get("order"):
        meta.pop("order", None)
    if emit_event:
        event = chain.get("notification") or {
            "eventId": order.get("turnId"), "type": _NOTIFY_KINDS[state],
            "createdAt": now_iso(), "consumed": False, "cwd": row["cwd"],
            "payload": {"backend": receipt.get("backend") or row["backend"],
                        "model": receipt.get("requestedModel") or row["model"]},
        }
        add_event(conn, run_id, event["type"], event, at=now)
        meta["notification"] = event
    conn.execute(
        """UPDATE runs SET state=?, accepted=?, error_code=?, reply=?,
                   native_session_id=?, receipt_json=?, acceptance_json=?, result_meta_json=?,
                   cancel_state=CASE WHEN ?='cancelled' THEN 'confirmed' ELSE cancel_state END,
                   finished_at=?, updated_at=? WHERE run_id=?""",
        (state, int(outcome.accepted), chain.get("error"), chain.get("reply", receipt.get("reply")), native,
         encode(receipt), encode(chain["acceptance"]) if "acceptance" in chain else None, encode(meta),
         state, now, now, run_id),
    )
    delivery_state = (
        dispatch_contract.FAILED if dispatch_contract.site_terminal_failure(receipt)
        else dispatch_contract.settlement_state(receipt) if has_native_receipt
        else state if state != dispatch_contract.UNKNOWN else None
    )
    if latest is not None and not provisional and latest["delivery"] != "settled" and delivery_state is not None:
        evidence = {**decode(latest["evidence_json"]), "outcome": delivery_state}
        if latest["delivery"] == "maybe_sent":
            if delivery_state == "not_sent":
                raise RuntimeError(f"Attempt {attempt_id} lacks explicit non-delivery proof")
            _confirm(conn, latest, receipt, now)
        conn.execute(
            "UPDATE attempts SET delivery='settled', evidence_json=? WHERE attempt_id=?",
            (encode(evidence), attempt_id),
        )
    if row["session_key"]:
        conn.execute(
            """UPDATE sessions SET status=?, native_session_id=coalesce(?, native_session_id),
                   backend=coalesce(?, backend), account=coalesce(?, account),
                   credential_fingerprint=coalesce(?, credential_fingerprint), updated_at=?
               WHERE session_key=? AND last_run_id=?""",
            (state, native, receipt.get("backend"), receipt.get("account"),
             receipt.get("managedCredentialFingerprint"), now, row["session_key"], run_id),
        )
    return True
