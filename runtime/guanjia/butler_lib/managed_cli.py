"""Durable association between a managed CLI session and its latest run."""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from . import dispatch_contract, session_access
from .backend_runtime import same_path
from .storage import file_lock, now_iso, read_journal, write_json

_ID = re.compile(r"w-butler-[a-f0-9]{32}")
STEER_JOURNAL_NAME = "steer-journal.jsonl"
STEER_REQUEST_FMT = "steer-request-{seq}.json"
# 在途纠偏只认原生会话已活跃的这两个状态（cancel_requested=停止已在途，不再纠偏）
_STEERABLE_STATES = ("running", "unknown")

def read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}

def read_order(root: Path, run_id: str) -> dict:
    """读订单：order.json 缺失/空时回落 chain-result.json 的 order 字段。
    ack 不再强依赖独立 order.json——超时/迟到链同样携带完整 order。"""
    order = read(Path(root) / run_id / "order.json")
    if order:
        return order
    chain = read(Path(root) / run_id / "chain-result.json")
    fallback = chain.get("order")
    return fallback if isinstance(fallback, dict) else {}


def prior_order(root: Path, run_id: str) -> dict:
    if not _ID.fullmatch(run_id):
        raise ValueError("E_BAD_MANAGED_RUN_ID")
    order = read_order(root, run_id)
    if order.get("runId") != run_id or not order.get("managedSession"):
        raise ValueError("E_MANAGED_RUN_NOT_FOUND")
    return order

def resumable_turn(root: Path, previous: dict, seen=None) -> tuple[dict, str]:
    seen = set() if seen is None else seen
    rid = previous["runId"]
    if rid in seen:
        raise ValueError("E_MANAGED_IDENTITY_UNVERIFIED")
    seen.add(rid)
  # 迟到 .normal 是真实终态，续聊须从中恢复 nativeSessionId/round。
  # 晚绑定避免 observation ↔ managed_cli 循环导入。
    from . import observation as _obs
    chain = _obs.resolve_effective_chain(root / rid)
    recorded = chain.get("order") or {}
    identity = ("runId", "requestId", "turnId", "managedSessionId", "round", "cwd", "ownerSessionId")
    if chain.get("runId") != rid or any(recorded.get(key) != previous.get(key) for key in identity):
        raise ValueError("E_MANAGED_RUN_NOT_RESUMABLE")
    receipt = chain.get("receipt") or {}
    state = receipt.get("dispatchState")
    cancelled_before_send = state == "cancelled" and receipt.get("error_code") == "E_CANCELLED_BEFORE_SEND"
    if state == "completed" or (state == "cancelled" and not cancelled_before_send):
        return receipt, rid
  # A confirmed unsent continuation did not advance the native conversation.
  # Recover its already verified identity; unknown execution never takes this path.
    if (state == "not_sent" or cancelled_before_send) and previous.get("nativeSessionId"):
        prior = prior_order(root, previous.get("managedPreviousRunId") or "")
        if any(prior.get(key) != previous.get(key)
               for key in ("managedSessionId", "backend", "cwd", "ownerSessionId")):
            raise ValueError("E_MANAGED_IDENTITY_UNVERIFIED")
        native, source_run = resumable_turn(root, prior, seen)
        if (native.get("native_session_id") == previous["nativeSessionId"]
                and native.get("account") == previous.get("managedAccount")):
            return native, source_run
    raise ValueError("E_MANAGED_RUN_NOT_RESUMABLE")

