"""One-time import of v1 file-backed run records into SQLite."""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import dispatch_contract, runs_store
from .fs_safety import is_link_or_junction, read_json_dict
from .storage import iso_epoch

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _safe_dir(path: Path) -> bool:
    return all(not is_link_or_junction(parent) for parent in (path, *path.parents)) and path.is_dir()


def _read(path: Path) -> dict:
    if is_link_or_junction(path):
        raise ValueError(f"Unsafe legacy record: {path}")
    return read_json_dict(path, strict=True)


def _records(path: Path):
    if is_link_or_junction(path):
        raise ValueError(f"Unsafe legacy journal: {path}")
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return
    for line_no, line in enumerate(lines, start=1):
        if line.strip():
            result = json.loads(line)
            if not isinstance(result, dict):
                raise ValueError(f"Expected JSON object in {path} line {line_no}")
            yield result


def _terminal(directory: Path, order: dict) -> tuple[dict, float | None]:
    path = directory / "chain-result.json"
    chain = _read(path)
    late_path = path.with_suffix(".json.normal")
    late = _read(late_path)
    if late:
        late_receipt = late.get("receipt") or {}
        if dispatch_contract.settlement_state(late_receipt) is not None or late_receipt.get("accepted") is True:
            if (late.get("runId") or (late.get("order") or {}).get("runId")) != order["runId"]:
                raise ValueError(f"Late result has a different runId: {late_path}")
            chain = {**late, "lateCompleted": True, "supersedesTimeout": bool(chain),
                     **({"originalTimeoutAt": path.stat().st_mtime} if path.is_file() else {})}
            path = late_path
    if not chain:
        path = directory / "receipt.json"
        receipt = _read(path)
        if not receipt:
            return {}, None
        chain = {"receipt": receipt, "accepted": receipt.get("accepted"), "reply": receipt.get("reply"),
                 "error": receipt.get("error_code")}
    if chain.get("runId", order["runId"]) != order["runId"]:
        raise ValueError(f"Result has a different runId: {path}")
    if chain.get("requestId", order["requestId"]) != order["requestId"]:
        raise ValueError(f"Result has a different requestId: {path}")
    return chain, iso_epoch(chain.get("finished_at") or chain.get("finishedAt")) or path.stat().st_mtime


def _load_runs(root: Path):
    for directory in sorted(root.iterdir()):
        if not _safe_dir(directory) or not _RUN_ID.fullmatch(directory.name):
            continue
        path = directory / "order.json"
        order = _read(path)
        if not order:
            order = (_read(directory / "chain-result.json").get("order")
                     or _read(directory / "chain-result.json.normal").get("order"))
        if not order:
            continue
        if order.get("runId") != directory.name or not order.get("requestId"):
            raise ValueError(f"Invalid order identity: {directory}")
        chain, finished = _terminal(directory, order)
        created = iso_epoch(order.get("createdAt")) or (
            path.stat().st_mtime if path.is_file() else finished
        )
        if created is None:
            raise ValueError(f"Missing creation time: {directory}")
        yield directory, order, chain, created, finished


def _import_events(conn, notices, file_notices: dict, embedded: dict) -> None:
    seen = set()
    for root, run_id, payload, created in (*notices, *file_notices.values(), *embedded.values()):
        key = (root, run_id, payload.get("notificationId") or payload.get("eventId"))
        if key in seen:
            continue
        seen.add(key)
        row = runs_store.get(run_id, conn=conn)
        if row is not None and Path(row["run_root"]) != root:
            row = None
        event_id = payload.get("eventId")
        ack_path = root / run_id / "notification-ack.json"
        ack = _read(ack_path) if event_id and row is not None else {}
        acked = ack_path.stat().st_mtime if ack.get("eventId") == event_id and ack.get("acknowledged") else None
        runs_store.add_event(
            conn, run_id if row is not None else None, payload["type"],
            payload if row is not None else {**payload, "legacyRunId": run_id, "legacyRunsRoot": str(root)},
            at=created, acked_at=acked,
        )


