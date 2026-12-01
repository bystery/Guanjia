"""Project workflow pointers shared by MCP and garbage collection."""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import db

MAX_ENTRIES = 20
_PREFIX = "workflow.index:"
_LEGACY_NAME = ".butler-workflow-index.json"


def _key(cwd: Path) -> str:
    return _PREFIX + os.path.normcase(str(Path(cwd).resolve()))


def _read(conn, cwd: Path) -> tuple[list | None, bool]:
    items = db.read_kv(conn, _key(cwd))
    if items is not None:
        return items, False
    legacy = Path(cwd) / _LEGACY_NAME
    try:
        data = json.loads(legacy.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None, False
    if not isinstance(data, dict) or not isinstance(data.get("workflows"), list):
        raise ValueError(f"{legacy} 的 workflows 必须为数组")
    return data["workflows"], True


def read(cwd: Path) -> list | None:
    with db.connect() as conn:
        items, legacy = _read(conn, cwd)
    if legacy:
        with db.transaction() as conn:
            items, legacy = _read(conn, cwd)
            if legacy:
                db.write_kv(conn, _key(cwd), items)
    return None if items is None else [item for item in items if isinstance(item, dict)]


def add(cwd: Path, entry: dict) -> None:
    with db.transaction() as conn:
        items, _ = _read(conn, cwd)
        remaining = [
            item for item in items or []
            if not isinstance(item, dict) or item.get("workflowId") != entry["workflowId"]
        ]
        db.write_kv(conn, _key(cwd), [entry, *remaining][:MAX_ENTRIES])


def projects() -> list[Path]:
    with db.connect() as conn:
        return [
            Path(row["key"][len(_PREFIX):])
            for row in conn.execute("SELECT key FROM kv_settings WHERE key LIKE ?", (_PREFIX + "%",))
        ]


def prune(cwd: Path, filter_items, *, dry_run: bool) -> tuple[list, list] | None:
    with db.connect(write=not dry_run) as conn:
        items, legacy = _read(conn, cwd)
        if items is None:
            return None
        keep, dropped = filter_items(items)
        if not dry_run and (legacy or dropped):
            db.write_kv(conn, _key(cwd), keep)
        return keep, dropped
