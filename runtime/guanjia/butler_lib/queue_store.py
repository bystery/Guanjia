"""Row-level SQLite operations for the dispatch queue."""
from __future__ import annotations

import json

from . import db

SCHEMA = "guanjia-queue/2"

DEFAULT_MAX_CONCURRENCY = 10
DEFAULT_MAX_ACCOUNT_IN_FLIGHT = 2

STATUS_ACTIVE = "ACTIVE"
STATUS_BUSY_PAUSE = "BUSY_PAUSE"
STATUS_SKIPPED_12H = "SKIPPED_12H"
STATUS_DISABLED = "DISABLED"


def require_str(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须是非空字符串")
    return value.strip()


def as_float(value) -> float:
    return float(value) if type(value) in (int, float) else 0.0


def as_int(value) -> int:
    return int(value) if type(value) is int and value >= 0 else 0


def fresh_account_row() -> dict:
    return {
        "busyUntil": 0.0,
        "skippedUntil": 0.0,
        "skipReason": "",
        "accountFailCount": 0,
        "lastAccountFailAt": 0.0,
        "transientFailCount": 0,
        "modelFailCount": {},
        "modelSkippedUntil": {},
        "lastLaunchAt": 0.0,
    }


def normalize_state(astate: dict, now: float) -> dict:
    skipped = as_float(astate.get("skippedUntil"))
    if 0 < skipped <= now:
        astate["skippedUntil"] = 0.0
        astate["accountFailCount"] = 0
        astate["skipReason"] = ""
    busy = as_float(astate.get("busyUntil"))
    if 0 < busy <= now:
        astate["busyUntil"] = 0.0
    for model_id, until in list((astate.get("modelSkippedUntil") or {}).items()):
        if as_float(until) <= now:
            astate["modelSkippedUntil"].pop(model_id, None)
            (astate.get("modelFailCount") or {}).pop(model_id, None)
    return astate


def status_of(astate: dict, now: float, *, enabled: bool = True) -> str:
    if not enabled:
        return STATUS_DISABLED
    if as_float(astate.get("skippedUntil")) > now:
        return STATUS_SKIPPED_12H
    if as_float(astate.get("busyUntil")) > now:
        return STATUS_BUSY_PAUSE
    return STATUS_ACTIVE


def max_concurrency(config: dict) -> int:
    value = config.get("maxConcurrency")
    return value if type(value) is int and value >= 1 else DEFAULT_MAX_CONCURRENCY


def scaffold_row(config: dict, backend) -> dict:
    rows = config.get("scaffolds")
    rows = rows if isinstance(rows, dict) else {}
    row = rows.get(backend)
    row = row if isinstance(row, dict) else {}
    in_flight = row.get("maxAccountInFlight")
    if type(in_flight) is not int or in_flight < 1:
        in_flight = DEFAULT_MAX_ACCOUNT_IN_FLIGHT
    return {"maxAccountInFlight": in_flight}




def read_config(conn) -> dict:
    return db.read_kv(conn, "queue.config", {"maxConcurrency": DEFAULT_MAX_CONCURRENCY, "scaffolds": {}})


def save_config(conn, config: dict) -> None:
    db.write_kv(conn, "queue.config", config)


def account_state(conn, backend: str, account: str) -> dict:
    row = conn.execute(
        "SELECT * FROM account_states WHERE backend = ? AND account = ?", (backend, account)
    ).fetchone()
    if row is None:
        return fresh_account_row()
    return {
        "busyUntil": row["busy_until"],
        "skippedUntil": row["skipped_until"],
        "skipReason": row["skip_reason"],
        "accountFailCount": row["account_fail_count"],
        "lastAccountFailAt": row["last_account_fail_at"],
        "transientFailCount": row["transient_fail_count"],
        "modelFailCount": json.loads(row["model_fail_count_json"]),
        "modelSkippedUntil": json.loads(row["model_skipped_until_json"]),
        "lastLaunchAt": row["last_launch_at"],
    }


def save_account_state(conn, backend: str, account: str, state: dict) -> None:
    conn.execute(
        """INSERT INTO account_states (
               backend, account, busy_until, skipped_until, skip_reason, account_fail_count,
               last_account_fail_at, transient_fail_count,
               model_fail_count_json, model_skipped_until_json, last_launch_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(backend, account) DO UPDATE SET
               busy_until = excluded.busy_until,
               skipped_until = excluded.skipped_until,
               skip_reason = excluded.skip_reason,
               account_fail_count = excluded.account_fail_count,
               last_account_fail_at = excluded.last_account_fail_at,
               transient_fail_count = excluded.transient_fail_count,
               model_fail_count_json = excluded.model_fail_count_json,
               model_skipped_until_json = excluded.model_skipped_until_json,
               last_launch_at = excluded.last_launch_at""",
        (backend, account, state["busyUntil"], state["skippedUntil"], state["skipReason"],
         state["accountFailCount"], state["lastAccountFailAt"], state["transientFailCount"], json.dumps(state["modelFailCount"]),
         json.dumps(state["modelSkippedUntil"]), state["lastLaunchAt"]),
    )


def reserve_launch(conn, backend: str, account: str, planned: float) -> None:
    conn.execute(
        """INSERT INTO account_states (backend, account, last_launch_at) VALUES (?, ?, ?)
           ON CONFLICT(backend, account) DO UPDATE SET last_launch_at = excluded.last_launch_at""",
        (backend, account, planned),
    )


def workbuddy_session_failure_key(backend: str, account: str) -> str:
    return f"workbuddy.session-failures.{backend}.{account}"


def reset_account_state(conn, backend: str, account: str) -> None:
    conn.execute(
        "DELETE FROM main.account_states WHERE backend = ? AND account = ?", (backend, account)
    )
    old_region = {"workbuddy": "cn", "workbuddy_ai": "global"}.get(backend)
    if old_region:
        conn.execute(
            "DELETE FROM kv_settings WHERE key IN (?, ?)",
            (workbuddy_session_failure_key(backend, account), workbuddy_session_failure_key(old_region, account)),
        )


def slot_counts(conn, *, excluding: str | None = None) -> dict:
    rows = conn.execute(
        """SELECT backend, account, count(*) AS slots FROM active_slots
           WHERE run_id IS NOT ? GROUP BY backend, account""", (excluding,)
    )
    return {(row["backend"], row["account"]): row["slots"] for row in rows}


def account_in_flight(conn, backend: str, account: str) -> int:
    return conn.execute(
        "SELECT count(*) FROM active_slots WHERE backend = ? AND account = ?", (backend, account)
    ).fetchone()[0]


def active_slot(conn, run_id: str):
    return conn.execute(
        "SELECT * FROM active_slots WHERE run_id = ?", (run_id,)
    ).fetchone()


def add_slot(conn, run_id, backend, account, pid, created, now, planned) -> None:
    conn.execute(
        """INSERT INTO active_slots (
               run_id, backend, account, runner_pid, runner_create_time, acquired_at, planned_launch_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (run_id, backend, account, pid, created, now, planned),
    )


def transfer_slot(conn, run_id, backend, account, planned) -> None:
    conn.execute(
        """UPDATE active_slots SET backend = ?, account = ?, planned_launch_at = ?
           WHERE run_id = ?""",
        (backend, account, planned, run_id),
    )


def remove_slot(conn, run_id: str) -> bool:
    return conn.execute("DELETE FROM main.active_slots WHERE run_id = ?", (run_id,)).rowcount == 1


def pending_entry(conn, run_id: str):
    return conn.execute(
        "SELECT rowid, * FROM pending_queue WHERE run_id = ?", (run_id,)
    ).fetchone()


def pending_before(conn, entry, now):
    return conn.execute(
        """SELECT pinned_backend, pinned_account FROM pending_queue
           WHERE ready_at <= ? AND (seq, created_at, rowid) < (?, ?, ?)
           ORDER BY seq, created_at, rowid""",
        (now, entry["seq"], entry["created_at"], entry["rowid"]),
    ).fetchall()


def pending_position(conn, entry) -> int:
    return conn.execute(
        "SELECT count(*) FROM pending_queue WHERE (seq, created_at, rowid) < (?, ?, ?)",
        (entry["seq"], entry["created_at"], entry["rowid"]),
    ).fetchone()[0]


def pending_entries(conn):
    return conn.execute("SELECT * FROM pending_queue ORDER BY seq, created_at, rowid").fetchall()


def enqueue(conn, run_id, now, backend=None, account=None, *, pid=None, created=None, ready_at=0.0) -> None:
    conn.execute(
        """INSERT INTO pending_queue (
               run_id, seq, pinned_backend, pinned_account, runner_pid, runner_create_time, created_at, ready_at
           ) SELECT ?, coalesce(max(seq), 0) + 1, ?, ?, ?, ?, ?, ? FROM pending_queue""",
        (run_id, backend, account, pid, created, now, ready_at),
    )


def register_waiter(conn, run_id: str, pid: int, created: float | None) -> None:
    conn.execute(
        """UPDATE pending_queue SET runner_pid = ?, runner_create_time = ?
           WHERE run_id = ? AND (runner_pid IS NULL OR runner_pid <= 0)""",
        (pid, created, run_id),
    )


def remove_pending(conn, run_id: str) -> bool:
    return conn.execute("DELETE FROM main.pending_queue WHERE run_id = ?", (run_id,)).rowcount == 1


def reap_dead(conn, is_alive, orphan_cutoff: float) -> None:
    for row in conn.execute(
        "SELECT run_id, runner_pid, runner_create_time FROM active_slots WHERE runner_pid > 0"
    ).fetchall():
        if not is_alive(row["runner_pid"], row["runner_create_time"]):
            remove_slot(conn, row["run_id"])
    for row in conn.execute(
        """SELECT run_id, runner_pid, runner_create_time FROM pending_queue
           WHERE runner_pid > 0 OR created_at < ?""", (orphan_cutoff,)
    ).fetchall():
        if not row["runner_pid"] or row["runner_pid"] < 0 or not is_alive(row["runner_pid"], row["runner_create_time"]):
            remove_pending(conn, row["run_id"])
