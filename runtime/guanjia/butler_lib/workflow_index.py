"""Project workflow pointers shared by MCP and garbage collection."""
from __future__ import annotations

import json
import os
from pathlib import Path

from . import db

MAX_ENTRIES = 20
_PREFIX = "workflow.index:"


def _key(cwd: Path) -> str:
    return _PREFIX + os.path.normcase(str(Path(cwd).resolve()))


def read(cwd: Path) -> list | None:
    with db.connect() as conn:
        items = db.read_kv(conn, _key(cwd))
    return None if items is None else [item for item in items if isinstance(item, dict)]


def add(cwd: Path, entry: dict) -> None:
    with db.transaction() as conn:
        items = db.read_kv(conn, _key(cwd))
        remaining = [
            item for item in items or []
            if not isinstance(item, dict) or item.get("workflowId") != entry["workflowId"]
        ]
        db.write_kv(conn, _key(cwd), [entry, *remaining])


def entries() -> list[tuple[Path, dict]]:
    with db.connect() as conn:
        return [
            (Path(row["key"][len(_PREFIX):]), item)
            for row in conn.execute(
                "SELECT key, value_json FROM kv_settings WHERE key LIKE ?", (_PREFIX + "%",)
            )
            for item in json.loads(row["value_json"])
            if isinstance(item, dict)
        ]


def projects() -> list[Path]:
    with db.connect() as conn:
        return [
            Path(row["key"][len(_PREFIX):])
            for row in conn.execute("SELECT key FROM kv_settings WHERE key LIKE ?", (_PREFIX + "%",))
        ]


def prune(cwd: Path, filter_items, *, dry_run: bool) -> tuple[list, list] | None:
    with db.connect(write=not dry_run) as conn:
        items = db.read_kv(conn, _key(cwd))
        if items is None:
            return None
        keep, dropped = filter_items(items)
        if not dry_run and dropped:
            db.write_kv(conn, _key(cwd), keep)
        return keep, dropped
