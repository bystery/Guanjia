"""Detached dispatch entry point; workers claim a durable run by its id."""
from __future__ import annotations

import os
import sys
import threading
import time

from . import dispatch_queue, execution, process_identity, runs_store
from .dispatch_runner import watchdog
from .runner_common import cancelled_chain, exception_chain, persist_chain_result, refused_chain


def run(run_id: str, *, on_launch=None, on_wait=None, use_watchdog=False) -> dict:
    row = runs_store.get(run_id)
    if row is None:
        raise ValueError(f"No durable order for {run_id}")
    order = runs_store.order_of(row)
    if not runs_store.claim(run_id, os.getpid(), process_identity.create_time(os.getpid())):
        previous = runs_store.result_of(runs_store.get(run_id))
        if previous is not None:
            return previous
        raise RuntimeError(f"Run {run_id} already has a worker")
    directory = runs_store.directory(row)
    stop_watchdog = threading.Event()
    watcher = None

    def launched():
        nonlocal watcher
        if use_watchdog:
            watcher = threading.Thread(target=watchdog, args=(directory, order, time.time(), stop_watchdog),
                                       name="guanjia-runner-watchdog", daemon=True)
            watcher.start()
        if on_launch is not None:
            on_launch()

    try:
        try:
            if order.get("backend") in (None, ""):
                chain = dispatch_queue.run_queued(
                    order, directory, execution.execute, cancel_requested=lambda: runs_store.cancel_requested(run_id),
                    on_launch=launched, on_wait=on_wait,
                )
                if chain.get("state") == "cancelled":
                    chain = cancelled_chain(order)
                elif chain.get("state") == "refused":
                    chain = refused_chain(order, chain.get("error_code"), chain.get("error"))
            elif runs_store.cancel_requested(run_id):
                chain = cancelled_chain(order)
            else:
                runs_store.set_queue_state(run_id, "running", backend=order["backend"])
                launched()
                chain = execution.execute(order)
            if not isinstance(chain, dict):
                raise TypeError("Execution did not return a result record")
            persist_chain_result(chain, order)
            return chain
        except Exception as exc:
            latest = runs_store.latest_attempt(run_id)
            possibly_sent = latest is not None and latest["delivery"] in ("maybe_sent", "confirmed")
            chain = {**exception_chain(exc), "needs_review": possibly_sent}
            try:
                persist_chain_result(chain, order)
            finally:
                dispatch_queue.release_run(run_id)
            raise
    finally:
        stop_watchdog.set()
        if watcher is not None:
            watcher.join()


def main(argv: list) -> int:
    if len(argv) != 1:
        sys.stderr.write("usage: python -m butler_lib.dispatch_worker <runId>\n")
        return 2
    return 0 if run(argv[0], use_watchdog=True).get("accepted") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
