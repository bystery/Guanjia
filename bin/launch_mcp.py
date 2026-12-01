#!/usr/bin/env python3
"""Start the MCP server bundled in the plugin."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def prepare_environment(runtime: Path, data_dir: Path) -> None:
    manifest = json.loads((runtime.parent / ".qoder-plugin" / "plugin.json").read_text(encoding="utf-8"))
    os.environ.update(
        GUANJIA_RUNTIME_ROOT=str(runtime),
        GUANJIA_DATA_DIR=str(data_dir),
        GUANJIA_PLUGIN_VERSION=manifest["version"],
    )
    bundled_node = runtime / "node" / ("node.exe" if os.name == "nt" else "node")
    if bundled_node.is_file():
        os.environ["GUANJIA_BUNDLED_NODE"] = str(bundled_node)
    bundled_python = runtime / "python" / ("python.exe" if os.name == "nt" else "python3")
    if bundled_python.is_file():
        os.environ["GUANJIA_BUNDLED_PYTHON"] = str(bundled_python)
    if not os.environ.get("GUANJIA_RUNS_ROOT", "").strip():
        os.environ["GUANJIA_RUNS_ROOT"] = str(data_dir / "runs")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    worker = argv[0] if argv and argv[0] in ("--dispatch-worker", "--workflow-worker") else None
    if not worker and argv not in ([], ["--probe"], ["--panel"], ["--no-panel"]):
        print("usage: python launch_mcp.py [--probe | --panel | --no-panel]", file=sys.stderr)
        return 2
    runtime = Path(__file__).resolve().parents[1] / "runtime"
    sys.path[:0] = [str(runtime.parent), str(runtime / "guanjia")]
    if worker == "--dispatch-worker":
        from butler_lib.dispatch_worker import main as run_dispatch

        return run_dispatch(argv[1:])
    if worker == "--workflow-worker":
        from butler_lib.workflow_runner import main as run_workflow

        return run_workflow(argv[1:])

    from butler_lib import runtime_config

    data_dir = runtime_config.data_dir()
    prepare_environment(runtime, data_dir)
    from runtime.mcp import mcp_server
    from runtime.mcp.mcp_context import allowed_roots

    if argv == ["--probe"]:
        roots, _ = allowed_roots()
        print(
            json.dumps(
                {
                    "found": True,
                    "source": "bundled",
                    "runtime_root": str(runtime),
                    "allowed_roots_configured": bool(roots),
                    "data_dir": str(data_dir),
                    "host": runtime_config.host_id(),
                    "version": os.environ["GUANJIA_PLUGIN_VERSION"],
                }
            )
        )
        return 0
    if argv == ["--panel"]:
        return mcp_server.panel_main()
    return mcp_server.main(launcher=Path(__file__).resolve(), start_panel=argv != ["--no-panel"])


if __name__ == "__main__":
    raise SystemExit(main())
