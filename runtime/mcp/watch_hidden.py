"""Read-only completion and liveness monitor for one durable run."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

_GUANJIA_ROOT = str(Path(__file__).resolve().parents[1] / "guanjia")
if _GUANJIA_ROOT not in sys.path:
    sys.path.insert(0, _GUANJIA_ROOT)

from butler_lib import db, monitor, run_results, runs_store


def _emit(event: dict) -> None:
    print(json.dumps(event, ensure_ascii=False, separators=(",", ":")), flush=True)


def main(data_dir: str, run_id: str, request_id: str = "") -> int:
    ident = {"runId": run_id, "requestId": request_id}
    cursor = 0
    started = time.monotonic()
    watchdog_fired = False
    with db.read_only(Path(data_dir)) as conn:
        while True:
            conn.execute("BEGIN")
            row = runs_store.get(run_id, conn=conn)
            if row is None or request_id and row["request_id"] != request_id:
                _emit({"type": "guanjia.monitor.error", **ident, "error": "E_WATCH_RUN_NOT_FOUND"})
                return 1
            events = conn.execute(
                "SELECT * FROM run_events WHERE run_id=? AND event_id > ? ORDER BY event_id",
                (run_id, cursor),
            ).fetchall()
            conn.commit()
            for event in events:
                cursor = event["event_id"]
                if event["kind"] in ("watchdog", "stalled"):
                    _emit({"type": "guanjia." + event["kind"], **ident,
                           **runs_store.decode(event["payload_json"]), "cursor": cursor})
                    if event["kind"] == "watchdog":
                        watchdog_fired = True
            chain = runs_store.result_of(row)
            if chain is not None:
                result = run_results.derive_public_result(chain.get("receipt"), chain, chain["order"])
                outcome = {"completed": "succeeded", "unknown": "uncertain"}.get(result["status"], result["status"])
                _emit({"type": "guanjia.completed", **ident,
                       "eventId": (chain.get("notification") or {}).get("eventId"),
                       "dispatchState": result["dispatchState"], "accepted": result["accepted"],
                       "outcome": outcome, "error": None if result["accepted"] else chain.get("error")})
                return 0
            if not watchdog_fired and time.monotonic() - started >= monitor.DEFAULT_WATCHDOG_SECONDS:
                watchdog_fired = True
                _emit({"type": "guanjia.watchdog", **ident})
            time.sleep(0.5)


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