def migrate(conn, current_root: Path) -> None:
    rows = conn.execute("SELECT * FROM notifications ORDER BY created_at, runs_root, seq").fetchall()
    roots = {Path(raw).resolve() for raw in [current_root, *(row["runs_root"] for row in rows)]
             if _safe_dir(Path(raw))}
    notices = [(Path(row["runs_root"]).resolve(), row["run_id"], json.loads(row["payload_json"]),
                row["created_at"]) for row in rows]
    embedded, file_notices = {}, {}
    run_records = {}
    session_records = {}
    for root in sorted(roots):
        for directory, order, chain, created, finished in _load_runs(root):
            old = run_records.get(order["runId"])
            if old is not None:
                if old[1:3] != (order, chain):
                    raise ValueError(f"Conflicting legacy copies for run {order['runId']}: {old[0]}, {directory}")
                continue
            run_records[order["runId"]] = (directory, order, chain, created, finished)
            key = order.get("managedSessionId")
            if key and (key not in session_records or order["round"] > session_records[key][1]["round"]):
                session_records[key] = (directory, order, chain, created, finished)
        notices_dir = root / "notifications"
        if _safe_dir(notices_dir):
            for notice in sorted(notices_dir.glob("notif-*.json")):
                payload = _read(notice)
                notification_id = payload["notificationId"]
                run_id = notification_id.split("-", 2)[2]
                if not _RUN_ID.fullmatch(run_id):
                    raise ValueError(f"Invalid legacy runId in {notice}")
                file_notices[(root, notification_id)] = (root, run_id, payload, notice.stat().st_mtime)
            for payload in _records(notices_dir / "journal.jsonl"):
                notification_id = payload["notificationId"]
                run_id = notification_id.split("-", 2)[2]
                moment = iso_epoch(payload.get("createdAt"))
                if not _RUN_ID.fullmatch(run_id) or moment is None:
                    raise ValueError(f"Invalid legacy journal entry {notification_id}: {notices_dir}")
                file_notices.setdefault((root, notification_id), (root, run_id, payload, moment))
    for root in sorted(roots):
        managed = root / "managed-sessions"
        if not _safe_dir(managed):
            continue
        for path in sorted(managed.glob("*.json")):
            state = _read(path)
            run_id = state["lastRunId"]
            if run_id in run_records:
                record = run_records[run_id]
                if record[1].get("managedSessionId") != path.stem:
                    raise ValueError(f"Inconsistent managed session: {path}")
                session_records[path.stem] = record
    for directory, order, chain, created, _ in session_records.values():
        runs_store.insert_session(conn, order, at=created)
    for run_id, (directory, order, chain, created, finished) in run_records.items():
        runs_store.insert_run(conn, directory.parent, order, at=created, record_created=False)
        if chain:
            runs_store.finish(conn, run_id, chain, at=finished, emit_event=False)
            notice = chain.get("notification")
            if notice:
                embedded[(directory.parent, notice.get("notificationId") or notice["eventId"])] = (
                    directory.parent, run_id, notice, iso_epoch(notice.get("createdAt")) or finished,
                )
        else:
            # No trustworthy late result or receipt exists. Presence of an old
            # launch marker prevents recovery from assuming this run was unsent.
            runner = _read(directory / "runner.pid")
            if runner or (directory / ".dispatch-started").exists():
                conn.execute(
                    "UPDATE runs SET state='running', runner_pid=?, runner_create_time=? WHERE run_id=?",
                    (runner.get("pid"), runner.get("createTime"), run_id),
                )
                conn.execute(
                    """INSERT INTO attempts (attempt_id, run_id, seq, delivery, backend, account,
                                             model, prepared_at, sent_at, evidence_json)
                       VALUES (?, ?, 1, 'maybe_sent', ?, ?, ?, ?, ?, ?)""",
                    ("legacy:" + run_id, run_id, order.get("backend"), order.get("account"),
                     order.get("model"), created, created, runs_store.encode({"source": "legacy launch evidence"})),
                )
        for payload in _records(directory / "steer-journal.jsonl"):
            created_at = iso_epoch(payload.get("at"))
            if created_at is None:
                raise ValueError(f"Missing legacy steer timestamp: {directory}")
            runs_store.add_event(conn, run_id, "steer", payload, at=created_at)
    _import_events(conn, notices, file_notices, embedded)
    conn.execute("DROP TABLE notifications")
    conn.execute("DELETE FROM kv_settings WHERE key LIKE 'notifications.seq:%'")
