"""Qoder native session resume, bound to a persistent CLI config directory."""
from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

from . import managed_cli, runs_store
from .driver_exec import DRIVERS_DIR, NODE, NO_WINDOW, driver_result_receipt, hidden_console_kwargs, parse_driver_output, timeout_receipt
from .session_io import NativeTurnFiles
from .secrets import redact
from .backend_core import same_path, verify_project
from .storage import read_native_reply_preview, write_json
from .process_identity import end_process
from .run_control import popen

_RUN_ID = re.compile(r"w-butler-[a-f0-9]{32}")

_REFUSALS = {
    "E_MANAGED_RUN_NOT_FOUND": "续聊订单缺少可核验的上一轮 runId（managedPreviousRunId），拒绝续聊",
    "E_MANAGED_IDENTITY_UNVERIFIED": "上一轮回执的 native session 或项目路径与本轮订单不一致，身份校验未过",
    "E_NATIVE_SESSION_NOT_FOUND": "上一轮 native-io.log 未定位到该 native session 证据，无法核验会话存在",
}


def attach_partial_receipt(run_dir: Path, receipt: dict) -> dict:
    """取消/本地超时回执补流式文本：这两个分支会丢弃驱动产物，没有 stream
    兜底主控就会误判“外部没干活”。只改回复字段，accepted/dispatchState 原样。"""
    existing = receipt.get("reply")
    if isinstance(existing, str) and existing.strip():
        return receipt
    text, read_error = read_native_reply_preview(run_dir)
    if read_error is not None:
        receipt = {**receipt, "partialReplyReadError": read_error}
    if not text:
        return receipt
    return {**receipt, "reply": text, "replySource": "stream", "partialReply": True,
            "replyComplete": False, "streamChars": len(text)}


def _previous_context(runs_root: Path, profile: dict, cwd: Path) -> tuple[dict | None, str | None]:
    """会话文件定位 + 身份核验：native session 三重校验（SQLite 链上回执 + 同项目 + 本机 I/O 证据）。"""
    prev_id = profile.get("managedPreviousRunId")
    if not isinstance(prev_id, str) or not _RUN_ID.fullmatch(prev_id):
        return None, "E_MANAGED_RUN_NOT_FOUND"
    prev_dir = runs_root / prev_id
    chain = runs_store.result_of(runs_store.get(prev_id)) or {}
    receipt = chain.get("receipt") or {}
    if (receipt.get("dispatchState") == "not_sent"
            or (receipt.get("dispatchState") == "cancelled"
                and receipt.get("error_code") == "E_CANCELLED_BEFORE_SEND")):
        try:
            receipt, confirmed_id = managed_cli.resumable_turn(
                runs_root, managed_cli.prior_order(runs_root, prev_id))
        except ValueError:
            return None, "E_MANAGED_IDENTITY_UNVERIFIED"
        prev_dir = runs_root / confirmed_id
        chain = runs_store.result_of(runs_store.get(confirmed_id)) or {}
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
    files = NativeTurnFiles(run_dir)
    started = time.monotonic()
    try:
        spawn_kwargs = hidden_console_kwargs() if driver == "qoder_turn.mjs" else {"creationflags": NO_WINDOW}
        proc = popen([NODE.require(), str(DRIVERS_DIR / driver), str(cfg_path)],
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, **spawn_kwargs)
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
        if files.cancel_requested():
            observed = files.read_progress()
            # The native turn can finish before the SDK driver drains its final receipt.
            if observed.get("state") != "completed" or not observed.get("nativeSessionId"):
                cancel_at = now
                break
    if timed_out or cancel_at is not None:
        local_stop = end_process(proc)
    if timed_out or cancel_at is not None:
        try:
            out, err = proc.communicate(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            end_process(proc)
    out_s = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out or "")
    err_s = err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err or "")
    elapsed = int((time.monotonic() - started) * 1000)
    if timed_out:
        return attach_partial_receipt(run_dir, {
            **timeout_receipt(started, timeout_s), "localStopEvidence": local_stop,
            "cancelForwarded": False, "nativeInterruptSupported": False})
    if cancel_at is not None:
        result = parse_driver_output(out_s)
        if result is not None and result.get("dispatchState") == "completed":
            return driver_result_receipt(result, stdout=out_s, stderr=err_s, exit_code=proc.returncode,
                                         elapsed_ms=elapsed, log_base=cfg_path)
        observed = files.read_progress()
        stopped = local_stop in ("process_tree", "process_group")
        message = ("已按停止请求终止本地驱动进程树；Qoder SDK 未验证协议级 interrupt"
                   if stopped else "本地驱动已退出，Qoder 原生停止及子进程状态未获确认")
        return attach_partial_receipt(run_dir, {
            "accepted": False, "dispatchState": "cancelled" if stopped else "unknown",
            "error_code": "E_CANCELLED" if stopped else "E_NATIVE_CANCEL_UNVERIFIED",
            "error": message,
            "cancelForwarded": False, "nativeInterruptSupported": False,
            "localStopEvidence": local_stop, "stopMechanism": local_stop,
            "native_session_id": observed.get("nativeSessionId"),
            "nativeInit": {"cwd": observed.get("projectPath")},
            "elapsed_ms": elapsed})
    return driver_result_receipt(parse_driver_output(out_s), stdout=out_s, stderr=err_s,
                                 exit_code=proc.returncode, elapsed_ms=elapsed, log_base=cfg_path)


