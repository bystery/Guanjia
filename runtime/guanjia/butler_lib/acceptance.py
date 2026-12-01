# -*- coding: utf-8 -*-
"""Independent artifact and reply acceptance verification for orders."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from . import dispatch_contract as contract
from .backend_runtime import NO_WINDOW
from .orders import norm_expected_artifacts, path_within_scoped, script_argv
from .path_security import scoped_file
from .storage import now_iso, write_json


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
        unverified = (
            state == contract.UNKNOWN
            and (receipt or {}).get("error_code") in contract.NATIVE_UNVERIFIED_CODES
            and reply_integrity(receipt) == "complete"
            and (
                (receipt or {}).get("projectVerified") is True
                or (
                    isinstance((receipt or {}).get("verification"), dict)
                    and receipt["verification"].get("project") == "match"
                )
            )
        )
        received = delivered_reply and (state == contract.COMPLETED or unverified)
        return {
            "submitted": received,
            "verified": None,
            "pass": received,
            "artifacts": [],
            "pass_basis": "reply_received_only",
            "replyIntegrity": reply_integrity(receipt),
        }

    cwd = str(order.get("cwd") or ".")
    checks, full_checks, artifacts, errors = [], [], [], []

    def add(name, cond, detail="") -> None:
        detail = str(detail)
        full_checks.append({"name": name, "pass": bool(cond), "detail": detail})
        checks.append({"name": name, "pass": bool(cond), "detail": detail[:300]})
        if not cond:
            errors.append(f"{name}: {detail}")

    def _file(p_raw: str) -> Path:
        return scoped_file(p_raw, cwd)

    def _text(fp: Path) -> str:
        try:
            return fp.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return ""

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
        content = _text(fp) if ea.get("contains") is not None else None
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
        if cond_size and cond_contains and (fresh or idempotent):
            artifacts.append({"path": str(fp), "mtime_ns": st.st_mtime_ns})

    for i, ac in enumerate(order.get("acceptance") or []):
        ac = ac or {}
        t = ac.get("type")
        label = f"acceptance[{i}]"
        if t == "file_contains":
            fp = _file(str(ac.get("path") or ""))
            value = str(ac.get("value") or "")
            add(
                f"{label}:file_contains",
                path_within_scoped(ac.get("path"), cwd, allowed) and fp.is_file() and value in _text(fp),
                f"path={ac.get('path')} value={value!r}",
            )
        elif t == "file_not_empty":
            fp = _file(str(ac.get("path") or ""))
            add(
                f"{label}:file_not_empty",
                path_within_scoped(ac.get("path"), cwd, allowed) and fp.is_file() and fp.stat().st_size > 0,
                f"path={ac.get('path')}",
            )
        elif t == "reply_non_empty":
            actual = receipt.get("reply") if receipt else None
            add(f"{label}:reply_non_empty", isinstance(actual, str) and bool(actual.strip()), "对照本轮原生文字回执")
        elif t == "reply_contains":
            actual = receipt.get("reply") if receipt else None
            value = str(ac.get("value") or "")
            add(
                f"{label}:reply_contains",
                isinstance(actual, str) and bool(value) and value in actual,
                f"contains={value!r}",
            )
        elif t == "script":
            cmd = str(ac.get("cmd") or "")
            argv, why = script_argv(cmd, cwd, allowed)
            if argv is None:
                add(f"{label}:script", False, why or "脚本路径超出范围")
                continue
            try:
                proc = subprocess.run(
                    argv,
                    shell=False,
                    cwd=cwd,
                    capture_output=True,
                    timeout=120,
                    creationflags=NO_WINDOW,
                )
                okc, detail = proc.returncode == 0, f"exit={proc.returncode}"
            except Exception as exc:
                okc, detail = False, f"script_error:{exc}"
            add(f"{label}:script", okc, f"cmd={cmd!r} {detail}")
        else:
            add(f"{label}:type", False, f"unknown acceptance type: {t}")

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


_SCAN_IGNORE_DIRS = frozenset({
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache",
    "node_modules", ".venv", "venv", ".tox", ".idea", "workcopies", "runs",
    "dist", "build", "out", "target", ".next", ".nuxt", ".cache", "coverage",
})


def scan_workspace_artifacts(project_dir: Path, analysis: dict, t0: float) -> dict:
    skip = {"agents.md", "order.json", "order-prompt.md", "butler-report.md"}
    artifacts = []
    sizes = {}
    root_resolved = Path(project_dir).resolve()
    for p in sorted(project_dir.rglob("*")):
        try:
            rel_parts = p.relative_to(project_dir).parts
        except ValueError:
            continue
        if any(part in _SCAN_IGNORE_DIRS or part.startswith(".butler-workflow") for part in rel_parts[:-1]):
            continue
        if not p.is_file() or p.name.lower() in skip or not path_within_scoped(p, root_resolved, []):
            continue
        st = p.stat()
        sizes[str(p)] = st.st_size
        artifacts.append({"path": str(p), "mtime_ns": st.st_mtime_ns, "fresh_mtime": st.st_mtime >= t0})
    goal = analysis.get("goal") or ""
    kws = [
        w
        for w in re.findall(r"[A-Za-z]{2,}|[\u4e00-\u9fff]{2,6}", goal)
        if w.lower() not in ("做", "一个", "小脚本", "把", "输出")
    ]
    kws = list(dict.fromkeys(kws))[:8]
    checked = []
    for a in artifacts:
        try:
            text = Path(a["path"]).read_text(encoding="utf-8", errors="replace").lower()
        except Exception:
            text = ""
        checked.append({"path": a["path"], "keyword_hits": [k for k in kws if k.lower() in text]})
    fresh = [a for a in artifacts if a["fresh_mtime"]]
    ok = bool(fresh) and all(sizes[a["path"]] > 0 for a in fresh)
    return {
        "pass": ok,
        "artifacts": artifacts,
        "goal_keywords": kws,
        "content_check": checked,
        "anti_stale": "artifact mtime >= dispatch t0（防旧取现）",
        "pass_basis": "artifact_scan",
    }
