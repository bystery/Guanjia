# -*- coding: utf-8 -*-
"""Single source of truth for assembling and parameterizing the panel HTML."""
from __future__ import annotations

import json
import os
import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

PANEL_JS_PARTS = (
    "api.js",
    "queue.js",
    "models.js",
    "accounts.js",
    "login.js",
    "sidebar.js",
    "live.js",
    "main.js",
)


def app_version() -> str:
    configured = os.environ.get("GUANJIA_VERSION", "").strip()
    if configured:
        return configured
    parents = Path(__file__).resolve().parents
    if len(parents) > 3:
        pyproject = parents[3] / "pyproject.toml"
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            if data.get("project", {}).get("name") == "guanjia":
                return str(data["project"]["version"])
        except (FileNotFoundError, OSError, KeyError, ValueError):
            pass
    try:
        return version("guanjia")
    except PackageNotFoundError:
        return "dev"


def default_panel_entry() -> Path:
    here = Path(__file__).resolve()
    repo_candidate = here.parents[2] / "mcp" / "panel" / "index.html"
    if repo_candidate.is_file():
        return repo_candidate
    return here.parents[1] / "runtime" / "mcp" / "panel" / "index.html"


def panel_js_paths(entry: Path) -> list[Path]:
    return [entry.with_name(name) for name in PANEL_JS_PARTS]


def render_panel_html(
    page: Path | None = None,
    *,
    version: str | None = None,
    key: str | None = None,
) -> str:
    entry = Path(page) if page is not None else default_panel_entry()
    if entry.is_dir():
        entry = entry / "index.html"
    html = entry.read_text(encoding="utf-8-sig")
    if entry.name == "index.html":
        css_path = entry.with_name("panel.css")
        if css_path.is_file():
            html = html.replace("/* __GUANJIA_PANEL_CSS__ */", css_path.read_text(encoding="utf-8-sig"))
        js_paths = panel_js_paths(entry)
        if js_paths and all(path.is_file() for path in js_paths):
            bundled_js = "\n".join(path.read_text(encoding="utf-8-sig") for path in js_paths)
            html = html.replace("/* __GUANJIA_PANEL_JS__ */", bundled_js)
    ver = version if version is not None else app_version()
    html = html.replace('"__GUANJIA_APP_VERSION__"', json.dumps(ver))
    if key is not None:
        html = html.replace('"__GUANJIA_PANEL_KEY__"', json.dumps(key))
    return html


def render_panel_bytes(
    page: Path | None = None,
    *,
    version: str | None = None,
    key: str | None = None,
) -> bytes:
    return render_panel_html(page, version=version, key=key).encode("utf-8")