def run(driver: str, config_name: str, cfg: dict, native_profile: Path,
        prompt: str, cwd: Path, run_dir: Path, profile: dict, timeout_s: int | None) -> dict:
    """Create or resume the actual native session in this managed workspace."""
    files = NativeTurnFiles(run_dir)
    runs_root = run_dir.parent
    resume = profile.get("nativeSessionId")
    fingerprint = "qoder-profile:" + native_profile.name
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
    store = native_profile
    if resume:
        if not re.fullmatch(r"[a-zA-Z0-9-]{1,100}", resume):
            return {"accepted": False, "dispatchState": "not_sent", "error_code": "E_NATIVE_SESSION_NOT_FOUND"}
        if not any((store / "projects").glob(f"*/{resume}.jsonl")):
            return {"accepted": False, "dispatchState": "not_sent",
                    "error_code": "E_NATIVE_SESSION_NOT_FOUND"}
    if files.cancel_requested():
        return {"accepted": False, "dispatchState": "cancelled",
                "error_code": "E_CANCELLED_BEFORE_SEND",
                "error": "停止请求先于发送到达，本轮未发送", "cancelForwarded": False,
                "nativeInterruptSupported": False,
                "managedCredentialFingerprint": fingerprint}
    cfg = {**cfg, "prompt": prompt, "nativeSessionId": resume, "nativeConfigDir": str(store),
           "nativeProgressPath": str(files.progress_path)}
    project = str(Path(cwd).resolve())
    files.write_progress(state="running", nativeSessionId=None, cancelForwarded=False,
                         projectPath=project, resumeMode=meta["mode"])
    result = _spawn_driver(driver, run_dir / config_name, cfg, run_dir, timeout_s)
    accepted = result.get("accepted") is True
    result["managedResume"] = meta
    result["managedCredentialFingerprint"] = fingerprint
    result["stopCapability"] = {"nativeInterrupt": False, "processTreeKill": True}
    result.setdefault("argv_flags", {}).update(
        permissionMode=cfg["permissionMode"], model=cfg["model"],
        reusedConversation=bool(resume), adapter=cfg["product"])
    observed = result.get("nativeInit") or {}
    native = result.get("native_session_id")
    path = observed.get("cwd")
    project_ok = verify_project(result, cwd, path)
    if accepted and (not native or (resume and native != resume)):
        accepted = False
        result.update(accepted=False, dispatchState="unknown", error_code="E_NATIVE_IDENTITY_UNVERIFIED")
    if project_ok:
        result["projectPath"] = project
        result["cwdSource"] = "native_init"
    result["nativeConfigDir"] = str(store)
    files.write_progress(state="completed" if accepted else result.get("dispatchState") or "unknown",
                         nativeSessionId=result.get("native_session_id"),
                         cancelForwarded=bool(result.get("cancelForwarded")),
                         localStopEvidence=result.get("localStopEvidence"),
                         projectPath=project, resumeMode=meta["mode"])
    return result
