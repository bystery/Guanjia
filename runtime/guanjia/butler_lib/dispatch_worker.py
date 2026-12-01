"""Detached dispatch entry point that drives the queue and execution facade."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

from . import execution
from . import dispatch_queue
from .dispatch_runner import watchdog
from .runner_common import cancelled_chain, commit_normal_result, exception_chain, refused_chain, write_runner_pid


def main(argv: list) -> int:
    if len(argv) != 2:
        sys.stderr.write("usage: python -m butler_lib.dispatch_worker <order.json> <chain-result 输出路径>\n")
        return 2
    order_path, out_path = Path(argv[0]), Path(argv[1])
    try:
        order = json.loads(order_path.read_text(encoding="utf-8"))
        if not isinstance(order, dict):
            raise ValueError("order.json 顶层不是 JSON object")
    except Exception as exc:
        sys.stderr.write(f"E_BAD_ORDER: {exc!r}\n")
        return 2

    write_runner_pid(order_path.parent)
    stop_watchdog = threading.Event()

    def _start_watchdog() -> None:
        threading.Thread(
            target=watchdog,
            args=(order_path.parent, order, out_path, time.time(), stop_watchdog),
            name="guanjia-runner-watchdog",
            daemon=True,
        ).start()

    try:
        try:
            if order.get("backend") in (None, ""):
                chain = dispatch_queue.run_queued(
                    order,
                    order_path.parent,
                    execution.execute,
                    cancel_requested=lambda: (order_path.parent / "cancel-request.json").is_file(),
                    on_launch=_start_watchdog,
                )
                if isinstance(chain, dict) and chain.get("state") == "cancelled":
                    chain = cancelled_chain(order)
                elif isinstance(chain, dict) and chain.get("state") == "refused":
                    chain = refused_chain(order, chain.get("error_code"), chain.get("error"))
            else:
                _start_watchdog()
                chain = execution.execute(order)
        except Exception as exc:
            if order.get("backend") in (None, ""):
                try:
                    dispatch_queue.cancel(str(order.get("runId") or ""))
                except Exception as cleanup_exc:
                    sys.stderr.write(f"E_QUEUE_CLEANUP_FAILED: {cleanup_exc!r}\n")
            chain = exception_chain(exc)
        if not isinstance(chain, dict):
            chain = {"accepted": False, "error": "E_RUNNER_BAD_CHAIN", "raw": repr(chain)}
    finally:
        stop_watchdog.set()

    if not chain.get("same_run"):
        commit_normal_result(
            out_path,
            {**chain, "runId": order.get("runId"), "requestId": order.get("requestId")},
        )
    return 0 if chain.get("accepted") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
