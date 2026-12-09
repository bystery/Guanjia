# -*- coding: utf-8 -*-
"""One-time migration and legacy cleanup into the unified data directory (~/.guanjia)."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from . import db, fs_safety
from .backends import REGISTRY
from .runtime_config import data_dir

_LEGACY_ROOT_NAMES = frozenset({
    "account-pools.json",
    "account-ledger.json",
    "executor-policy.json",
    "detected-paths.json",
    "queue-state.json",
    "rotation-cursor.json",
    "host-context.json",
    "last-gc.json",
    "last-reap.json",
    "pending-scan.json",
    "onboarding-offered.json",
    "login-broker-v5.json",
    "login-broker.log",
})
_LEGACY_LOCK_PREFIXES = (
    "account-pools.lock",
    "account-ledger.lock",
    "detected-paths.lock",
    "executor-policy.lock",
    "host-context.lock",
    "login-broker-v5.lock",
    "onboarding-offered.lock",
    "orphan-gc-retry.lock",
    "queue-state.lock",
    "rotation-cursor.lock",
)
_MIGRATE_SUBTREES = ("native-accounts", "runs", "model-catalog", "login-enrollments")


def _rewrite_value(value, old_prefix: Path, new_prefix: Path, stats: dict):
    if isinstance(value, dict):
        return {k: _rewrite_value(v, old_prefix, new_prefix, stats) for k, v in value.items()}
    if isinstance(value, list):
        return [_rewrite_value(v, old_prefix, new_prefix, stats) for v in value]
    if isinstance(value, str) and value:
        norm_old = os.path.normcase(os.path.normpath(str(old_prefix)))
        norm_val = os.path.normcase(os.path.normpath(value))
        sep = "\\" if "\\" in value else "/"
        if norm_val == norm_old:
            stats["rewrittenStrings"] += 1
            return str(new_prefix)
        if norm_val.startswith(norm_old + os.sep):
            rel = os.path.normpath(value)[len(str(old_prefix)) :].lstrip("\\/")
            stats["rewrittenStrings"] += 1
            updated = str(new_prefix / rel)
            return updated.replace("\\", "/") if sep == "/" else updated
    return value


def _legacy_targets(directory: Path) -> list[Path]:
    targets: list[Path] = []
    if not directory.is_dir():
        return targets
    for item in sorted(directory.iterdir()):
        name = item.name
        if (
            name in _LEGACY_ROOT_NAMES
            or name in _LEGACY_LOCK_PREFIXES
            or name.startswith("account-pools.json.bak-")
            or name.startswith("guanjia.pre-schema-")
        ):
            targets.append(item)
    locks_dir = directory / "locks"
    if locks_dir.is_dir():
        for item in sorted(locks_dir.iterdir()):
            if item.name.startswith("desktop-") and item.name.endswith(".lock"):
                backend = item.name.removeprefix("desktop-").removesuffix(".lock")
                if backend not in REGISTRY:
                    targets.append(item)
    return targets


def _move_or_dedup(src: Path, dst: Path, *, apply: bool, cleanup: bool, report: dict) -> None:
    if fs_safety.is_link_or_junction(src):
        return
    if not dst.exists():
        report["move"].append({"from": str(src), "to": str(dst)})
        if apply:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
    else:
        report["alreadyInTarget"].append(str(src))
        if apply and cleanup:
            report["removeDuplicates"].append(str(src))
            if src.is_dir():
                fs_safety.rmtree_force(src)
            else:
                src.unlink(missing_ok=True)


def migrate(old_dir: str | Path, *, target_dir: str | Path | None = None,
            apply: bool = False, cleanup: bool = False) -> dict:
    old = Path(old_dir).expanduser().resolve()
    target = Path(target_dir).expanduser().resolve() if target_dir is not None else data_dir().resolve()
    if not old.is_dir():
        raise FileNotFoundError(f"旧数据目录不存在: {old}")
    if os.path.normcase(str(old)) == os.path.normcase(str(target)):
        raise ValueError(f"旧目录与目标目录相同: {target}")

    report: dict = {
        "dryRun": not apply,
        "cleanup": bool(cleanup),
        "oldDir": str(old),
        "targetDir": str(target),
        "move": [],
        "alreadyInTarget": [],
        "removeDuplicates": [],
        "dbRowsUpdated": 0,
        "rewrittenStrings": 0,
        "legacyFiles": [],
    }

    for sub in _MIGRATE_SUBTREES:
        src_sub = old / sub
        if not src_sub.is_dir():
            continue
        if sub == "native-accounts":
            for bdir in sorted(src_sub.iterdir()):
                if not bdir.is_dir():
                    continue
                for prof in sorted(bdir.iterdir()):
                    _move_or_dedup(prof, target / sub / bdir.name / prof.name,
                                   apply=apply, cleanup=cleanup, report=report)
        else:
            for item in sorted(src_sub.iterdir()):
                _move_or_dedup(item, target / sub / item.name,
                               apply=apply, cleanup=cleanup, report=report)

    if db.db_path(target).is_file():
        if apply:
            with db.transaction(target) as conn:
                rows = conn.execute("SELECT backend, account, meta_json FROM account_pools").fetchall()
                for row in rows:
                    before = json.loads(row["meta_json"])
                    stats = {"rewrittenStrings": 0}
                    after = _rewrite_value(before, old, target, stats)
                    if stats["rewrittenStrings"]:
                        report["dbRowsUpdated"] += 1
                        report["rewrittenStrings"] += stats["rewrittenStrings"]
                        conn.execute(
                            "UPDATE account_pools SET meta_json = ? WHERE backend = ? AND account = ?",
                            (json.dumps(after, ensure_ascii=False), row["backend"], row["account"]),
                        )
        else:
            with db.connect(target) as conn:
                rows = conn.execute("SELECT meta_json FROM account_pools").fetchall()
                for row in rows:
                    stats = {"rewrittenStrings": 0}
                    _rewrite_value(json.loads(row["meta_json"]), old, target, stats)
                    if stats["rewrittenStrings"]:
                        report["dbRowsUpdated"] += 1
                        report["rewrittenStrings"] += stats["rewrittenStrings"]

    legacy = _legacy_targets(target) + _legacy_targets(old)
    report["legacyFiles"] = [str(p) for p in legacy]
    if apply and cleanup:
        for path in legacy:
            if path.is_dir():
                fs_safety.rmtree_force(path)
            else:
                path.unlink(missing_ok=True)
        for root_walk, dirs, files in os.walk(old, topdown=False):
            cur = Path(root_walk)
            if cur == old:
                continue
            try:
                if not any(cur.iterdir()):
                    cur.rmdir()
            except OSError:
                pass
    return report
