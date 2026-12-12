"""Index workflow locations in SQLite while keeping task state in the workflow directory."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from . import db, runs_store
from .fs_safety import is_link_or_junction
from .path_security import canonical_cwd, same_cwd
from .runs_schema import WORKFLOW_DDL
from .storage import STATE_FILENAME

MAX_ENTRIES = 20
_PREFIX = "workflow.index:"
CANCELLED_BEFORE_START = "E_CANCELLED_BEFORE_SEND"


def _project(cwd: Path) -> str:
    return canonical_cwd(cwd) or os.path.normcase(str(Path(cwd).resolve()))


def _key(cwd: Path) -> str:
    return _PREFIX + _project(cwd)


def state_path(cwd: Path, directory: Path) -> Path | None:
    path = directory / STATE_FILENAME
    if not same_cwd(directory.parent, cwd) or any(
        is_link_or_junction(target) for target in (directory, path)
    ):
        return None
    return path


def task_run_id(task: dict) -> str | None:
    return task.get("run_id")


def _register(conn, cwd: str, directory: Path, tasks: dict) -> None:
    rows = []
    for task_id, task in tasks.items():
        run_ids = {item["run_id"] for item in task.get("history", [])
                   if "status" in item and item.get("run_id")}
        if run_id := task_run_id(task):
            run_ids.add(run_id)
        rows.extend((rid, cwd, str(directory), task_id) for rid in run_ids)
    conn.executemany(
        "INSERT INTO workflow_task_locations (run_id, cwd, state_dir, task_id) VALUES (?, ?, ?, ?)", rows
    )


def migrate_locations(conn) -> None:
    """Upgrade existing indexes or backfill pre-index databases in the schema transaction."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(workflow_task_locations)")}
    for statement in WORKFLOW_DDL.split(";"):
        if statement.strip():
            conn.execute(statement)
    if columns:
        conn.execute("ALTER TABLE workflow_task_locations ADD COLUMN cancelled_at REAL")
        return
    for row in conn.execute(
        "SELECT key, value_json FROM kv_settings WHERE key GLOB ?", (_PREFIX + "*",)
    ).fetchall():
        cwd = row["key"][len(_PREFIX):]
        entries = _validated_entries(json.loads(row["value_json"]), row["key"])
        seen = set()
        for entry in entries:
            if not entry.get("stateDir"):
                raise ValueError(f"{row['key']} contains an entry without stateDir")
            directory = Path(entry["stateDir"])
            if directory in seen:
                continue
            seen.add(directory)
            path = state_path(Path(cwd), directory)
            if path is not None and path.is_file():
                state = json.loads(path.read_text(encoding="utf-8-sig"))
                _register(conn, cwd, directory, state["tasks"])
        if len(entries) > MAX_ENTRIES:
            db.write_kv(conn, row["key"], entries[:MAX_ENTRIES])


def _validated_entries(value, key: str) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(f"{key} must contain a JSON array of objects")
    return value


def read(cwd: Path) -> list | None:
    with db.connect() as conn:
        items = db.read_kv_list(conn, _key(cwd), db.MISSING)
    if items is db.MISSING:
        return None
    return _validated_entries(items, _key(cwd))


def add(cwd: Path, entry: dict, tasks: dict) -> None:
    project = _project(cwd)
    key = _PREFIX + project
    with db.transaction() as conn:
        items = db.read_kv_list(conn, key, db.MISSING)
        items = [] if items is db.MISSING else _validated_entries(items, key)
        remaining = [item for item in items if item.get("workflowId") != entry["workflowId"]]
        db.write_kv(conn, key, [entry, *remaining][:MAX_ENTRIES])
        _register(conn, project, Path(entry["stateDir"]), tasks)


def locate(run_id: str) -> tuple[Path, Path, str] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT cwd, state_dir, task_id FROM workflow_task_locations WHERE run_id=?", (run_id,)
        ).fetchone()
    return None if row is None else (Path(row["cwd"]), Path(row["state_dir"]), row["task_id"])