def reserve(root: Path, order: dict, previous: dict | None = None) -> None:
    run_id = order["runId"]
    session_id = previous["managedSessionId"] if previous else run_id
    if not _ID.fullmatch(session_id):
        raise ValueError("E_BAD_MANAGED_SESSION_ID")
    state_path = root / "managed-sessions" / f"{session_id}.json"
    with file_lock(state_path.with_suffix(".lock")):
        state = read(state_path)
        if previous:
            if state.get("lastRunId") != previous["runId"]:
                latest_id = state.get("lastRunId")
                if not isinstance(latest_id, str) or not _ID.fullmatch(latest_id):
                    raise ValueError("E_MANAGED_RUN_NOT_LATEST")
                latest_dir = root / latest_id
                rejected = read(latest_dir / "chain-result.json")
                rejected_order = read(latest_dir / "order.json")
                keys = ("managedSessionId", "cwd", "backend", "ownerSessionId")
                safe_rejection = (
                    isinstance(latest_id, str) and _ID.fullmatch(latest_id)
                    and rejected.get("runId") == latest_id and rejected.get("accepted") is False
                    and rejected.get("error") in ("E_NO_EXPECTED_ARTIFACTS", "E_BAD_EXPECTED_REPLY",
                                                  "E_PATH_ESCAPES", "E_BAD_ACCEPTANCE")
                    and rejected_order.get("managedPreviousRunId") == previous["runId"]
                    and all(rejected_order.get(key) == previous.get(key) for key in keys)
                    and not (latest_dir / ".dispatch-started").exists()
                    and not (latest_dir / "receipt.json").exists()
                    and not (latest_dir / "native-turn.json").exists())
                if not safe_rejection:
                    raise ValueError("E_MANAGED_RUN_NOT_LATEST")
            receipt, _ = resumable_turn(root, previous)
            if (receipt.get("backend") != order["backend"] or not receipt.get("native_session_id")
                    or not same_path(receipt.get("projectPath"), order["cwd"])):
                raise ValueError("E_MANAGED_IDENTITY_UNVERIFIED")
            order["nativeSessionId"] = receipt["native_session_id"]
            if not order.get("model"):
                model = receipt.get("requestedModel") or receipt.get("effectiveModel")
                if model:
                    order["model"] = model
            order["managedPreviousRunId"] = previous["runId"]
            order["managedAccount"] = receipt.get("account")
            if not order["managedAccount"]:
                raise ValueError("E_MANAGED_IDENTITY_UNVERIFIED")
            if receipt.get("managedCredentialFingerprint"):
                order["managedCredentialFingerprint"] = receipt["managedCredentialFingerprint"]
            order["round"] = previous["round"] + 1
        elif state:
            raise ValueError("E_MANAGED_SESSION_EXISTS")
        order["managedSessionId"] = session_id
        write_json(state_path, {"lastRunId": run_id})

def acknowledge(root: Path, order: dict, event_id: str, owner: str | None) -> dict:
    if (owner != order.get("ownerSessionId") or not isinstance(event_id, str)
            or event_id != f"turn-{order['runId']}" or event_id != order.get("turnId")):
        raise ValueError("E_MANAGED_SCOPE_MISMATCH")
    run_dir = root / order["runId"]
    chain = read(run_dir / "chain-result.json")
    notice = chain.get("notification") or {}
    if (chain.get("runId") != order["runId"] or notice.get("eventId") != event_id
            or (chain.get("order") or {}).get("requestId") != order["requestId"]):
        raise ValueError("E_MANAGED_RECEIPT_NOT_READY")
    ack = {"runId": order["runId"], "eventId": event_id,
           "nativeSessionId": chain.get("native_session_id"), "acknowledged": True}
    with file_lock(run_dir / "notification-ack.lock"):
        path = run_dir / "notification-ack.json"
        if not path.is_file():
            write_json(path, ack)
    return ack

def pending_notifications(root: Path, run_ids: list, owner: str | None, limit: int = 20) -> list:
    pending = []
    for run_id in dict.fromkeys(reversed(run_ids)):
        if not isinstance(run_id, str) or not _ID.fullmatch(run_id):
            continue
        run_dir = root / run_id
        order = read_order(root, run_id)
        # owner=None 表示"按 cwd/runId 能力查询"：不按 owner 过滤，避免 owner
      # 跨轮变化后本人历史轮次从待验收列表消失。
        if (not order.get("managedSession")
                or (owner is not None and order.get("ownerSessionId") != owner)
                or (owner is not None and not session_access.owns(order, "owner:" + owner))
                or (run_dir / "notification-ack.json").is_file()):
            continue
        chain = read(run_dir / "chain-result.json")
        notice = chain.get("notification") or {}
        event_id = order.get("turnId")
        if (event_id == f"turn-{run_id}" and chain.get("runId") == run_id
                and (chain.get("order") or {}).get("requestId") == order.get("requestId")
                and notice.get("eventId") == event_id):
            pending.append({"runId": run_id, "eventId": event_id, "type": notice.get("type"),
                            "verified": dispatch_contract.verification_status(chain)})
            if len(pending) == limit:
                break
    return pending

