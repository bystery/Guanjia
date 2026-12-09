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
    if not os.environ.get("GUANJIA_RUNS_ROOT", "").strip():
        os.environ["GUANJIA_RUNS_ROOT"] = str(data_dir / "runs")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    worker = argv[0] if argv and argv[0] in ("--dispatch-worker", "--workflow-worker") else None
    runtime = Path(__file__).resolve().parents[1] / "runtime"
    sys.path[:0] = [str(runtime.parent), str(runtime / "guanjia")]
    if worker == "--dispatch-worker":
        from butler_lib.dispatch_worker import main as run_dispatch

        return run_dispatch(argv[1:])
    if worker == "--workflow-worker":
        from butler_lib.workflow_runner import main as run_workflow

        return run_workflow(argv[1:])
    if argv and argv[0] == "--migrate-data":
        import argparse
        from butler_lib import data_migrate

        parser = argparse.ArgumentParser(prog="launch_mcp.py --migrate-data")
        parser.add_argument("old_dir", help="旧数据目录路径（例如 ~/.qoder-cn/guanjia）")
        parser.add_argument("--apply", action="store_true", help="真正执行迁移（默认为 dry-run）")
        parser.add_argument("--cleanup", action="store_true", help="同时清理旧目录重复项与遗留文件")
        parsed = parser.parse_args(argv[1:])
        result = data_migrate.migrate(parsed.old_dir, apply=parsed.apply, cleanup=parsed.cleanup)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if argv not in ([], ["--probe"], ["--panel"], ["--no-panel"]):
        print("usage: python launch_mcp.py [--probe | --panel | --no-panel | --migrate-data <old_dir> [--apply] [--cleanup]]", file=sys.stderr)
        return 2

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
