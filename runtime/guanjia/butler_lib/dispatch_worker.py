"""Detached dispatch entry point; workers claim a durable run by its id."""
from __future__ import annotations

import os
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from . import dispatch_template, execution, process_identity, run_control, runs_store, workcopy
from .backend_runtime import redact
from .dispatch_runner import watchdog, write_timeout_result
from .run_outcome import RunOutcome
from .runner_common import exception_chain, persist_chain_result
from .storage import write_atomic_text


def _execute(order: dict, directory, *, on_launch, on_wait) -> dict:
    workspace = None
    local_order = None
    base = None
    workspace_result = None

    def prepare_workspace(selected: dict) -> dict:
        nonlocal workspace, local_order, base
        on_launch()
        if not workcopy.uses_workspace(selected):
            return selected
        workspace = workcopy.Workspace(selected)
        local_order, base = workspace.prepare()
        run_control.check()
        prompt = dispatch_template.render_dispatch_prompt(local_order)
        if prompt is None:
            raise ValueError(f"E_WORKCOPY_PROMPT: {selected['runId']}")
        path = directory / "workcopy-prompt.md"
        write_atomic_text(path, prompt)
        local_order["promptFile"] = str(path)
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
        if base is not None:
            cleanup = workspace.release_after_run()
            if cleanup is not None and workspace_result is not None:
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
        nonlocal watcher
        if use_watchdog:
            watcher = supervisor.submit(watchdog, directory, run_id, time.time(), control.stop,
                                        on_timeout=control.expire)
        if on_launch is not None:
            on_launch()

    with run_control.bind(control), ThreadPoolExecutor(max_workers=1, thread_name_prefix="guanjia-watchdog") as supervisor:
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
            if watcher is not None:
                watcher.result()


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
    sys.exit(main(sys.argv[1:]))
