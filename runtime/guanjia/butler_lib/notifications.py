"""Durable notification history. Delivery and acknowledgements stay with each run."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from . import db
from .storage import iso_epoch

_LEGACY_ID = re.compile(r"notif-([1-9][0-9]*)-([A-Za-z0-9_-]+)")


def _insert(conn, root: str, seq: int, run_id: str, payload: dict, created: float) -> None:
    conn.execute(
        "INSERT INTO notifications VALUES (?, ?, ?, ?, ?)",
        (root, seq, run_id, json.dumps(payload, ensure_ascii=False), created),
    )


def _legacy_rows(root: Path) -> dict:
    directory = root / "notifications"
    records = {}
    for path in directory.glob("notif-*.json"):
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        match = _LEGACY_ID.fullmatch(path.stem)
        if match is None or payload.get("notificationId") != path.stem:
            raise ValueError(f"{path} 的通知标识无效")
        records[path.stem] = (payload, path.stat().st_mtime)
    journal = directory / "journal.jsonl"
    try:
        lines = journal.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        if not line.strip():
            continue
        payload = json.loads(line)
        name = payload["notificationId"]
        created = iso_epoch(payload.get("createdAt"))
        if _LEGACY_ID.fullmatch(name) is None or created is None:
            raise ValueError(f"{journal} 的通知标识或时间无效：{name!r}")
        records.setdefault(name, (payload, created))
    return records


def _stream(conn, root: Path) -> tuple[str, str, int]:
    path = Path(root).resolve()
    root_key = os.path.normcase(str(path))
    key = "notifications.seq:" + root_key
    seq = db.read_kv(conn, key)
    if seq is None:
        seq = 0
        for name, (payload, created) in _legacy_rows(path).items():
            match = _LEGACY_ID.fullmatch(name)
            number, run_id = int(match[1]), match[2]
            _insert(conn, root_key, number, run_id, payload, created)
            seq = max(seq, number)
        db.write_kv(conn, key, seq)
    return root_key, key, seq


def append(root: Path, run_id: str, payload: dict) -> dict:
    with db.transaction() as conn:
        root_key, key, previous = _stream(conn, root)
        seq = previous + 1
        record = {**payload, "notificationId": f"notif-{seq}-{run_id}", "seq": seq}
        _insert(conn, root_key, seq, run_id, record, time.time())
        db.write_kv(conn, key, seq)
    return record


def records(root: Path, *, dry_run: bool) -> list:
    root_key = os.path.normcase(str(Path(root).resolve()))
    with db.connect(write=not dry_run) as conn:
        if not dry_run:
            _stream(conn, root)
        if dry_run and db.read_kv(conn, "notifications.seq:" + root_key) is None:
            return [
                (int(match[1]), match[2], payload, created)
                for name, (payload, created) in _legacy_rows(root).items()
                if (match := _LEGACY_ID.fullmatch(name))
            ]
        return [
            (row["seq"], row["run_id"], json.loads(row["payload_json"]), row["created_at"])
            for row in conn.execute(
                "SELECT seq, run_id, payload_json, created_at FROM notifications WHERE runs_root = ? ORDER BY seq",
                (root_key,),
            )
        ]


def remove(root: Path, sequences: list[int]) -> None:
    if not sequences:
        return
    root_key = os.path.normcase(str(Path(root).resolve()))
    with db.transaction() as conn:
        conn.executemany("DELETE FROM notifications WHERE runs_root = ? AND seq = ?",
                         ((root_key, seq) for seq in sequences))