def register_retry(previous_run_id: str, run_id: str) -> None:
    with db.transaction() as conn:
        conn.execute("""
            INSERT INTO workflow_task_locations (run_id, cwd, state_dir, task_id)
            SELECT ?, cwd, state_dir, task_id FROM workflow_task_locations WHERE run_id=?
        """, (run_id, previous_run_id))


def cancelled_before_start(conn, run_id: str) -> bool:
    row = conn.execute(
        "SELECT cancelled_at FROM workflow_task_locations WHERE run_id=?", (run_id,)
    ).fetchone()
    return row is not None and row["cancelled_at"] is not None


def task_cancellation(conn, run_id: str, task_id: str) -> str | None:
    row = runs_store.get(run_id, conn=conn)
    if row is not None and row["task_id"] == task_id and row["state"] == "cancelled":
        return row["error_code"] or CANCELLED_BEFORE_START
    return CANCELLED_BEFORE_START if cancelled_before_start(conn, run_id) else None


def cancel_before_start(conn, run_id: str) -> bool:
    return conn.execute(
        """UPDATE workflow_task_locations SET cancelled_at=coalesce(cancelled_at, ?)
           WHERE run_id=? AND NOT EXISTS (SELECT 1 FROM runs WHERE run_id=?)""",
        (time.time(), run_id, run_id),
    ).rowcount == 1


def find(cwd: Path, workflow_id: str) -> dict | None:
    if Path(workflow_id).name != workflow_id:
        return None
    directory = Path(cwd).resolve() / workflow_id
    with db.connect() as conn:
        rows = runs_store.query_by_paths(
            conn,
            "SELECT DISTINCT cwd, state_dir FROM workflow_task_locations",
            [("cwd", "cwd", cwd)],
            predicate=lambda row: same_cwd(row["state_dir"], directory),
        )
    if rows:
        return {"workflowId": workflow_id, "stateDir": str(directory)}
    return None


def projects() -> list[Path]:
    with db.connect() as conn:
        return [
            Path(row["key"][len(_PREFIX):])
            for row in conn.execute("SELECT key FROM kv_settings WHERE key GLOB ?", (_PREFIX + "*",))
        ]


def prune(cwd: Path, filter_items, *, dry_run: bool) -> tuple[list, list] | None:
    project = _project(cwd)
    key = _PREFIX + project
    clause = runs_store.path_clause("cwd")
    with db.connect(write=not dry_run) as conn:
        recent = db.read_kv_list(conn, key, db.MISSING)
        if recent is db.MISSING:
            return None
        recent = _validated_entries(recent, key)
        recent_paths = {canonical_cwd(item.get("stateDir")) for item in recent}
        db_rows = conn.execute(
            f"SELECT DISTINCT state_dir FROM workflow_task_locations WHERE {clause}", (project,)
        ).fetchall()
        overflow = [
            {"stateDir": row["state_dir"], "workflowId": Path(row["state_dir"]).name}
            for row in db_rows
            if canonical_cwd(row["state_dir"]) not in recent_paths
        ]
        keep, dropped = filter_items([*recent, *overflow])
        if not dry_run and dropped:
            dropped_raw = {entry.get("stateDir") for entry, _ in dropped if entry.get("stateDir")}
            dropped_canon = {canonical_cwd(path) for path in dropped_raw}
            db.write_kv(conn, key, [item for item in recent
                                    if canonical_cwd(item.get("stateDir")) not in dropped_canon])
            to_delete = [
                row["state_dir"] for row in db_rows
                if row["state_dir"] in dropped_raw or canonical_cwd(row["state_dir"]) in dropped_canon
            ]
            conn.executemany(
                f"DELETE FROM workflow_task_locations WHERE {clause} AND state_dir=?",
                [(project, path) for path in to_delete],
            )
        return keep, dropped
