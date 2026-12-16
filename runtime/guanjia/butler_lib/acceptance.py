# -*- coding: utf-8 -*-
"""Independent artifact and reply acceptance verification for orders."""
from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import dispatch_contract as contract
from .driver_exec import NO_WINDOW
from .secrets import tail_text
from .orders import _SCRIPT_FORMS, norm_expected_artifacts, path_within_scoped, script_argv
from .path_security import scoped_file
from .storage import now_iso, write_json


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _file_contains(check: dict, cwd: str, allowed: list, _reply) -> tuple[bool, str]:
    raw, value = check["path"], check["value"]
    path = scoped_file(raw, cwd)
    passed = path_within_scoped(raw, cwd, allowed) and path.is_file() and value in _read_text(path)
    return passed, f"path={raw} value={value!r}"


def _file_not_empty(check: dict, cwd: str, allowed: list, _reply) -> tuple[bool, str]:
    raw = check["path"]
    path = scoped_file(raw, cwd)
    passed = path_within_scoped(raw, cwd, allowed) and path.is_file() and path.stat().st_size > 0
    return passed, f"path={raw}"


def _reply_non_empty(_check: dict, _cwd: str, _allowed: list, reply) -> tuple[bool, str]:
    return isinstance(reply, str) and bool(reply.strip()), "对照本轮原生文字回执"


def _reply_contains(check: dict, _cwd: str, _allowed: list, reply) -> tuple[bool, str]:
    value = check["value"]
    return isinstance(reply, str) and value in reply, f"contains={value!r}"


def _script(check: dict, cwd: str, allowed: list, _reply) -> tuple[bool, str]:
    cmd = check["cmd"]
    argv, reason = script_argv(cmd, cwd, allowed)
    if argv is None:
        return False, reason
    try:
        proc = subprocess.run(argv, shell=False, cwd=cwd, capture_output=True,
                              timeout=120, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"cmd={cmd!r} {type(exc).__name__}: {exc}"
    detail = f"cmd={cmd!r} exit={proc.returncode}"
    if proc.returncode:
        detail += f" stderr={proc.stderr.decode('utf-8', errors='replace')}"
    return proc.returncode == 0, detail


@dataclass(frozen=True)
class AcceptanceRule:
    describe: Callable[[dict], str]
    evaluate: Callable
    requires_path: bool = False
    value_type: str | None = None
    script: bool = False
    web: bool = False


RULES = {
    "file_contains": AcceptanceRule(
        lambda c: f"{c['path']} 须包含 {c['value']!r}", _file_contains, requires_path=True, value_type="text",
    ),
    "file_not_empty": AcceptanceRule(
        lambda c: f"{c['path']} 须存在且非空", _file_not_empty, requires_path=True,
    ),
    "reply_non_empty": AcceptanceRule(lambda c: "完整原生回复须非空", _reply_non_empty, web=True),
    "reply_contains": AcceptanceRule(
        lambda c: f"完整原生回复须包含 {c['value']!r}", _reply_contains, value_type="nonempty_text", web=True,
    ),
    "script": AcceptanceRule(lambda c: f"脚本须通过：{c['cmd']}", _script, script=True),
}


def validate_checks(checks: list, cwd: str, allowed: list, *, web: bool) -> list[dict]:
    errors = []

    for i, check in enumerate(checks):
        label = f"acceptance[{i}]"
        if not isinstance(check, dict):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"{label} 必须是对象"})
            continue
        kind = check.get("type")
        rule = RULES.get(kind) if isinstance(kind, str) else None
        if rule is None or (web and not rule.web):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"{label}.type={kind!r} 不受支持"})
            continue
        path = check.get("path")
        if rule.requires_path or (rule.script and path is not None):
            if not isinstance(path, str) or not path.strip():
                errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"{label}.path 必须是非空路径"})
            elif not path_within_scoped(path, cwd, allowed):
                errors.append({"code": "E_PATH_ESCAPES",
                               "detail": f"{label}.path 越界（不在 cwd/allowedPaths 内）: {path}"})
        value = check.get("value")
        if rule.value_type == "text" and not isinstance(value, str):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"{label}.value 必须是文本"})
        if rule.value_type == "nonempty_text" and (not isinstance(value, str) or not value):
            errors.append({"code": "E_BAD_ACCEPTANCE", "detail": f"{label}.value 必须是非空文本"})
        if rule.script:
            argv, reason = script_argv(check.get("cmd"), cwd, allowed)
            if argv is None:
                errors.append({"code": "E_UNSAFE_SCRIPT",
                               "detail": f"{label}.cmd 非法：{reason}。允许形式：{_SCRIPT_FORMS}"})
    return errors


def has_declared_acceptance(order: dict) -> bool:
    return bool(
        order.get("expectedArtifacts")
        or order.get("acceptance")
        or order.get("expectedReply") is not None
    )


def reply_integrity(receipt: dict | None) -> str:
    if not isinstance(receipt, dict):
        return "unknown"
    reply = receipt.get("reply")
    if not (isinstance(reply, str) and reply.strip()):
        return "empty" if "replySource" in receipt else "unknown"
    if receipt.get("replyComplete") is True and not receipt.get("partialReply"):
        return "complete"
    if receipt.get("replyComplete") is False or receipt.get("partialReply"):
        return "partial"
    return "unknown"


