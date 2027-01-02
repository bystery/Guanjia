# -*- coding: utf-8 -*-
"""MCP tools: account, model catalog, probe, and configuration panel."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

from butler_lib import readiness as executor_readiness
from butler_lib import (
    account_login,
    accounts,
    browser_profile,
    catalog,
    db,
    dispatch_queue,
    executor_settings,
    host_links,
    native_clipboard,
    runs_store,
    runtime_config,
    session_access,
    setup_probe,
    workcopy,
)
from butler_lib.backend_browser import SITE_ADAPTERS
from butler_lib.backends import REGISTRY, backend_name, backend_scope, display_name, get_backend
from butler_lib.picker_http import LocalPicker, open_panel_app
from butler_lib.storage import read_native_reply_preview
from butler_lib.tool_errors import ToolError as _ToolError

from .mcp_context import McpContext, require

_BROWSER_COLD_START_SECONDS = 15
_BROWSER_READY_POLL_SECONDS = 0.25


def _wait_browser_ready(
    transport,
    *,
    seconds=_BROWSER_COLD_START_SECONDS,
    interval=_BROWSER_READY_POLL_SECONDS,
    clock=time.monotonic,
    sleep=time.sleep,
) -> bool:
    deadline = clock() + seconds
    while clock() < deadline:
        if transport.browser_ready():
            return True
        sleep(interval)
    return False


def _catalog_backend(args: dict) -> str:
    backend = backend_name(require(args, "backend"))
    if backend is None:
        raise _ToolError("E_UNKNOWN_BACKEND", "未知脚手架")
    return backend


def _upload_capability(backend: str):
    cap = getattr(get_backend(backend), "upload_capability", None)
    if not isinstance(cap, dict) and backend.endswith("_web"):
        site_adapter = SITE_ADAPTERS.get(backend.removesuffix("_web"))
        cap = getattr(site_adapter, "upload_capability", None)
    return cap if isinstance(cap, dict) and cap else None


def _capability_block(backend: str) -> dict:
    adapter = get_backend(backend)
    cap = _upload_capability(backend) or {}
    return {
        "managedSession": adapter.supports_managed_session,
        "replyOnlyExecutor": bool(adapter.reply_only),
        "attachments": (
            {
                "supported": cap.get("supported"),
                "nativeUpload": cap.get("native_upload"),
                "inlineText": cap.get("inline_text"),
                "inlineTextMaxBytes": cap.get("inline_text_max_total_bytes"),
                "reason": cap.get("reason") or None,
            }
            if cap
            else None
        ),
    }


def _readiness_entries() -> list:
    return [{"id": name, **rd} for name, _, rd in executor_readiness.all_backend_readiness()]


def _save_session_access(args: dict) -> dict:
    allowed = args.get("allowed")
    if not isinstance(allowed, list) or any(backend_name(item) is None for item in allowed):
        raise ValueError("请勾选受支持的脚手架")
    saved = session_access.update_allowed([backend_name(item) for item in allowed])
    return {"sessionAllowed": saved, "readiness": _readiness_entries()}


def _account_text(args: dict, field: str, limit: int) -> str:
    value = args.get(field, "")
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"{field} 长度最多 {limit} 字")
    return value.strip()


def _edit_account(args: dict) -> dict:
    backend = backend_name(args.get("backend"))
    account = args.get("account")
    if not backend or not isinstance(account, str) or not account:
        raise ValueError("请选择有效账号")
    adapter = get_backend(backend)
    if args.get("operation") == "remove":
        accounts.remove_account(backend, adapter.default_pool(), account)
        return {"saved": True, "removed": True}
    changes = {key: _account_text(args, key, limit) for key, limit in (("nickname", 80), ("note", 240)) if key in args}
    if "enabled" in args:
        if type(args["enabled"]) is not bool:
            raise ValueError("账号状态只能是启用或停用")
        changes["enabled"] = args["enabled"]
    if "autoRefresh" in args:
        if type(args["autoRefresh"]) is not bool:
            raise ValueError("autoRefresh 必须是布尔值")
        pool = accounts.load_pool(backend, adapter.default_pool(), include_disabled=True)
        current = next((row for row in pool if row["account"] == account), None)
        if current is None:
            raise ValueError("账号不存在")
        if args["autoRefresh"] and accounts.flag_enabled(current.get("externalRefreshOnly"), False):
            raise ValueError("该账号为外部只读同步，由来源负责刷新，无法开启本机自动刷新")
        changes["autoRefresh"] = args["autoRefresh"]
    accounts.save_account(backend, adapter.default_pool(), account, changes)
    return {"saved": True}


def _account_login(ctx: McpContext, args: dict) -> dict:
    action = args.get("operation")
    if action == "active":
        return {"job": ctx.login_jobs.active()}
    if action == "start":
        backend = backend_name(args.get("backend"))
        adapter = get_backend(backend) if backend else None
        provider = args.get("provider")
        if provider is not None and not isinstance(provider, str):
            raise ValueError("请选择有效的登录平台")
        login, provider = adapter.select_browser_login(provider) if adapter else (None, None)
        if not login or not adapter.availability()["available"]:
            raise ValueError("当前脚手架没有可用的网页登录入口")
        return ctx.login_jobs.start(
            backend, login, adapter.default_pool(), _account_text(args, "nickname", 80), provider=provider
        )
    reference = args.get("id")
    if action == "copy-link" and isinstance(reference, str):
        try:
            job = ctx.login_jobs.status(reference)
        except account_login.LoginNotFound:
            job = {"id": reference, "state": "lost"}
        link = job.get("loginUrl")
        if job.get("state") != "pending" or not isinstance(link, str) or not link.startswith("https://"):
            raise ValueError("授权链接已失效，请重新发起登录")
        try:
            return {"copied": native_clipboard.copy_text(link)}
        except (OSError, UnicodeEncodeError):
            return {"copied": False}
    if action == "ack" and isinstance(reference, str):
        return ctx.login_jobs.acknowledge(reference)
    if action in ("status", "cancel", "retry-save") and isinstance(reference, str):
        try:
            if action == "retry-save":
                return ctx.login_jobs.retry_save(reference)
            return ctx.login_jobs.status(reference, cancel=action == "cancel")
        except account_login.LoginNotFound:
            return {"id": reference, "state": "lost"}
    raise ValueError("无效的登录请求")


def _tool_models(args: dict) -> dict:
    refresh = args.get("refresh", False)
    cache_only = args.get("cacheOnly", False)
    if not isinstance(refresh, bool) or not isinstance(cache_only, bool) or (refresh and cache_only):
        raise _ToolError("E_BAD_REFRESH_MODE", "refresh 和 cacheOnly 必须为布尔值，且不能同时启用")
    backend = _catalog_backend(args)
    return {**catalog.snapshot(backend, refresh=refresh, cache_only=cache_only), **_capability_block(backend)}


def _executor_row(key: str) -> dict:
    adapter = get_backend(key)
    available = adapter.availability()["available"]
    return {
        "id": key,
        "label": display_name(key),
        "installed": adapter.installed(),
        "installKeys": (["GUANJIA_BROWSER_EXECUTABLE"] if adapter.reply_only else [item.key for item in adapter.install_paths]),
        **executor_settings.form_capabilities(adapter, available=available, backend=key),
        "dependenciesReady": available,
    }


def _picker_state(backend: str | None = None) -> dict:
    keys = backend_scope()
    targets = keys if backend is None else backend_scope(backend)
    queue_snapshot = dispatch_queue.snapshot()
    readiness = [{"id": name, **rd}
                 for name, _, rd in executor_readiness.all_backend_readiness(queue_snapshot, backends=targets)]
    executors = [_executor_row(key) for key in targets]
    return {
        "readiness": readiness,
        "backends": keys,
        **runtime_config.host_identity(),
        "executors": executors,
        "sessionAllowed": session_access.read_allowed(),
        "queue": queue_snapshot,
    }


def _picker_call(handler, args: dict) -> dict:
    try:
        return handler(args)
    except _ToolError as exc:
        return {"error": exc.code, "detail": exc.detail, "isError": True, **(exc.extra or {})}


def _tool_executor_settings(args: dict) -> dict:
    return executor_settings.configure(_catalog_backend(args), args)


def _tool_quota_test(args: dict) -> dict:
    return executor_settings.quota_test(_catalog_backend(args), require(args, "account"))


def _tool_quota_refresh_all(args: dict) -> dict:
    return executor_settings.quota_refresh_all(_catalog_backend(args))


def _tool_account_refresh_token(args: dict) -> dict:
    return executor_settings.refresh_account_token(_catalog_backend(args), require(args, "account"))


def _picker_start_browser(args: dict) -> dict:
    from butler_lib.dispatch_contract import DIRECT_WEB_BACKENDS

    route = backend_name(args.get("backend"))
    if route not in DIRECT_WEB_BACKENDS:
        raise ValueError("仅网页执行者可以打开浏览器")
    if os.name != "nt":
        raise ValueError("外部浏览器启动目前仅支持 Windows")
    from butler_lib.install_paths import saved_paths
    from butler_lib.web_browser import transport

    info = setup_probe.BROWSER_EXE.inspect(saved_paths())
    exe = Path(info.get("value") or "")
    if not info.get("verified") or not exe.is_file() or exe.name.lower() not in ("chrome.exe", "msedge.exe"):
        raise ValueError("尚未找到 Chrome 或 Edge，请点击左侧文件夹指定浏览器安装目录")
    profile = browser_profile.PROFILE_DIR
    profile.mkdir(parents=True, exist_ok=True)
    mismatch = browser_profile.conflict(exe, profile)
    if mismatch:
        raise ValueError(mismatch)
    browser_profile.claim(profile, exe)
    port = transport.debug_port()
    site_url = get_backend(route).site_url
    was_ready = transport.browser_ready()
    cmd = [str(exe), f"--remote-debugging-port={port}", f"--user-data-dir={profile}", "--no-first-run", site_url]
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        process = subprocess.Popen(
            cmd,
            shell=False,
            cwd=str(exe.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    except OSError as error:
        raise ValueError(f"外部浏览器启动失败：{error}") from error
    connected = True if was_ready else _wait_browser_ready(transport)
    if not connected and process.poll() is not None:
        raise ValueError(
            "该专属档案已有浏览器窗口在运行但未开启调试端口。"
            "请先关闭占用 ~/.guanjia-browser 的浏览器窗口，再点击「打开浏览器」重试"
        )
    hint = None if connected else "浏览器已启动但调试端口未就绪：若已有该档案的旧窗口，请先关闭后重试"
    return {
        "started": True,
        "openedExternal": True,
        "connected": connected,
        "pid": process.pid,
        "port": port,
        **({"hint": hint} if hint else {}),
    }


def _set_queue_config(values: dict) -> dict:
    patch = values.get("patch")
    if not isinstance(patch, dict):
        raise ValueError("patch 必须是 JSON object")
    return dispatch_queue.set_config(patch)


def _reset_queue_account(values: dict) -> dict:
    backend, account = values.get("backend"), values.get("account")
    if not isinstance(backend, str) or not backend or not isinstance(account, str) or not account:
        raise ValueError("请提供有效的执行者与账号")
    return dispatch_queue.reset_account(backend, account)


_LIVE_TEXT_LIMIT = 16_000
_LIVE_DIFF_LIMIT = 24_000


def _launcher_path() -> Path | None:
    candidate = Path(__file__).resolve().parents[2] / "bin" / "launch_mcp.py"
    return candidate if candidate.is_file() else None


def _tail_chars(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[-limit:], True


def _read_text_tail(path: Path, limit: int) -> tuple[str, bool]:
    try:
        size = path.stat().st_size
        read_window = max(limit * 4, 65_536)
        with path.open("rb") as fh:
            if size > read_window:
                fh.seek(size - read_window)
                raw = fh.read().decode("utf-8", errors="replace")
                return raw[-limit:], True
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return "", False
    return _tail_chars(raw, limit)


def _is_ignored_nongit_rel(rel_posix: str) -> bool:
    parts = Path(rel_posix).parts
    if any(p in workcopy._INTERNAL_IGNORE_DIRS or p.startswith(".butler-workflow") for p in parts):
        return True
    low = rel_posix.lower()
    return low.endswith((".pyc", ".pyo"))


def _live_workcopy_git(order: dict, run_id: str, *, include_diff: bool = True) -> dict | None:
    task_id = order.get("managedSessionId") or run_id
    if not isinstance(task_id, str) or not task_id:
        return None
    ws_dir = runtime_config.data_dir() / "workcopies" / task_id
    task_dir = ws_dir / "task"
    if not task_dir.is_dir():
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    is_git_wt = (task_dir / ".git").exists()
    objects_dir = ws_dir / "objects.git"
    baseline_file = ws_dir / "baseline"
    base_index = ws_dir / "base.index"
    baseline = ""
    if baseline_file.is_file():
        baseline = baseline_file.read_text(encoding="ascii", errors="ignore").strip()

    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    path_tail: list[str] = []
    if is_git_wt:
        ref = baseline or "HEAD"
        base_cmd = ["git", "--no-optional-locks", "-C", str(task_dir)]
        path_tail = ["--", *workcopy._GIT_PATHS]
        untracked_args = ["ls-files", "--others", "--exclude-standard", *path_tail]
        kind = "git"
    elif objects_dir.is_dir() and baseline and base_index.is_file():
        ref = baseline
        env["GIT_INDEX_FILE"] = str(base_index)
        base_cmd = [
            "git", "--no-optional-locks",
            f"--git-dir={objects_dir}",
            f"--work-tree={task_dir}",
            "-c", "core.autocrlf=false",
        ]
        untracked_args = ["ls-files", "--others"]
        kind = "non_git"
    else:
        return None

    out = {
        "kind": kind,
        "dir": str(task_dir),
        "status": "",
        "files": [],
        "changedCount": 0,
        "diffStat": "",
        "diff": "",
        "diffTruncated": False,
        "diffLoaded": bool(include_diff),
        "error": None,
    }
    errors: list[str] = []

    def _run(git_args: list[str]) -> str | None:
        try:
            proc = subprocess.run(
                [*base_cmd, *git_args],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=3, creationflags=flags, env=env,
            )
            if proc.returncode == 0:
                return proc.stdout
            if proc.stderr.strip():
                errors.append(f"{git_args[0]}: {proc.stderr.strip()[:120]}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{git_args[0]}: {type(exc).__name__}")
        return None

    status_lines: list[str] = []
    files: list[str] = []
    seen_files: set[str] = set()
    ns_out = _run(["diff", "--name-status", "--no-ext-diff", "--no-textconv", ref, *path_tail])
    if ns_out:
        for raw_line in ns_out.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split("\t")
            code = parts[0]
            rel = parts[-1]
            if kind == "non_git" and _is_ignored_nongit_rel(rel):
                continue
            status_lines.append(f"{code} {rel}")
            if rel not in seen_files:
                seen_files.add(rel)
                files.append(rel)

    untracked_out = _run(untracked_args)
    if untracked_out:
        for raw_line in untracked_out.splitlines():
            rel = raw_line.strip()
            if not rel or rel in seen_files:
                continue
            if kind == "non_git" and _is_ignored_nongit_rel(rel):
                continue
            seen_files.add(rel)
            files.append(rel)
            status_lines.append(f"A {rel}")

    out["files"] = files[:200]
    out["changedCount"] = len(files)
    out["status"], _ = _tail_chars("\n".join(status_lines), 4000)

    if include_diff:
        stat_out = _run(["diff", "--stat", "--no-ext-diff", "--no-textconv", ref, *path_tail])
        if stat_out is not None:
            out["diffStat"], _ = _tail_chars(stat_out.strip(), 4000)
        diff_out = _run(["diff", "--no-ext-diff", "--no-textconv", "--no-color", ref, *path_tail])
        if diff_out is not None:
            out["diff"], out["diffTruncated"] = _tail_chars(diff_out.strip(), _LIVE_DIFF_LIMIT)

    if errors:
        out["error"] = "；".join(errors)
    return out


def _panel_runs_live(_values: dict) -> dict:
    now = time.time()
    live_rows = runs_store.list_runs(states=runs_store.LIVE_STATES, limit=50)
    done_rows = runs_store.list_runs(states=runs_store.TERMINAL_STATES, limit=20)
    items = []
    for row in (*live_rows, *done_rows):
        obs = runs_store.observation(row, now=now)
        meta = runs_store.decode(row["result_meta_json"]) or {}
        ws = meta.get("workspace") if isinstance(meta.get("workspace"), dict) else {}
        start = row["started_at"] or row["created_at"]
        end = row["finished_at"] or now
        goal_text = " ".join(str(row["goal"] or "").split())
        items.append({
            "runId": row["run_id"],
            "state": row["state"],
            "backend": row["backend"] or "",
            "account": row["account"] or "",
            "model": row["model"] or "",
            "cwd": row["cwd"] or "",
            "goal": (goal_text[:159] + "…") if len(goal_text) > 160 else goal_text,
            "createdAt": row["created_at"],
            "startedAt": row["started_at"],
            "finishedAt": row["finished_at"],
            "elapsedSeconds": max(0, int(end - start)) if start else 0,
            "quietSeconds": obs["quietSeconds"],
            "stalled": obs["stalled"],
            "accepted": None if row["finished_at"] is None else bool(row["accepted"]),
            "errorCode": row["error_code"],
            "deliveryState": ws.get("state"),
            "changedCount": len(ws.get("changedFiles") or []) if ws else 0,
        })
    return {
        "items": items,
        "liveCount": len(live_rows),
        "updatedAt": now,
    }


def _panel_run_detail(values: dict) -> dict:
    run_id = values.get("runId")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("缺少有效的 runId")
    run_id = run_id.strip()
    row = runs_store.get(run_id)
    if row is None:
        raise ValueError(f"未找到任务：{run_id}")
    now = time.time()
    obs = runs_store.observation(row, now=now)
    order = runs_store.order_of(row)
    run_dir = runs_store.directory(row)
    start = row["started_at"] or row["created_at"]
    end = row["finished_at"] or now
    is_live = row["finished_at"] is None
    include_diff = values.get("includeDiff", True) is not False
    if is_live:
        preview, read_err = read_native_reply_preview(run_dir)
        reply_total = len(preview)
        reply_tail, reply_truncated = _tail_chars(preview, _LIVE_TEXT_LIMIT)
        live_git = _live_workcopy_git(order, run_id, include_diff=include_diff)
        workspace = None
        diff_text, diff_truncated = "", False
        conflict_text, conflict_truncated = "", False
        checks = []
    else:
        read_err = None
        raw_reply = str(row["reply"] or "")
        reply_total = len(raw_reply)
        reply_tail, reply_truncated = _tail_chars(raw_reply, _LIVE_TEXT_LIMIT)
        live_git = None
        meta = runs_store.decode(row["result_meta_json"]) or {}
        ws = meta.get("workspace") if isinstance(meta.get("workspace"), dict) else None
        workspace = (
            {
                "state": ws.get("state"),
                "taskSummary": ws.get("taskSummary") or "",
                "changedFiles": list(ws.get("changedFiles") or []),
                "conflictFiles": list(ws.get("conflictFiles") or []),
                "hasConflictDiff": bool(ws.get("conflictDiffFile")),
            }
            if ws
            else None
        )
        if include_diff:
            diff_text, diff_truncated = (
                _read_text_tail(Path(ws["taskDiffFile"]), _LIVE_DIFF_LIMIT)
                if ws and ws.get("taskDiffFile")
                else ("", False)
            )
            conflict_text, conflict_truncated = (
                _read_text_tail(Path(ws["conflictDiffFile"]), _LIVE_DIFF_LIMIT)
                if ws and ws.get("conflictDiffFile")
                else ("", False)
            )
        else:
            diff_text, diff_truncated = "", False
            conflict_text, conflict_truncated = "", False
        acc = runs_store.decode(row["acceptance_json"]) or {}
        checks = [
            {"name": c.get("name"), "pass": bool(c.get("pass")), "detail": str(c.get("detail") or "")}
            for c in (acc.get("checks") or [])
            if isinstance(c, dict)
        ]
    return {
        "runId": row["run_id"],
        "state": row["state"],
        "backend": row["backend"] or "",
        "account": row["account"] or "",
        "model": row["model"] or "",
        "cwd": row["cwd"] or "",
        "goal": str(row["goal"] or ""),
        "elapsedSeconds": max(0, int(end - start)) if start else 0,
        "quietSeconds": obs["quietSeconds"],
        "stalled": obs["stalled"],
        "progress": obs["detail"] if is_live else None,
        "accepted": None if is_live else bool(row["accepted"]),
        "errorCode": row["error_code"],
        "reply": reply_tail,
        "replyChars": reply_total,
        "replyTruncated": reply_truncated,
        "replyReadError": read_err,
        "isLive": is_live,
        "liveGit": live_git,
        "workspace": workspace,
        "diff": diff_text,
        "diffTruncated": diff_truncated,
        "conflictDiff": conflict_text,
        "conflictDiffTruncated": conflict_truncated,
        "diffLoaded": bool(include_diff),
        "checks": checks,
    }


def _panel_hosts(_values: dict) -> dict:
    return {"hosts": host_links.list_hosts()}


def _panel_host_toggle(values: dict) -> dict:
    host_id = values.get("hostId")
    enabled = values.get("enabled")
    if not isinstance(host_id, str) or not host_id.strip():
        raise ValueError("缺少有效的 hostId")
    if type(enabled) is not bool:
        raise ValueError("enabled 必须是布尔值")
    return host_links.set_host_enabled(host_id.strip(), enabled, launcher=_launcher_path())


def _panel_create_shortcut(_values: dict) -> dict:
    from . import mcp_server

    try:
        return mcp_server.create_desktop_shortcut(_launcher_path())
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc


def picker_actions(ctx: McpContext) -> dict:
    return {
        "init": lambda values: _picker_state(values.get("backend")),
        "models": lambda values: _picker_call(_tool_models, values),
        "settings": lambda values: _picker_call(_tool_executor_settings, values),
        "probe": lambda values: _picker_call(_tool_probe, values),
        "manual-path": lambda values: setup_probe.manual_paths(values.get("overrides", {})),
        "browser-start": _picker_start_browser,
        "session-access": _save_session_access,
        "account": _edit_account,
        "account-refresh-token": lambda values: _picker_call(_tool_account_refresh_token, values),
        "quota-test": lambda values: _picker_call(_tool_quota_test, values),
        "quota-refresh-all": lambda values: _picker_call(_tool_quota_refresh_all, values),
        "login": lambda values: _account_login(ctx, values),
        "queue-snapshot": lambda _values: dispatch_queue.snapshot(),
        "queue-set-config": _set_queue_config,
        "queue-reset-account": _reset_queue_account,
        "hosts": _panel_hosts,
        "host-toggle": _panel_host_toggle,
        "runs-live": _panel_runs_live,
        "run-detail": _panel_run_detail,
        "create-shortcut": _panel_create_shortcut,
    }


def ensure_panel(ctx: McpContext):
    with ctx.picker_start_lock:
        with ctx.local_picker_lock:
            picker = ctx.local_picker
        if picker is None or picker.key is None:
            picker, reused = LocalPicker.attach_or_create(ctx.picker_page, picker_actions(ctx))
            if reused:
                sys.stderr.write(f"已有健康的管家面板在 {picker.url} 运行，复用\n")
            else:
                with ctx.local_picker_lock:
                    ctx.local_picker = picker
        return picker


def _tool_panel(ctx: McpContext, args: dict) -> dict:
    picker = ensure_panel(ctx)
    open_browser = args.get("openBrowser", True)
    if type(open_browser) is not bool:
        raise _ToolError("E_BAD_PANEL_ARGS", "openBrowser 必须是布尔值")
    if not open_browser or os.environ.get("GUANJIA_PANEL_NO_OPEN") == "1":
        return {"panelUrl": picker.url, "opened": False}
    result = open_panel_app(picker.url)
    return {"panelUrl": picker.url, **result}


def _tool_probe(args: dict) -> dict:
    apply = args.get("apply", False)
    if not isinstance(apply, bool):
        raise _ToolError("E_BAD_PROBE_MODE", "apply 必须为 true 或 false")
    backend = args.get("backend")
    if backend is not None:
        normalized = backend_name(backend)
        if normalized is None:
            raise _ToolError("E_BAD_BACKEND", "未知执行者")
        backend = normalized
    result = setup_probe.run(apply=apply, backend=backend)
    key = backend_name(backend) if backend is not None else None
    if not isinstance(result, dict):
        return result
    keys = [key] if key else sorted(REGISTRY)
    return {**result, "capabilities": {name: _capability_block(name) for name in keys}}
