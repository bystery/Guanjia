"""Resolve the proxy shared by Antigravity CLI and quota requests."""
from __future__ import annotations

import os
from pathlib import Path
from urllib import request
from urllib.parse import urlsplit

from .install_paths import InstallPath

AGY_EXE = InstallPath("GUANJIA_AGY_EXE", str(
    Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "agy/bin/agy.exe"),
    commands=("agy",))

SOCKS_SCHEMES = frozenset({"socks", "socks4", "socks4a", "socks5", "socks5h"})
SOCKS_PROXY_MESSAGE = (
    "检测到 socks5 代理：Antigravity 的浏览器 OAuth 与 CLI 仅支持 HTTP/HTTPS 代理，"
    "socks 代理会使授权请求失败，请改用 HTTP 代理或关闭代理后重试。")


def _configured() -> str | None:
    configured = os.environ.get("GUANJIA_AGY_PROXY", "").strip()
    inherited = request.getproxies_environment()
    system = getattr(request, "getproxies_registry", lambda: {})()
    for value in (configured, inherited.get("https") or inherited.get("http") or inherited.get("all"),
                  system.get("https") or system.get("http")):
        if not value or not value.strip():
            continue
        raw = value.strip()
        return raw if "://" in raw else "http://" + raw
    return None


def proxy() -> str | None:
    """HTTP/HTTPS 代理 URL；socks 代理返回 None，由 proxy_error 给出清晰提示。"""
    value = _configured()
    if not value:
        return None
    parsed = urlsplit(value)
    if (parsed.scheme.lower() in ("http", "https") and parsed.hostname
            and not parsed.path.strip("/")):
        return value
    return None


def proxy_error() -> str | None:
    """socks 代理不被 OAuth/CLI 的 HTTP 栈支持时，返回可直接展示的提示。"""
    value = _configured()
    if value and urlsplit(value).scheme.lower() in SOCKS_SCHEMES:
        return SOCKS_PROXY_MESSAGE
    return None