def snapshot_expected(order: dict) -> dict:
    snapshot = {}
    cwd = order["cwd"]
    allowed = order.get("allowedPaths") or []
    for expected in norm_expected_artifacts(order.get("expectedArtifacts")):
        raw = expected["path"]
        path = Path(cwd) / raw
        if path_within_scoped(raw, cwd, allowed) and path.is_file():
            st = path.stat()
            snapshot[raw] = (st.st_mtime_ns, st.st_size)
    return snapshot


def accept_order(
    order: dict,
    run_dir,
    before: dict | None = None,
    *,
    receipt: dict | None = None,
) -> dict:
    run_dir = Path(run_dir)
    receipt = receipt if isinstance(receipt, dict) else None
    reply = receipt.get("reply") if receipt else None
    delivered_reply = isinstance(reply, str) and bool(reply.strip())
    if not has_declared_acceptance(order):
        state = contract.dispatch_state(receipt) if receipt else None
        completed = state == contract.COMPLETED and receipt.get("accepted") is True
        return {
            "submitted": completed,
            "verified": None,
            "pass": completed,
            "artifacts": [],
            "pass_basis": "reply_received_only" if delivered_reply else "native_completion",
            "replyIntegrity": reply_integrity(receipt),
        }

    cwd = str(order.get("cwd") or ".")
    checks, full_checks, artifacts, errors = [], [], [], []

    def add(name, cond, detail="") -> None:
        detail = str(detail)
        full_checks.append({"name": name, "pass": bool(cond), "detail": detail})
        checks.append({"name": name, "pass": bool(cond), "detail": tail_text(detail, 300)})
        if not cond:
            errors.append(f"{name}: {detail}")

    def _file(p_raw: str) -> Path:
        return scoped_file(p_raw, cwd)

    if order.get("expectedReply") is not None:
        actual = receipt.get("reply") if receipt else None
        add(
            "native_reply_exact",
            isinstance(actual, str) and actual.strip() == order["expectedReply"].strip(),
            "对照本轮原生文字回执",
        )
    allowed = order.get("allowedPaths") or []
    for i, ea in enumerate(norm_expected_artifacts(order.get("expectedArtifacts") or [])):
        ea = ea or {}
        raw = str(ea.get("path") or "")
        fp = _file(raw)
        label = f"expected_artifacts[{i}]"
        if not raw or not fp.is_file():
            add(f"{label}:exists", False, f"missing: {fp}")
            continue
        if not path_within_scoped(raw, cwd, allowed):
            add(f"{label}:scoped", False, f"outside workspace: {raw}")
            continue
        st = fp.stat()
        fresh = before is None or before.get(raw) != (st.st_mtime_ns, st.st_size)
        min_bytes = int(ea.get("minBytes") or 1)
        cond_size = st.st_size >= min_bytes
        content = _read_text(fp) if ea.get("contains") is not None else None
        cond_contains = True if content is None else str(ea["contains"]) in content
        raw_min = ea.get("minBytes")
        content_gate = ea.get("contains") is not None or (
            isinstance(raw_min, int) and not isinstance(raw_min, bool) and raw_min >= 1
        )
        idempotent = content_gate and cond_size and cond_contains
        if before is not None:
            detail = (
                "本轮产物有变化"
                if fresh
                else "本轮产物未变化（当前内容已满足声明标准，按幂等交付通过）"
                if idempotent
                else "本轮产物未变化"
            )
            add(f"{label}:changed", fresh or idempotent, detail)
        add(f"{label}:minBytes>={min_bytes}", cond_size, f"bytes={st.st_size}")
        if content is not None:
            add(f"{label}:contains", cond_contains, f"contains={ea['contains']!r}")
        artifacts.append({"path": str(fp), "mtime_ns": st.st_mtime_ns})

    for i, check in enumerate(order.get("acceptance") or []):
        kind = check["type"]
        passed, detail = RULES[kind].evaluate(check, cwd, allowed, reply)
        add(f"acceptance[{i}]:{kind}", passed, detail)

    verified = all(check["pass"] for check in checks)
    diagnostics_path = run_dir / "acceptance-diagnostics.json"
    write_json(
        diagnostics_path,
        {
            "schema": "butler-acceptance-diagnostics/1",
            "runId": order.get("runId"),
            "recordedAt": now_iso(),
            "dispatchState": contract.dispatch_state(receipt) if receipt else None,
            "receiptAccepted": receipt.get("accepted") if receipt else None,
            "checks": full_checks,
            "errors": errors,
            "artifacts": artifacts,
        },
    )
    return {
        "submitted": bool(artifacts) or delivered_reply,
        "verified": verified,
        "pass": verified,
        "checks": checks,
        "artifacts": artifacts,
        "errors": errors,
        "diagnosticsFile": str(diagnostics_path),
        "pass_basis": "criteria_verified",
        "replyIntegrity": reply_integrity(receipt),
    }
