# -*- coding: utf-8 -*-
"""Host identity, storage root, and per-session host context."""
from __future__ import annotations

import os
import time
from pathlib import Path

_CLIENT_NAMES = {
    "qoder cn": "qoder_cn",
    "qodercn": "qoder_cn",
    "qoderwork cn": "qoderwork_cn",
    "qoderworkcn": "qoderwork_cn",
    "qoderwork": "qoderwork_cn",
    "qoderclicn": "qoderwork_cn",
    "workbuddy": "workbuddy",
    "workbuddy ai": "workbuddy_ai",
    "workbuddyai": "workbuddy_ai",
    "codebuddy": "workbuddy",
    "antigravity": "antigravity",
    "zcode": "zcode",
    "miaoshou": "miaoshou",
    "catpaw": "miaoshou",
    "catpaw cli": "miaoshou",
}
_CLIENT_PREFIXES = (
    ("qoderwork", "qoderwork_cn"),
    ("workbuddy ai", "workbuddy_ai"),
    ("workbuddyai", "workbuddy_ai"),
    ("workbuddy", "workbuddy"),
    ("codebuddy", "workbuddy"),
    ("qoder cn", "qoder_cn"),
    ("qodercn", "qoder_cn"),
    ("catpaw", "miaoshou"),
    ("miaoshou", "miaoshou"),
    ("antigravity", "antigravity"),
    ("zcode", "zcode"),
)
_AMBIGUOUS_QODER_NAMES = frozenset({"qoder", "qodercli", "qodercli sdk bridge"})
_reported_host: str | None = None

HOST_CONTEXT_MAX_SESSIONS = 8
HOST_CONTEXT_FRESH_SECONDS = 300.0
_HOST_CONTEXT_REFRESH_SECONDS = 20.0


def _host_from_env() -> str | None:
    for var in ("QODER_PRODUCT_ID", "QODER_BUSINESS_PRODUCT"):
        raw = os.environ.get(var, "").strip().casefold()
        if not raw:
            continue
        if "qoderwork" in raw:
            return "qoderwork_cn"
        if "cn" in raw:
            return "qoder_cn"
        if "qoder" in raw:
            return "qoder"
    for var in ("QODER_PLUGIN_ROOT", "QODER_PLUGIN_DATA", "CLAUDE_PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA"):
        raw = os.environ.get(var, "").strip().casefold()
        if not raw:
            continue
        parts = {part.strip(".") for part in raw.replace("\\", "/").split("/") if part}
        if "qoderwork-cn" in parts or "qoderwork" in parts:
            return "qoderwork_cn"
        if "qoder-cn" in parts or "qodercn" in parts:
            return "qoder_cn"
        if "qoder" in parts:
            return "qoder"
        if "workbuddy" in parts:
            return "workbuddy"
        if "zcode" in parts:
            return "zcode"
        if "catpaw" in parts or "miaoshou" in parts:
            return "miaoshou"
    if os.environ.get("ZCODE_PLUGIN_ROOT", "").strip():
        return "zcode"
    return None


def _match_client_name(key: str) -> str | None:
    if not key:
        return None
    if exact := _CLIENT_NAMES.get(key):
        return exact
    for prefix, host in _CLIENT_PREFIXES:
        if key == prefix or key.startswith(prefix + " "):
            return host
    if key in _AMBIGUOUS_QODER_NAMES or key.startswith("qodercli "):
        return _host_from_env() or ("qoder_cn" if "cli" in key else "qoder")
    return None


def observe_client(info) -> None:
    global _reported_host
    name = info.get("name") if isinstance(info, dict) else None
    key = " ".join(name.casefold().replace("-", " ").replace("_", " ").split()) if isinstance(name, str) else ""
    _reported_host = _match_client_name(key)


def host_identity() -> dict:
    configured = os.environ.get("GUANJIA_HOST", "").strip()
    if configured and configured != "auto":
        return {"host": configured, "hostSource": "launcher"}
    if _reported_host:
        return {"host": _reported_host, "hostSource": "mcp_client"}
    if env_host := _host_from_env():
        return {"host": env_host, "hostSource": "launcher_env"}
    return {"host": "standalone", "hostSource": "unknown"}


def host_id() -> str:
    return host_identity()["host"]


