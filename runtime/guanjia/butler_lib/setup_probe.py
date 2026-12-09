# -*- coding: utf-8 -*-
"""Application-level setup shared by the first MCP connection and the picker."""
from __future__ import annotations

from pathlib import Path

from . import runtime_config
from .backend_runtime import NODE
from .backends import REGISTRY
from .install_paths import (
    InstallPath,
    _existing,
    _version_sort_key,
    probe,
    save_detected_paths,
    windows_install_candidates,
)

BROWSER_EXE = InstallPath(
    "GUANJIA_BROWSER_EXECUTABLE",
    "",
    commands=("chrome", "msedge"),
    candidates=(
        *windows_install_candidates("Google/Chrome", "Application/chrome.exe"),
        *windows_install_candidates("Microsoft/Edge", "Application/msedge.exe"),
    ),
)


def manual_paths(overrides: dict) -> dict:
    if not isinstance(overrides, dict) or not overrides:
        raise ValueError("请指定有效安装路径")
    settings = {NODE.key: NODE, BROWSER_EXE.key: BROWSER_EXE}
    for adapter in REGISTRY.values():
        settings.update((item.key, item) for item in adapter.install_paths)
    verified = {}
    for key, value in overrides.items():
        if key not in settings or not isinstance(value, str) or len(value) > 4096:
            raise ValueError("不是支持的配置项，或安装路径值无效")
        candidate = value.strip().strip('"')
        resolved = _existing(candidate)
        if not resolved:
            root = Path(candidate).expanduser()
            if not root.is_absolute() or not root.is_dir():
                raise ValueError("安装路径不存在；请选择安装根目录或可执行文件")
            spec = settings[key]
            default = Path(spec.default)
            relative = [default] if spec.default and not default.is_absolute() else []
            if spec.windows_product:
                relative.append(Path(spec.windows_product[1]))
            names = [
                *(path.name for path in relative),
                *(path.name for path in spec.candidates),
                *(name + ".exe" if not Path(name).suffix else name for name in spec.commands),
            ]
            if key == BROWSER_EXE.key:
                relative.extend((Path("Application/chrome.exe"), Path("Application/msedge.exe")))
                names = ["chrome.exe", "msedge.exe"]
            subdirs = ["", "bin", "Application", "app", "current", "resources", "resources/bin", "dist", "versions/current"]
            for vbase in ("versions", ".qoder-versions"):
                vdir = root / vbase
                if vdir.is_dir():
                    for ver in sorted((p for p in vdir.iterdir() if p.is_dir()), key=_version_sort_key, reverse=True):
                        subdirs.append(f"{vbase}/{ver.name}")
            paths = [*relative, *(Path(subdir) / name for subdir in subdirs for name in names)]
            resolved = next((found for path in dict.fromkeys(paths)
                             if (found := _existing(str(root / path)))), None)
            if not resolved:
                raise ValueError("安装根目录中未找到对应程序，请直接选择可执行文件或其所在目录")
        if key == BROWSER_EXE.key and Path(resolved).name.lower() not in ("chrome.exe", "msedge.exe"):
            raise ValueError("请选择 Chrome 或 Edge 浏览器可执行文件")
        verified[key] = resolved
    save_detected_paths(verified)
    return {"manualChanged": sorted(verified)}


def run(*, apply: bool = False, backend: str | None = None) -> dict:
    if backend is not None and backend not in REGISTRY:
        raise ValueError("未知执行者")
    if backend is None:
        settings = {NODE.key: NODE, BROWSER_EXE.key: BROWSER_EXE}
        adapters = REGISTRY.values()
    else:
        target = REGISTRY[backend]
        settings = {BROWSER_EXE.key: BROWSER_EXE} if target.reply_only else {NODE.key: NODE}
        adapters = (target,)
    for item in adapters:
        settings.update((entry.key, entry) for entry in item.install_paths)
    return {**runtime_config.host_identity(), **probe(tuple(settings.values()), apply=apply)}
