"""专用浏览器档案（~/.guanjia-browser）的品牌归属。

Chrome 与 Edge 在 Windows 下的 os_crypt 密钥互不兼容：同一档案被两个浏览器
交替打开会让已存 Cookie 全部解密失败。品牌证据按优先级取本工具写入的
marker，其次 Chromium 原生 "Last Browser"（UTF-16LE 可执行路径）。
"""
from __future__ import annotations

import json
from pathlib import Path

from .storage import write_json

PROFILE_DIR = Path.home() / ".guanjia-browser"
MARKER_NAME = "guanjia-browser-brand.json"
_EXECUTABLE_BRANDS = {"chrome.exe": "chrome", "msedge.exe": "edge"}
_LABELS = {"chrome": "Chrome", "edge": "Edge"}


def brand_of(executable) -> str | None:
    return _EXECUTABLE_BRANDS.get(Path(executable).name.lower())


def _marker_brand(profile: Path) -> str | None:
    try:
        data = json.loads((profile / MARKER_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    brand = data.get("brand") if isinstance(data, dict) else None
    return brand if brand in _LABELS else None


def _last_browser_brand(profile: Path) -> str | None:
    """Chromium 在档案根写的 Last Browser 是可执行路径（UTF-16 带 BOM/填充）。"""
    try:
        raw = (profile / "Last Browser").read_bytes()
    except OSError:
        return None
    for encoding in ("utf-16", "utf-8"):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        brand = brand_of(text.strip("\x00\r\n "))
        if brand is not None:
            return brand
    return None


def recorded_brand(profile: Path | None = None) -> str | None:
    profile = Path(profile) if profile is not None else PROFILE_DIR
    return _marker_brand(profile) or _last_browser_brand(profile)


def conflict(executable, profile: Path | None = None) -> str | None:
    """选定浏览器与既有档案品牌不一致时返回可读原因；无证据/一致返回 None。"""
    profile = Path(profile) if profile is not None else PROFILE_DIR
    chosen = brand_of(executable)
    existing = recorded_brand(profile)
    if chosen is None or existing is None or chosen == existing:
        return None
    return ("专属档案 %s 由 %s 创建，当前选定的是 %s；两套浏览器 Cookie 加密密钥"
            "不互通，混用会让已登录会话全部失效（E_BROWSER_PROFILE_BRAND_MISMATCH）"
            % (profile, _LABELS[existing], _LABELS[chosen]))


def claim(profile: Path, executable) -> None:
    """记录本轮启动的档案品牌（marker 优先于 Chromium 原生文件）。"""
    brand = brand_of(executable)
    if brand is None:
        return
    write_json(Path(profile) / MARKER_NAME,
               {"brand": brand, "executable": str(executable)})
