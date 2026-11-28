"""Qoder native session resume, bound to a persistent CLI config directory."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from pathlib import Path

from . import managed_cli
from .backend_runtime import (DRIVERS_DIR, NODE, NO_WINDOW, driver_result_receipt,
                              parse_driver_output, redact, same_path, timeout_receipt)
from .storage import write_json
from .workbuddy_session import _end_process

_RUN_ID = re.compile(r"w-butler-[a-f0-9]{32}")
NATIVE_REPLY_FILENAME = "native-reply.txt"

_REFUSALS = {
    "E_MANAGED_RUN_NOT_FOUND": "续聊订单缺少可核验的上一轮 runId（managedPreviousRunId），拒绝续聊",
    "E_MANAGED_IDENTITY_UNVERIFIED": "上一轮回执的 native session 或项目路径与本轮订单不一致，身份校验未过",
    "E_NATIVE_SESSION_NOT_FOUND": "上一轮 native-io.log 未定位到该 native session 证据，无法核验会话存在",
}


def _read_native_reply(run_dir: Path) -> str:
    """累计流式文本（native-reply.txt）：缺失/不可读/非 UTF-8 按无文本处理，绝不抛错。"""
    try:
        raw = (Path(run_dir) / NATIVE_REPLY_FILENAME).read_bytes()
    except OSError:
        return ""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ""


def attach_partial_receipt(run_dir: Path, receipt: dict) -> dict:
    """取消/本地超时回执补流式文本：这两个分支会丢弃驱动产物，没有 stream
    兜底主控就会误判“外部没干活”。只改回复字段，accepted/dispatchState 原样。"""
    text = _read_native_reply(run_dir)
    if not text:
        return receipt
    existing = receipt.get("reply")
    if isinstance(existing, str) and existing.strip():
        return receipt  # 回执自带回复时以它为准，流式文本不覆盖
    merged = dict(receipt)
    merged.update(reply=text, replySource="stream", partialReply=True,
                  replyComplete=False, streamChars=len(text))
    return merged


def auth_fingerprint(auth_dir: str, product: str) -> str:
    """凭据指纹：auth 文件 + Local State 的内容摘要（不解密、不外传）。
    凭据更新/账号轮换 → 指纹变化 → 续聊 fail-closed（E_MANAGED_ACCOUNT_CHANGED）。"""
    auth_file = {"qoder_cn": "auth.v1.dat", "qoder": "auth.v1.dat"}.get(product, "auth-v2.dat")
    digest = hashlib.sha256()
    for name in (auth_file, "Local State"):
        digest.update(name.encode())
        try:
            digest.update((Path(auth_dir) / name).read_bytes())
        except OSError:
            digest.update(b"\x00MISSING")
    return digest.hexdigest()


def _previous_context(runs_root: Path, profile: dict, cwd: Path) -> tuple[dict | None, str | None]:
    """会话文件定位 + 身份核验：native session 三重校验（链上回执 + 同项目 + 本机 I/O 证据）。"""
    prev_id = profile.get("managedPreviousRunId")
    if not isinstance(prev_id, str) or not _RUN_ID.fullmatch(prev_id):
        return None, "E_MANAGED_RUN_NOT_FOUND"
    prev_dir = runs_root / prev_id
    chain = managed_cli.read(prev_dir / "chain-result.json")
    receipt = chain.get("receipt") or {}
    if receipt.get("dispatchState") == "not_sent":
        try:
            receipt, confirmed_id = managed_cli.resumable_turn(
                runs_root, managed_cli.prior_order(runs_root, prev_id))
        except ValueError:
            return None, "E_MANAGED_IDENTITY_UNVERIFIED"
        prev_dir = runs_root / confirmed_id
        chain = managed_cli.read(prev_dir / "chain-result.json")
    native = profile.get("nativeSessionId")
    if chain.get("native_session_id") != native:
        return None, "E_MANAGED_IDENTITY_UNVERIFIED"
    project = receipt.get("projectPath")
    if not same_path(project, cwd):
        return None, "E_MANAGED_IDENTITY_UNVERIFIED"
    try:
        raw = (prev_dir / "native-io.log").read_bytes()
    except OSError:
        raw = b""
    if not isinstance(native, str) or native.encode() not in raw:
        return None, "E_NATIVE_SESSION_NOT_FOUND"
    return {"runId": prev_id, "nativeSessionId": native}, None


def _spawn_driver(driver: str, cfg_path: Path, cfg: dict, run_dir: Path, timeout_s: int | None) -> dict:
    """Popen 派工 + 停止请求轮询（离线测试可替换本函数仿真驱动回执）。
    timeout_s=None 完成驱动：不因执行时长杀执行者，进程退出或用户取消才收尾。"""
    write_json(cfg_path, cfg)
    started = time.monotonic()
    try:
        proc = subprocess.Popen([NODE.require(), str(DRIVERS_DIR / driver), str(cfg_path)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=NO_WINDOW, shell=False)
    except OSError as exc:
        return {"accepted": False, "dispatchState": "not_sent",
                "error": f"driver spawn failed: {redact(str(exc))}"}
    cancel_at = None
    local_stop = None
    timed_out = False
    out, err = b"", b""
    while True:
        try:
            out, err = proc.communicate(timeout=0.25)
            break
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        if timeout_s is not None and now - started > timeout_s:
            timed_out = True
            break
        if (run_dir / "cancel-request.json").is_file():
            observed = managed_cli.read(run_dir / "native-turn.json")
  # The native turn can finish before the SDK driver drains its final receipt.
            if observed.get("state") != "completed" or not observed.get("nativeSessionId"):
                cancel_at = now
                break
    if timed_out or cancel_at is not None:
        local_stop = _end_process(proc)
    if timed_out or cancel_at is not None:
        try:
            out, err = proc.communicate(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            _end_process(proc)
    out_s = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or "")
    err_s = err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err or "")
    elapsed = int((time.monotonic() - started) * 1000)
    if timed_out:
        return attach_partial_receipt(run_dir, {
            **timeout_receipt(started, timeout_s), "localStopEvidence": local_stop,
            "cancelForwarded": False, "nativeInterruptSupported": False})
    if cancel_at is not None:
        observed = managed_cli.read(run_dir / "native-turn.json")
        stopped = local_stop in ("process_tree", "process_group", "exited")
        return attach_partial_receipt(run_dir, {
            "accepted": False, "dispatchState": "cancelled", "error_code": "E_CANCELLED",
            "error": "已按停止请求终止驱动进程树；Qoder SDK 未验证协议级 interrupt，"
                     "停止为进程级（与适配器 stopTurn 同机制），非原生 interrupt",
            "cancelForwarded": False, "nativeInterruptSupported": False,
            "localStopEvidence": local_stop, "stopMechanism": "process_tree",
            "native_session_id": observed.get("nativeSessionId"),
            "nativeInit": {"cwd": observed.get("projectPath")},
            "elapsed_ms": elapsed, **({} if stopped else {
                "dispatchState": "unknown", "error_code": "E_NATIVE_CANCEL_UNVERIFIED"})})
    return driver_result_receipt(parse_driver_output(out_s), stdout=out_s, stderr=err_s,
                                 exit_code=proc.returncode, elapsed_ms=elapsed, log_base=cfg_path)


def run(driver: str, config_name: str, cfg: dict, adapter: str, auth_dir: str, product: str,
        prompt: str, cwd: Path, run_dir: Path, profile: dict, timeout_s: int | None,
        *, native_profile: Path | None = None) -> dict:
    """Create or resume the actual native session in this managed workspace."""
    runs_root = run_dir.parent
    resume = profile.get("nativeSessionId")
    fingerprint = ("qoder-profile:" + native_profile.name if native_profile
                   else "qoder-snapshot:" + Path(auth_dir).name + ":" + cfg["desktopIdentityDigest"]
                   if cfg.get("desktopIdentityDigest") else auth_fingerprint(auth_dir, product))
    meta = {"mode": "fresh_managed", "nativeResumeSupported": True}
    if resume:
        if profile.get("managedCredentialFingerprint") != fingerprint:
            return {"accepted": False, "dispatchState": "not_sent",
                    "error_code": "E_MANAGED_ACCOUNT_CHANGED",
                    "error": "续聊凭据指纹与本轮订单不一致（凭据更新或账号轮换），fail-closed 拒绝续聊",
                    "managedCredentialFingerprint": fingerprint}
        previous, error = _previous_context(runs_root, profile, cwd)
        if error:
            return {"accepted": False, "dispatchState": "not_sent", "error_code": error,
                    "error": _REFUSALS[error], "managedCredentialFingerprint": fingerprint}
        meta = {"mode": "native_resume", "nativeResumeSupported": True,
                "previousRunId": previous["runId"], "previousNativeSessionId": resume}
    store = native_profile or (runs_root / "managed-sessions" / profile["managedSessionId"] / "qoder-home")
    store.mkdir(parents=True, exist_ok=True)
    if resume:
        if not re.fullmatch(r"[a-zA-Z0-9-]{1,100}", resume):
            return {"accepted": False, "dispatchState": "not_sent", "error_code": "E_NATIVE_SESSION_NOT_FOUND"}
        if not any((store / "projects").glob(f"*/{resume}.jsonl")):
            return {"accepted": False, "dispatchState": "not_sent",
                    "error_code": "E_NATIVE_SESSION_NOT_FOUND"}
    if (run_dir / "cancel-request.json").is_file():
        return {"accepted": False, "dispatchState": "cancelled",
                "error_code": "E_CANCELLED_BEFORE_SEND",
                "error": "停止请求先于发送到达，本轮未发送", "cancelForwarded": False,
                "nativeInterruptSupported": False,
                "managedCredentialFingerprint": fingerprint}
    cfg = {**cfg, "prompt": prompt, "nativeSessionId": resume, "nativeConfigDir": str(store),
           "nativeProfile": native_profile is not None,
           "nativeProgressPath": str(run_dir / "native-turn.json")}
    project = str(Path(cwd).resolve())
    write_json(run_dir / "native-turn.json",
               {"state": "running", "nativeSessionId": None, "cancelForwarded": False,
                "projectPath": project, "resumeMode": meta["mode"], "updatedAt": time.time()})
    result = _spawn_driver(driver, run_dir / config_name, cfg, run_dir, timeout_s)
    accepted = result.get("accepted") is True
    result["managedResume"] = meta
    result["managedCredentialFingerprint"] = fingerprint
    result["stopCapability"] = {"nativeInterrupt": False, "processTreeKill": True}
    result.setdefault("argv_flags", {}).update(
        permissionMode=cfg["permissionMode"], model=cfg["model"],
        reusedConversation=bool(resume), adapter=adapter)
    observed = result.get("nativeInit") or {}
    native = result.get("native_session_id")
    path = observed.get("cwd")
    project_ok = isinstance(path, str) and Path(path).resolve() == Path(cwd).resolve()
    if accepted and (not native or (resume and native != resume) or not project_ok):
        accepted = False
        result.update(accepted=False, dispatchState="unknown", error_code="E_NATIVE_IDENTITY_UNVERIFIED")
    result["projectVerified"] = project_ok
    result["verification"] = {"project": "match" if project_ok else
                              ("unverified" if not path else "mismatch")}
    if project_ok:
        result["projectPath"] = project
        result["cwdSource"] = "native_init"
    result["nativeConfigDir"] = str(store)
    write_json(run_dir / "native-turn.json",
               {"state": ("completed" if accepted
                          else result.get("dispatchState") or result.get("error_code") or "unknown"),
                "nativeSessionId": result.get("native_session_id"),
                "cancelForwarded": bool(result.get("cancelForwarded")),
                "localStopEvidence": result.get("localStopEvidence"),
                "projectPath": project, "resumeMode": meta["mode"], "updatedAt": time.time()})
    return result
