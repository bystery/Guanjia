"""Detached dispatch entry point; workers claim a durable run by its id."""
from __future__ import annotations

import os
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from . import execution, process_identity, run_control, runs_store, workcopy
from .secrets import redact
from .dispatch_runner import watchdog, write_timeout_result
from .run_outcome import RunOutcome
from .runner_common import exception_chain, persist_chain_result


def _execute(order: dict, directory, *, on_launch, on_wait) -> dict:
    workspace = None
    local_order = None
    base = None
    workspace_result = None

    def _previous_workcopy_state(selected: dict) -> tuple[bool, str | None]:
        prev_id = selected.get("managedPreviousRunId") or selected.get("continueFrom")
        if not isinstance(prev_id, str) or not prev_id:
            return False, None
        seen: set[str] = set()
        while prev_id and prev_id not in seen:
            seen.add(prev_id)
            row = runs_store.get(prev_id)
            if row is None:
                return False, None
            chain = runs_store.result_of(row) or {}
            ws = chain.get("workspace") if isinstance(chain, dict) else None
            if isinstance(ws, dict):
                return (not bool(row["accepted"])), ws.get("settledTree")
            if row["state"] != "not_sent":
                return (not bool(row["accepted"])), None
            prev_order = runs_store.order_of(row)
            prev_id = prev_order.get("managedPreviousRunId") or prev_order.get("continueFrom")
        return False, None

    def prepare_workspace(selected: dict) -> dict:
        nonlocal workspace, local_order, base
        on_launch()
        if not workcopy.uses_workspace(selected):
            return selected
        prev_unmerged, prev_tree = _previous_workcopy_state(selected)
        workspace = workcopy.Workspace(selected)
        local_order, base = workspace.prepare()
        run_control.check()
        if prev_unmerged or (prev_tree and base != prev_tree):
            local_order["workcopyBaselineChanged"] = True
        return local_order

    try:
        try:
            chain = execution.execute(order, prepare_workspace=prepare_workspace, on_wait=on_wait)
        except run_control.RunTimedOut:
            raise
        except Exception as exc:
            if base is None:
                raise
            last = runs_store.latest_attempt(order["runId"])
            chain = {**exception_chain(exc),
                     "needs_review": last is not None and last["delivery"] in ("maybe_sent", "confirmed")}
            print(chain["traceback"], file=sys.stderr, end="")
        if base is None:
            return chain
        if control := run_control.current():
            control.finish_dispatch()
        workspace.snapshot_artifacts(chain, directory)
        workspace_result = workspace.settle(base, directory, accepted=chain.get("accepted") is True)
        chain["workspace"] = workspace_result
        for key in ("backend", "account"):
            if key in local_order:
                order[key] = local_order[key]
        if workspace_result["state"] == "conflict":
            chain.update(accepted=False, error="E_WORKCOPY_CONFLICT",
                         one_line_report="任务通过自动验收，合回原目录时发生冲突，双方补丁和冲突 diff 已保存。")
            receipt = chain.get("receipt") or {}
            chain["receipt"] = {**receipt, "runOutcome": RunOutcome.settle(receipt, chain, order).document()}
        chain["order"] = order
        chain["executionCwd"] = local_order["cwd"]
        return chain
    except run_control.RunTimedOut as exc:
        if base is not None:
            workspace_result = workspace.settle(base, directory, accepted=False)
            exc.workspace = workspace_result
        raise
    finally:
        # Only remove the workcopy once settle() has succeeded (or produced workspace_result);
        # if settle() itself raised before writing task.diff, preserve the directory for recovery.
        if base is not None and workspace_result is not None:
            cleanup = workspace.release_after_run()
            if cleanup is not None:
                workspace_result["cleanup"] = cleanup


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
    control = run_control.RunControl()
    watcher = None

    def launched():
        if on_launch is not None:
            on_launch()

    with run_control.bind(control), ThreadPoolExecutor(max_workers=1, thread_name_prefix="guanjia-watchdog") as supervisor:
        if use_watchdog:
            watcher = supervisor.submit(watchdog, directory, run_id, time.time(), control.stop,
                                        on_timeout=control.expire)
        try:
            chain = _execute(order, directory, on_launch=launched, on_wait=on_wait)
            if not isinstance(chain, dict):
                raise TypeError("Execution did not return a result record")
            control.finish_dispatch()
            persist_chain_result(chain, order)
            return chain
        except run_control.RunTimedOut as exc:
            return write_timeout_result(directory, order, exc)
        except Exception as exc:
            latest = runs_store.latest_attempt(run_id)
            possibly_sent = latest is not None and latest["delivery"] in ("maybe_sent", "confirmed")
            chain = {**exception_chain(exc), "needs_review": possibly_sent}
            persist_chain_result(chain, order)
            raise
        finally:
            control.stop.set()
            try:
                if watcher is not None:
                    try:
                        watcher.result()
                    except Exception:
                        print(f"guanjia: watchdog failed for {run_id}:\n{redact(traceback.format_exc())}",
                              file=sys.stderr, end="")
            finally:
                control.close()


def main(argv: list) -> int:
    if len(argv) != 1:
        sys.stderr.write("usage: python -m butler_lib.dispatch_worker <runId>\n")
        return 2
    try:
        return 0 if run(argv[0], use_watchdog=True).get("accepted") else 1
    except Exception:
        print(redact(traceback.format_exc()), file=sys.stderr, end="")
        return 1


if __name__ == "__main__":
    os.environ["GUANJIA_HOOK_ROLE"] = "worker"
    sys.exit(main(sys.argv[1:]))
