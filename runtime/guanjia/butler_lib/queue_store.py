"""Row-level SQLite operations for the dispatch queue."""
from __future__ import annotations

import json
import math

from . import db

SCHEMA = "guanjia-queue/2"

DEFAULT_MAX_CONCURRENCY = 10
DEFAULT_MAX_ACCOUNT_IN_FLIGHT = 2
FAILURE_WINDOW_S = 1800.0

STATUS_ACTIVE = "ACTIVE"
STATUS_BUSY_PAUSE = "BUSY_PAUSE"
STATUS_SKIPPED_12H = "SKIPPED_12H"
STATUS_DISABLED = "DISABLED"


def require_str(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 必须是非空字符串")
    return value.strip()


def as_float(value) -> float:
    if value is None:
        return 0.0
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"队列时间值必须是有限数字: {value!r}")
    return float(value)


def fresh_account_row() -> dict:
    return {
        "busyUntil": 0.0,
        "skippedUntil": 0.0,
        "skipReason": "",
        "failureTimes": {},
        "modelSkippedUntil": {},
        "modelBusyUntil": {},
        "lastLaunchAt": 0.0,
    }


def normalize_state(astate: dict, now: float) -> dict:
    astate.setdefault("modelBusyUntil", {})
    astate.setdefault("modelSkippedUntil", {})
    astate.setdefault("failureTimes", {})
    expired_any = False
    skipped = as_float(astate.get("skippedUntil"))
    if 0 < skipped <= now:
        astate["skippedUntil"] = 0.0
        astate["failureTimes"].pop("account", None)
        astate["skipReason"] = ""
        expired_any = True
    busy = as_float(astate.get("busyUntil"))
    if 0 < busy <= now:
        astate["busyUntil"] = 0.0
        expired_any = True
    for model_id, until in list(astate["modelSkippedUntil"].items()):
        if as_float(until) <= now:
            astate["modelSkippedUntil"].pop(model_id, None)
            astate["failureTimes"].pop(f"model:{model_id}", None)
            expired_any = True
    for model_id, until in list(astate["modelBusyUntil"].items()):
        if as_float(until) <= now:
            astate["modelBusyUntil"].pop(model_id, None)
            expired_any = True
    failures = astate["failureTimes"]
    for key, times in list(failures.items()):
        recent = [at for at in times if at >= now - FAILURE_WINDOW_S]
        if recent:
            failures[key] = recent
        else:
            del failures[key]
            expired_any = True
    if (expired_any and as_float(astate.get("skippedUntil")) <= now
            and as_float(astate.get("busyUntil")) <= now
            and not astate["modelSkippedUntil"] and not astate["modelBusyUntil"]
            and not failures.get("account")):
        astate["skipReason"] = ""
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
    return db.read_kv_object(
        conn, "queue.config", {"maxConcurrency": DEFAULT_MAX_CONCURRENCY, "scaffolds": {}}
    )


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
        "failureTimes": json.loads(row["failure_times_json"]),
        "modelSkippedUntil": json.loads(row["model_skipped_until_json"]),
        "modelBusyUntil": json.loads(row["model_busy_until_json"]),
        "lastLaunchAt": row["last_launch_at"],
    }


def save_account_state(conn, backend: str, account: str, state: dict) -> None:
    conn.execute(
        """INSERT INTO account_states (
               backend, account, busy_until, skipped_until, skip_reason, failure_times_json,
               model_skipped_until_json, model_busy_until_json, last_launch_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(backend, account) DO UPDATE SET
               busy_until = excluded.busy_until,
               skipped_until = excluded.skipped_until,
               skip_reason = excluded.skip_reason,
               failure_times_json = excluded.failure_times_json,
               model_skipped_until_json = excluded.model_skipped_until_json,
               model_busy_until_json = excluded.model_busy_until_json,
               last_launch_at = excluded.last_launch_at""",
        (backend, account, state["busyUntil"], state["skippedUntil"], state["skipReason"],
         json.dumps(state["failureTimes"]), json.dumps(state["modelSkippedUntil"]),
         json.dumps(state.get("modelBusyUntil") or {}), state["lastLaunchAt"]),
    )


def reserve_launch(conn, backend: str, account: str, planned: float) -> None:
    conn.execute(
        """INSERT INTO account_states (backend, account, last_launch_at) VALUES (?, ?, ?)
           ON CONFLICT(backend, account) DO UPDATE SET last_launch_at = excluded.last_launch_at""",
        (backend, account, planned),
    )


