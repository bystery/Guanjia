#!/usr/bin/env python3
"""Start the MCP server bundled in the Qoder CN plugin."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import sys


def resolve_data_dir() -> Path:
    configured = (os.environ.get("GUANJIA_DATA_DIR", "").strip()
                  or os.environ.get("GUANJIA_QODER_DATA_DIR", "").strip())
    if configured:
        return Path(configured).expanduser().resolve()
    return Path.home() / ".qoder-cn" / "guanjia"


def prepare_environment(runtime: Path) -> Path:
    """装配 MCP 服务与分离 runner 依赖的环境变量（幂等）。

    MCP 由 python.exe 直启，无外层 wrapper 代设环境，故内置 Node 定位
    （GUANJIA_BUNDLED_NODE，backend_runtime 据此优先选用随包 node.exe）在此设置。
    """
    manifest = json.loads((runtime.parent / ".qoder-plugin" / "plugin.json")
                          .read_text(encoding="utf-8"))
    data_dir = resolve_data_dir()
    os.environ.setdefault("GUANJIA_HOST", "qoder_cn")
    if os.environ["GUANJIA_HOST"] == "auto":
        os.environ.pop("GUANJIA_HOST")
    os.environ.update(GUANJIA_RUNTIME_ROOT=str(runtime), GUANJIA_DATA_DIR=str(data_dir),
                      GUANJIA_PLUGIN_VERSION=manifest["version"],
                      GUANJIA_BUNDLED_NODE=str(runtime / "node" / "node.exe"))
    if not os.environ.get("GUANJIA_RUNS_ROOT", "").strip():
        os.environ["GUANJIA_RUNS_ROOT"] = str(data_dir / "runs")
    return data_dir


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv not in ([], ["--probe"]):
        print("usage: python launch_mcp.py [--probe]", file=sys.stderr)
        return 2
    runtime = Path(__file__).resolve().parent.parent / "runtime"
    required = ("mcp/mcp_server.py", "guanjia/routes.py",
                "guanjia/butler_lib/mcp_dispatch_runner.py",
                "guanjia/butler_lib/mcp_workflow_runner.py")
    missing = [rel for rel in required if not (runtime / rel).is_file()]
    if missing:
        if argv:
            print(json.dumps({"found": False, "source": "bundled", "missing": missing}))
        else:
            print("[guanjia-qoder-cn] 安装包不完整，请重新安装。缺少 " + ", ".join(missing),
                  file=sys.stderr)
        return 2

    data_dir = prepare_environment(runtime)
    server = runpy.run_path(str(runtime / "mcp" / "mcp_server.py"))
    if argv:
        roots, _ = server["_allowed_roots"]()
        # data_dir 用于诊断"hook 与 MCP 是否同一数据根"（串会话/丢回执的主因）。
        print(json.dumps({"found": True, "source": "bundled", "runtime_root": str(runtime),
                          "allowed_roots_configured": bool(roots),
                          "data_dir": str(data_dir),
                          "host": os.environ.get("GUANJIA_HOST", "auto"),
                          "version": os.environ["GUANJIA_PLUGIN_VERSION"]}))
        return 0
    return server["main"]()


if __name__ == "__main__":
    raise SystemExit(main())