def data_dir() -> Path:
    configured = os.environ.get("GUANJIA_DATA_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path.home() / ".guanjia"


def runs_root() -> Path:
    configured = os.environ.get("GUANJIA_RUNS_ROOT", "").strip()
    return Path(configured).expanduser().resolve() if configured else data_dir() / "runs"


def completion_watchdog_seconds() -> int:
    """Reminder interval for completion watchers."""
    try:
        seconds = int(os.environ.get("GUANJIA_WATCHDOG_SECONDS", "").strip())
    except ValueError:
        return 7200
    return min(max(seconds, 60), 86400)


def panel_port(override: int | None = None) -> int:
    if override is not None:
        if type(override) is not int or not 0 <= override <= 65535:
            raise ValueError(f"端口必须是 0..65535 的整数，得到 {override!r}")
        return override
    raw = os.environ.get("GUANJIA_PICKER_PORT", "").strip()
    if not raw:
        return 18765
    try:
        port = int(raw)
    except ValueError as exc:
        raise ValueError(f"GUANJIA_PICKER_PORT 必须是整数端口，得到 {raw!r}") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"GUANJIA_PICKER_PORT 必须是 1..65535 的端口，得到 {raw!r}")
    return port


def panel_url(port: int | None = None) -> str:
    return f"http://127.0.0.1:{panel_port(port)}/"


def _valid_owner(owner) -> bool:
    return (
        isinstance(owner, str)
        and 1 <= len(owner) <= 200
        and all(ch.isalnum() or ch in "-_:" for ch in owner)
    )


def _norm_path(value) -> str:
    try:
        return os.path.normcase(os.path.normpath(str(value)))
    except (TypeError, ValueError):
        return ""


def _clean_record(cwd_raw) -> dict:
    if isinstance(cwd_raw, str) and cwd_raw.strip() and Path(cwd_raw).is_absolute():
        return {"cwd": cwd_raw}
    return {}


def host_context(owner_session_id=None, cwd_hint=None) -> dict:
    from . import db

    base = data_dir()
    with db.connect(base) as conn:
        if owner_session_id is not None:
            if not _valid_owner(owner_session_id):
                return {}
            row = conn.execute(
                "SELECT cwd FROM host_contexts WHERE owner_session_id = ?",
                (owner_session_id,),
            ).fetchone()
            if row is None:
                return {}
            return {"ownerSessionId": owner_session_id, **_clean_record(row["cwd"])}
        rows = conn.execute(
            "SELECT owner_session_id, cwd, updated_at FROM host_contexts ORDER BY updated_at DESC"
        ).fetchall()

    entries = [
        (row["owner_session_id"], _clean_record(row["cwd"]), float(row["updated_at"] or 0.0))
        for row in rows
    ]
    if not entries:
        return {}
    if cwd_hint:
        hint = _norm_path(cwd_hint)
        if hint:
            matches = [
                item
                for item in entries
                if isinstance(item[1].get("cwd"), str) and _norm_path(item[1]["cwd"]) == hint
            ]
            if matches:
                entries = matches
    if len(entries) == 1:
        sid, rec, _ = entries[0]
        return {"ownerSessionId": sid, **rec}
    now = time.time()
    fresh = [item for item in entries if item[2] and now - item[2] <= HOST_CONTEXT_FRESH_SECONDS]
    if len(fresh) == 1:
        sid, rec, _ = fresh[0]
        return {"ownerSessionId": sid, **rec}
    answer = {"ambiguous": True, "candidateCount": len(entries), "freshCount": len(fresh)}
    cwds = {item[1]["cwd"] for item in entries if isinstance(item[1].get("cwd"), str)}
    if len(cwds) == 1:
        answer["cwd"] = cwds.pop()
    return answer


def save_host_context(owner_session_id, cwd) -> None:
    from . import db

    if not _valid_owner(owner_session_id):
        return
    clean_cwd = str(Path(cwd)) if isinstance(cwd, str) and cwd.strip() and Path(cwd).is_absolute() else None
    now = time.time()
    with db.connect() as conn:
        row = conn.execute(
            "SELECT cwd, updated_at FROM host_contexts WHERE owner_session_id = ?", (owner_session_id,)
        ).fetchone()
        if row is not None and row["cwd"] == clean_cwd and now - row["updated_at"] < _HOST_CONTEXT_REFRESH_SECONDS:
            return

    with db.transaction() as conn:
        result = conn.execute(
            """INSERT INTO host_contexts (owner_session_id, cwd, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(owner_session_id) DO UPDATE SET cwd = excluded.cwd,
                   updated_at = excluded.updated_at
               WHERE host_contexts.cwd IS NOT excluded.cwd OR host_contexts.updated_at <= ?""",
            (owner_session_id, clean_cwd, now, now - _HOST_CONTEXT_REFRESH_SECONDS),
        )
        if result.rowcount:
            conn.execute(
                """DELETE FROM host_contexts WHERE owner_session_id NOT IN (
                       SELECT owner_session_id FROM host_contexts
                       ORDER BY updated_at DESC LIMIT ?
                   )""",
                (HOST_CONTEXT_MAX_SESSIONS,),
            )