def reset_account_state(conn, backend: str, account: str) -> None:
    conn.execute(
        "DELETE FROM main.account_states WHERE backend = ? AND account = ?", (backend, account)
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


def encode_exclusions(excluded_accounts=None, excluded_backends=()) -> str:
    accounts = sorted([b, a] for b, a in (excluded_accounts or ()))
    backends = sorted(set(excluded_backends or ()))
    if not accounts and not backends:
        return "{}"
    return json.dumps({"accounts": accounts, "backends": backends})


def decode_exclusions(raw) -> tuple[set[tuple[str, str]], frozenset[str]]:
    if raw is None or raw == "" or raw == "{}":
        return set(), frozenset()
    if not isinstance(raw, str):
        raise ValueError(f"pending_queue.excluded_json 须为 JSON 字符串: {raw!r}")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"pending_queue.excluded_json 须为 JSON object: {data!r}")
    raw_accounts = data.get("accounts", [])
    raw_backends = data.get("backends", [])
    if not isinstance(raw_accounts, list) or not isinstance(raw_backends, list):
        raise ValueError("pending_queue.excluded_json accounts/backends 须为数组")
    accounts = set()
    for item in raw_accounts:
        if (not isinstance(item, list) or len(item) != 2
                or not isinstance(item[0], str) or not isinstance(item[1], str)):
            raise ValueError(f"pending_queue.excluded_json 含非法账号项: {item!r}")
        accounts.add((item[0], item[1]))
    if any(not isinstance(item, str) for item in raw_backends):
        raise ValueError(f"pending_queue.excluded_json 含非法后端项: {raw_backends!r}")
    return accounts, frozenset(raw_backends)


def pending_before(conn, entry, now):
    return conn.execute(
        """SELECT pinned_backend, pinned_account, excluded_json FROM pending_queue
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


def enqueue(conn, run_id, now, backend=None, account=None, *, pid=None, created=None, ready_at=0.0,
            excluded_accounts=None, excluded_backends=()) -> None:
    conn.execute(
        """INSERT INTO pending_queue (
               run_id, seq, pinned_backend, pinned_account, runner_pid, runner_create_time, created_at, ready_at,
               excluded_json
           ) SELECT ?, coalesce(max(seq), 0) + 1, ?, ?, ?, ?, ?, ?, ? FROM pending_queue""",
        (run_id, backend, account, pid, created, now, ready_at,
         encode_exclusions(excluded_accounts, excluded_backends)),
    )


def set_excluded(conn, run_id: str, excluded_accounts=None, excluded_backends=()) -> None:
    conn.execute(
        "UPDATE pending_queue SET excluded_json = ? WHERE run_id = ?",
        (encode_exclusions(excluded_accounts, excluded_backends), run_id),
    )


def register_waiter(conn, run_id: str, pid: int, created: float | None) -> None:
    conn.execute(
        """UPDATE pending_queue SET runner_pid = ?, runner_create_time = ?
           WHERE run_id = ? AND (runner_pid IS NULL OR runner_pid <= 0)""",
        (pid, created, run_id),
    )


def set_ready_at(conn, run_id: str, ready_at: float) -> None:
    conn.execute("UPDATE pending_queue SET ready_at=? WHERE run_id=?", (ready_at, run_id))


def remove_pending(conn, run_id: str) -> bool:
    return conn.execute("DELETE FROM main.pending_queue WHERE run_id = ?", (run_id,)).rowcount == 1


def waiter_identities(conn, orphan_cutoff: float) -> list:
    return conn.execute(
        """SELECT 'active_slots', a.run_id, a.runner_pid, a.runner_create_time, a.acquired_at,
                  (r.finished_at IS NOT NULL) AS finished
           FROM active_slots a
           LEFT JOIN runs r ON r.run_id = a.run_id
           WHERE a.runner_pid > 0 OR r.finished_at IS NOT NULL
           UNION ALL
           SELECT 'pending_queue', p.run_id, p.runner_pid, p.runner_create_time, p.created_at,
                  (r.finished_at IS NOT NULL) AS finished
           FROM pending_queue p
           LEFT JOIN runs r ON r.run_id = p.run_id
           WHERE p.runner_pid > 0 OR p.created_at < ? OR r.finished_at IS NOT NULL""",
        (orphan_cutoff,),
    ).fetchall()


def reap_dead(conn, stale_waiters: tuple) -> None:
    for table, run_id, pid, created, queued_at in stale_waiters:
        if table == "active_slots":
            conn.execute(
                """DELETE FROM active_slots WHERE run_id=? AND runner_pid IS ? AND runner_create_time IS ?
                   AND acquired_at=?""", (run_id, pid, created, queued_at),
            )
        else:
            conn.execute(
                """DELETE FROM pending_queue WHERE run_id=? AND runner_pid IS ? AND runner_create_time IS ?
                   AND created_at=?""", (run_id, pid, created, queued_at),
            )
