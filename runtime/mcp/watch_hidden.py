"""Watch a single Guanjia dispatch run without spawning a nested PowerShell process.

Monitors ``chain-result.json`` (and terminal ``receipt.json`` fallback after a 5s
grace window), tracks liveness via ``observation.liveness`` when ``order.json`` is
present, and emits newline-delimited JSON events for the host completion monitor.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

_GUANJIA_ROOT = str(Path(__file__).resolve().parents[1] / "guanjia")
if _GUANJIA_ROOT not in sys.path:
    sys.path.insert(0, _GUANJIA_ROOT)

from butler_lib.fs_safety import read_json_dict  # noqa: E402

_POLL_INTERVAL_S = 0.5
_RECEIPT_GRACE_S = 5.0
_DEFAULT_WATCHDOG_S = 7200


def _emit(event: dict) -> None:
    line = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()


def _resolve_outcome(state: str | None, accepted: bool, delivery_uncertain: bool) -> str:
    if delivery_uncertain:
        return "uncertain"
    if state == "completed":
        return "succeeded" if accepted else "uncertain"
    if state in ("failed", "cancelled", "not_sent"):
        return state
    return "uncertain"


def _read_json(path: Path) -> dict | None:
    data = read_json_dict(path)
    return data or None


def _matches_run(record: dict, run_id: str, request_id: str) -> bool:
    order = record.get("order") if isinstance(record.get("order"), dict) else {}
    rid_ok = record.get("runId") == run_id or order.get("runId") == run_id
    if not rid_ok:
        return False
    if not request_id:
        return True
    return record.get("requestId") == request_id or order.get("requestId") == request_id


def _liveness_loop(run_dir: Path, run_id: str, request_id: str, order: dict, stop: threading.Event) -> None:
    try:
        from butler_lib import monitor, observation
    except ImportError:
        return
    fired = False
    while not stop.wait(observation.CHECK_INTERVAL_SECONDS):
        if (run_dir / "chain-result.json").is_file() or (run_dir / "receipt.json").is_file():
            return
        try:
            live = observation.liveness(run_dir, order)
        except Exception:
            continue
        if live is None:
            continue
        if not live.get("stalled"):
            fired = False
            continue
        if fired:
            continue
        evidence = live.get("evidence") or {}
        try:
            monitor.mark_stalled(run_dir, run_id, request_id, evidence)
        except OSError:
            continue
        _emit({"type": "guanjia.stalled", "runId": run_id, "requestId": request_id, **evidence})
        fired = True


def _write_watchdog_event(run_dir: Path, run_id: str, request_id: str, seconds: int) -> None:
    from butler_lib.storage import now_iso, write_json

    write_json(
        run_dir / "watchdog-event.json",
        {
            "schema": "butler-monitor/1",
            "type": "guanjia.watchdog",
            "runId": run_id,
            "requestId": request_id,
            "firedAt": now_iso(),
            "watchdogSeconds": seconds,
            "acked": False,
        },
        indent=None,
    )


def main(result_file: str, run_id: str, request_id: str = "") -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "guanjia"))
    from butler_lib import monitor

    run_dir = Path(result_file).parent
    waited = 0.0
    while not run_dir.is_dir() and waited < 120.0:
        from butler_lib import runtime_config

        canonical = runtime_config.data_dir() / "runs" / run_id / "chain-result.json"
        if canonical.parent.is_dir():
            run_dir = canonical.parent
            result_file = str(canonical)
            break
        time.sleep(0.5)
        waited += 0.5

    if not run_dir.is_dir():
        _emit({
            "type": "guanjia.monitor.error",
            "runId": run_id,
            "requestId": request_id,
            "error": "E_WATCH_DIR_MISSING",
            "resultFile": result_file,
        })
        return 1

    expected = monitor.read_expected(run_dir)
    if expected and expected.get("requestId") == request_id:
        try:
            monitor.confirm(run_dir, run_id)
        except (OSError, ValueError):
            pass

    stop = threading.Event()
    order = _read_json(run_dir / "order.json")
    if isinstance(order, dict):
        threading.Thread(
            target=_liveness_loop,
            args=(run_dir, run_id, request_id, order, stop),
            daemon=True,
        ).start()

    result_path = Path(result_file)
    receipt_path = run_dir / "receipt.json"
    watchdog_s = int(getattr(monitor, "DEFAULT_WATCHDOG_SECONDS", _DEFAULT_WATCHDOG_S))
    last_activity = time.monotonic()
    last_mtime = 0.0
    watchdog_fired = False
    receipt_seen_at = None
    receipt_notified = False

    try:
        while True:
            chain = _read_json(result_path)
            if chain and _matches_run(chain, run_id, request_id):
                receipt_in_chain = chain.get("receipt") if isinstance(chain.get("receipt"), dict) else {}
                notice = chain.get("notification") if isinstance(chain.get("notification"), dict) else {}
                state = receipt_in_chain.get("dispatchState")
                accepted = chain.get("accepted") is True
                uncertain = (
                    receipt_in_chain.get("deliveryUncertain") is True
                    or chain.get("deliveryUncertain") is True
                )
                _emit({
                    "type": "guanjia.completed",
                    "runId": run_id,
                    "requestId": request_id,
                    "eventId": notice.get("eventId"),
                    "dispatchState": state,
                    "accepted": accepted,
                    "outcome": _resolve_outcome(state, accepted, uncertain),
                    "error": chain.get("error"),
                })
                return 0

            receipt = _read_json(receipt_path)
            if (
                receipt
                and _matches_run(receipt, run_id, request_id)
                and receipt.get("dispatchState") in ("completed", "failed", "cancelled", "not_sent")
            ):
                now_mono = time.monotonic()
                if receipt_seen_at is None:
                    receipt_seen_at = now_mono
                elif now_mono - receipt_seen_at >= _RECEIPT_GRACE_S:
                    state = receipt.get("dispatchState")
                    if not receipt_notified:
                        accepted = receipt.get("accepted") is True
                        uncertain = receipt.get("deliveryUncertain") is True
                        _emit({
                            "type": "guanjia.completed",
                            "runId": run_id,
                            "requestId": request_id,
                            "eventId": f"turn-{run_id}",
                            "dispatchState": state,
                            "accepted": accepted,
                            "outcome": _resolve_outcome(state, accepted, uncertain),
                            "error": receipt.get("error"),
                            "partial": True,
                            "source": "receipt",
                        })
                        receipt_notified = True
                    if state != "completed":
                        return 0
            else:
                receipt_seen_at = None
                receipt_notified = False

            try:
                dir_mtime = run_dir.stat().st_mtime
            except OSError:
                dir_mtime = last_mtime
            if dir_mtime > last_mtime:
                last_mtime = dir_mtime
                last_activity = time.monotonic()
                watchdog_fired = False
            elif not watchdog_fired and time.monotonic() - last_activity >= watchdog_s:
                watchdog_fired = True
                try:
                    _write_watchdog_event(run_dir, run_id, request_id, watchdog_s)
                except OSError:
                    pass
                _emit({"type": "guanjia.watchdog", "runId": run_id, "requestId": request_id})

            time.sleep(_POLL_INTERVAL_S)
    finally:
        stop.set()


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
