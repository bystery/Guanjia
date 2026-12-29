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
    "codex": "codex",
    "cursor": "cursor",
    "vscode": "vscode",
    "visual studio code": "vscode",
    "code": "vscode",
    "trae cn": "trae_cn",
    "traecn": "trae_cn",
    "trae": "trae_cn",
    "claude": "claude",
    "claude code": "claude",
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
    ("codex", "codex"),
    ("cursor", "cursor"),
    ("visual studio code", "vscode"),
    ("vscode", "vscode"),
    ("trae cn", "trae_cn"),
    ("trae", "trae_cn"),
    ("claude", "claude"),
)
_AMBIGUOUS_QODER_NAMES = frozenset({"qoder", "qodercli", "qodercli sdk bridge"})
_reported_host: str | None = None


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

