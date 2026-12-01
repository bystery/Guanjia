"""Read-only run liveness projection from the durable runtime state."""
from __future__ import annotations

import os
import time

from . import runs_store

STALL_SECONDS = 180
SILENCE_WORDING_SECONDS = 60
CHECK_INTERVAL_SECONDS = 20


def stall_seconds(backend=None) -> float:
    raw = os.environ.get("GUANJIA_STALL_SECONDS", "").strip()
    if raw:
        override = float(raw)
        if override <= 0:
            raise ValueError("GUANJIA_STALL_SECONDS must be positive")
        return override
    from .backends import REGISTRY
    adapter = REGISTRY.get(backend)
    return getattr(adapter, "stall_seconds", None) or STALL_SECONDS


def snapshot(row, *, now=None) -> dict:
    now = time.time() if now is None else now
    last = row["heartbeat_at"] or row["started_at"] or row["created_at"]
    age = max(0, int(now - last))
    return {
        "state": row["state"], "runnerPid": row["runner_pid"], "heartbeatAt": row["heartbeat_at"],
        "quietSeconds": age, "stalled": row["state"] == "running" and age >= stall_seconds(row["backend"]),
        "detail": runs_store.decode(row["progress_json"]) or {},
    }


def progress(run_dir):
    row = runs_store.get(run_dir.name)
    return runs_store.decode(row["progress_json"]) or {} if row is not None else {}
