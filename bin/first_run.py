# -*- coding: utf-8 -*-
"""Offer Butler setup once on the host's first user prompt and surface pending runs."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime" / "guanjia"))

from butler_lib import catalog, db, managed_cli, runtime_config


def _already_configured(conn) -> bool:
    return bool(
        db.read_kv(conn, "onboarding.offered")
        or conn.execute("SELECT 1 FROM account_pools WHERE enabled = 1 LIMIT 1").fetchone() is not None
    )


def _onboarding() -> str:
    with db.connect() as conn:
        if _already_configured(conn):
            return ""
    if catalog.read_selection():
        return ""
    url = runtime_config.panel_url()
    with db.transaction() as conn:
        if _already_configured(conn):
            return ""
        db.write_kv(conn, "onboarding.offered", {"offered": True})
    return (
        "请先照常回答用户当前消息。回复末尾只附一次："
        f"「提示：本对话尚未完成执行账号配置。请直接打开本机管家配置面板 {url} "
        "登录对应账号即可开始派工（安装路径与默认模型会自动探测，模型顺序可按需调整；"
        "也可用 guanjia_status 查看就绪状态）。」"
    )


_PENDING_SCAN_COOLDOWN_S = 20.0
_PENDING_HINT_MAX_AGE_S = 24 * 3600.0
_PENDING_HINT_MAX_SHOWN = 3


def _scan_pending(root: Path, cwd: Path) -> list:
    now = time.time()
    state = db.get_kv("hook.pending_scan", {})
    if now - state.get("last_scan", 0) < _PENDING_SCAN_COOLDOWN_S:
        return []
    with db.transaction() as conn:
        state = db.read_kv(conn, "hook.pending_scan", {})
        if now - state.get("last_scan", 0) < _PENDING_SCAN_COOLDOWN_S:
            return []
        pending = managed_cli.pending_for_project(root, cwd, None)
        shown = _fresh_pending(pending, state, now)
        db.write_kv(conn, "hook.pending_scan", {**state, "last_scan": now})
        return shown


def _fresh_pending(pending: list, state: dict, now: float) -> list:
    seen = state.get("seen", {})
    pending_ids = {item["runId"] for item in pending}
    shown = []
    for item in pending:
        rid = item["runId"]
        first = seen.get(rid)
        if first is None:
            first = now
            seen[rid] = first
        age = now - first
        if age <= _PENDING_HINT_MAX_AGE_S and len(shown) < _PENDING_HINT_MAX_SHOWN:
            shown.append(item)
    state["seen"] = {rid: stamp for rid, stamp in seen.items() if rid in pending_ids}
    return shown


def _recovery() -> str:
    if sys.stdin is None:
        return ""
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        raise ValueError("UserPromptSubmit stdin 必须是 JSON object") from exc
    if not isinstance(payload, dict):
        raise ValueError("UserPromptSubmit stdin 必须是 JSON object")
    owner = payload.get("session_id")
    cwd = payload.get("cwd")
    if owner is None:
        return ""
    if (
        not isinstance(owner, str)
        or not 1 <= len(owner) <= 200
        or not all(char.isalnum() or char in "-_:" for char in owner)
    ):
        raise ValueError("UserPromptSubmit session_id 无效")
    runtime_config.save_host_context(owner, cwd)
    context = (
        f"本轮主会话 ownerSessionId 为 {owner}；"
        "派工 guanjia_dispatch 传它，查询/停止传 runId 可省略。"
    )
    if isinstance(cwd, str) and Path(cwd).is_absolute():
        context += f" 宿主工作区 cwd 为 {cwd}。"
        configured = os.environ.get("GUANJIA_RUNS_ROOT")
        root = Path(configured) if configured else runtime_config.data_dir() / "runs"
        shown = _scan_pending(root, Path(cwd).resolve())
        if shown:
            ids = ", ".join(item["runId"] for item in shown)
            context += (
                f" 待验收管家轮次（最近 {len(shown)} 条）：{ids}；"
                "用 guanjia_result 按 runId 回读终态即自动签收，独立验收后继续。"
            )
    return context


def main() -> None:
    if os.environ.get("GUANJIA_HOOK_ROLE") == "worker":
        return
    os.environ.setdefault("GUANJIA_HOST", "qoder_cn")
    context = " ".join(filter(None, (_onboarding(), _recovery())))
    if not context or sys.stdout is None:
        return
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": context,
                }
            },
            ensure_ascii=True,
        )
    )


if __name__ == "__main__":
    main()
