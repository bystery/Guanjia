"""Detached dispatch entry point; workers claim a durable run by its id."""
from __future__ import annotations

import os
import sys
import threading
import time
import traceback

from . import dispatch_queue, dispatch_template, execution, process_identity, runs_store, workcopy
from .dispatch_runner import watchdog
from .run_outcome import RunOutcome
from .runner_common import cancelled_chain, exception_chain, persist_chain_result, refused_chain
from .storage import write_atomic_text


def _execute(order: dict, directory) -> dict:
    if not workcopy.uses_workspace(order):
        return execution.execute(order)
    workspace = workcopy.Workspace(order)
    local_order, base = workspace.prepare()
    try:
        if runs_store.cancel_requested(order["runId"]):
            chain = cancelled_chain(order)
            chain["workspace"] = workspace.settle(base, directory, accepted=False)
            return chain
        prompt = dispatch_template.render_dispatch_prompt(local_order)
        if prompt is None:
            raise ValueError(f"E_WORKCOPY_PROMPT: {order['runId']}")
        path = directory / "workcopy-prompt.md"
        write_atomic_text(path, prompt)
        local_order["promptFile"] = str(path)
        try:
            chain = execution.execute(local_order)
        except Exception as exc:
            last = runs_store.latest_attempt(order["runId"])
            chain = {**exception_chain(exc),
                     "needs_review": last is not None and last["delivery"] in ("maybe_sent", "confirmed")}
            traceback.print_exc(file=sys.stderr)
        workspace.snapshot_artifacts(chain, directory)
        chain["workspace"] = workspace.settle(base, directory, accepted=chain.get("accepted") is True)
        if chain["workspace"]["state"] == "conflict":
            chain.update(accepted=False, error="E_WORKCOPY_CONFLICT",
                         one_line_report="任务通过自动验收，合回原目录时发生冲突，双方补丁和冲突 diff 已保存。")
            receipt = chain.get("receipt") or {}
            chain["receipt"] = {**receipt, "runOutcome": RunOutcome.settle(receipt, chain, order).document()}
        chain["order"] = order
        chain["executionCwd"] = local_order["cwd"]
        return chain
    finally:
        workspace.release()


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
                    order, directory, lambda ready_order: _execute(ready_order, directory),
                    cancel_requested=lambda: runs_store.cancel_requested(run_id),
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
                chain = _execute(order, directory)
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
