#!/usr/bin/env python3
"""Start the universal Guanjia MCP server."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def prepare_environment(runtime: Path, data_dir: Path, version: str) -> None:
    os.environ.update(
        GUANJIA_RUNTIME_ROOT=str(runtime),
        GUANJIA_DATA_DIR=str(data_dir),
        GUANJIA_VERSION=version,
    )
    if not os.environ.get("GUANJIA_RUNS_ROOT", "").strip():
        os.environ["GUANJIA_RUNS_ROOT"] = str(data_dir / "runs")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    worker = argv[0] if argv and argv[0] in ("--dispatch-worker", "--workflow-worker") else None
    runtime = Path(__file__).resolve().parents[1] / "runtime"
    sys.path[:0] = [str(runtime.parent), str(runtime / "guanjia")]
    if worker == "--dispatch-worker":
        os.environ["GUANJIA_HOOK_ROLE"] = "worker"
        from butler_lib.dispatch_worker import main as run_dispatch

        return run_dispatch(argv[1:])
    if worker == "--workflow-worker":
        os.environ["GUANJIA_HOOK_ROLE"] = "worker"
        from butler_lib.workflow_runner import main as run_workflow

        return run_workflow(argv[1:])
    is_autostart = argv == ["--autostart"] or (
        len(argv) == 2 and argv[0] == "--autostart" and argv[1] in ("on", "off", "status")
    )
    if not is_autostart and argv not in ([], ["--probe"], ["--first-run"], ["--panel"], ["--panel-daemon"], ["--panel-start"], ["--panel-stop"], ["--create-shortcut"], ["--no-panel"]):
        print(
            "usage: python launch_mcp.py [--probe | --first-run | --panel | --panel-daemon | --panel-start | --panel-stop | --create-shortcut | --autostart {on,off,status} | --no-panel]",
            file=sys.stderr,
        )
        return 2

    from butler_lib import panel_assets, runtime_config

    data_dir = runtime_config.data_dir()
    version = panel_assets.app_version()
    prepare_environment(runtime, data_dir, version)
    from runtime.mcp import mcp_server
    from runtime.mcp.mcp_context import allowed_roots

    if argv == ["--first-run"]:
        return mcp_server.first_run_main()

    if argv == ["--create-shortcut"]:
        res = mcp_server.create_desktop_shortcut(Path(__file__).resolve())
        print(json.dumps(res, ensure_ascii=False), flush=True)
        return 0

    if is_autostart:
        action = argv[1] if len(argv) == 2 else "status"
        return mcp_server.autostart_manage(action, Path(__file__).resolve())

    if argv == ["--probe"]:
        roots, _ = allowed_roots()
        print(
            json.dumps(
                {
                    "found": True,
                    "source": "mcp_service",
                    "runtime_root": str(runtime),
                    "allowed_roots_configured": bool(roots),
                    "data_dir": str(data_dir),
                    "host": runtime_config.host_id(),
                    "version": version,
                    "guides": mcp_server.guides_summary(),
                },
                ensure_ascii=False,
            )
        )
        return 0
    if argv == ["--panel"]:
        return mcp_server.panel_main()
    if argv == ["--panel-daemon"]:
        return mcp_server.panel_main(open_browser=False)
    if argv == ["--panel-start"]:
        return mcp_server.panel_start(launcher=Path(__file__).resolve(), open_browser=True)
    if argv == ["--panel-stop"]:
        return mcp_server.panel_stop()
    return mcp_server.main(launcher=Path(__file__).resolve(), start_panel=argv != ["--no-panel"])


if __name__ == "__main__":
    raise SystemExit(main())