def pending_for_project(root: Path, cwd: Path, owner: str | None) -> list:
    matches = []
    for entry in read_journal(root):
        run_id = entry.get("runId")
        if not isinstance(run_id, str) or not _ID.fullmatch(run_id):
            continue
        project = entry.get("cwd")
        if project is None:
            project = read(root / run_id / "order.json").get("cwd")
        if isinstance(project, str) and Path(project).is_absolute() and Path(project).resolve() == cwd:
            matches.append(run_id)
    return pending_notifications(root, matches, owner)

def verify_steer_identity(root: Path, run_id: str, claim: dict) -> dict:
    """Resolve the current turn from durable state and check any legacy claim."""
    order = prior_order(root, run_id)  # runId 模式 + order.runId==runId + managedSession
    if claim.get("ownerSessionId") != order.get("ownerSessionId"):
        raise ValueError("E_MANAGED_SCOPE_MISMATCH")
    turn_id = order.get("turnId")
    if turn_id != f"turn-{run_id}" or claim.get("turnId", turn_id) != turn_id:
        raise ValueError("E_MANAGED_TURN_MISMATCH")
    round_number = order.get("round")
    if (type(round_number) is not int or round_number < 1
            or claim.get("round", round_number) != round_number):
        raise ValueError("E_MANAGED_ROUND_MISMATCH")
    run_dir = root / run_id
    if (run_dir / "receipt.json").is_file() or (run_dir / "chain-result.json").is_file():
        raise ValueError("E_RUN_ALREADY_FINISHED")
    if (run_dir / "cancel-request.json").is_file():
        raise ValueError("E_STEER_CANCEL_REQUESTED")
    session_id = order.get("managedSessionId")
    if not isinstance(session_id, str) or not _ID.fullmatch(session_id):
        raise ValueError("E_BAD_MANAGED_SESSION_ID")
    state = read(root / "managed-sessions" / f"{session_id}.json")
    if state.get("lastRunId") != run_id:
        raise ValueError("E_MANAGED_RUN_NOT_LATEST")
    native = read(run_dir / "native-turn.json")
    if native.get("state") not in _STEERABLE_STATES:
        raise ValueError("E_STEER_NOT_OBSERVED")
    return order

def steer_journal(root: Path, run_id: str) -> list:
    path = root / run_id / STEER_JOURNAL_NAME
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out

def _now_iso() -> str:
    return now_iso()

def append_steer(root: Path, run_id: str, entry: dict) -> dict:
    """steer-journal.jsonl 追加一行（file_lock 串行化，落盘持久化）。"""
    entry = {**entry, "runId": run_id, "at": _now_iso()}
    path = root / run_id / STEER_JOURNAL_NAME
    with file_lock(path.with_suffix(".lock")):
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry

def open_steer(root: Path, run_id: str, instruction: str, turn_id: str | None) -> dict:
    """分配纠偏序号（原子，防并发重号）→ 落盘 steer-request-<seq>.json → 记入
    steer-journal.jsonl（只存指令摘要 sha256 前 16 位，不落明文）。回执由会话
    执行循环写 steer-receipt-<seq>.json 并追加 phase=forwarded 条目。"""
    run_dir = root / run_id
    seq_path = run_dir / "steer-seq.json"
    digest = hashlib.sha256(instruction.encode("utf-8")).hexdigest()[:16]
    with file_lock(seq_path.with_suffix(".lock")):
        seq = read(seq_path).get("seq", 0) + 1
        entry = append_steer(root, run_id, {
            "seq": seq, "steerId": f"steer-{seq}", "phase": "submitted",
            "turnId": turn_id, "nextTurnId": f"turn-{run_id}-s{seq}",
            "instructionDigest": digest, "instructionChars": len(instruction),
            "backend": read(run_dir / "order.json").get("backend"),
        })
        write_json(seq_path, {"seq": seq})
        write_json(run_dir / STEER_REQUEST_FMT.format(seq=seq), {
            "seq": seq, "instruction": instruction, "turnId": turn_id,
            "issuedAt": entry["at"]})
    return entry
