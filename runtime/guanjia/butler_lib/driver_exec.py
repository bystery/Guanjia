"""Subprocess driver execution, stdio log capture, and driver receipt parsing."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from .dispatch_contract import NOT_SENT
from .install_paths import InstallPath, command_on_path, windows_install_candidates
from .process_identity import end_process
from .run_control import popen
from .secrets import redact
from .storage import write_json

ROOT = Path(__file__).resolve().parent.parent
ASSETS_ROOT = ROOT if (ROOT / "drivers").is_dir() else ROOT / "runtime" / "guanjia"
DRIVERS_DIR = ASSETS_ROOT / "drivers"
BRIDGES_DIR = ASSETS_ROOT / "bridges"
NODE = InstallPath("GUANJIA_NODE", command_on_path("node") or "node",
                   windows_install_candidates("nodejs", "node.exe"), ("node",))
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
WIN_CMDLINE_LIMIT = 32767
LOCAL_WAIT_UNCONFIRMED = "E_LOCAL_WAIT_UNCONFIRMED"
LOCAL_WAIT_MESSAGE = "本次本地观察未确认，远端可能仍在执行，继续查询同一 runId"


def hidden_console_kwargs() -> dict:
    """Return subprocess kwargs keeping Windows console grandchildren hidden.

    `CREATE_NO_WINDOW` gives the child no console, so un-hidden grandchildren
    allocate visible black console windows. `CREATE_NEW_CONSOLE` + `SW_HIDE`
    gives the tree one hidden console to inherit instead.
    """
    if os.name != "nt":
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": subprocess.CREATE_NEW_CONSOLE, "startupinfo": info}


def node_preload_args() -> tuple[str, ...]:
    """Return Node `--require` args enforcing `windowsHide` on Windows."""
    return ("--require", str(BRIDGES_DIR / "hide_windows_preload.cjs")) if os.name == "nt" else ()


def cmdline_transport_error(args) -> dict | None:
    """命令行预检：拦截 NUL 字节及 Windows 命令行超限，返回 not_sent + E_PROMPT_TRANSPORT_LIMIT。"""
    if any(isinstance(arg, str) and "\x00" in arg for arg in args):
        return {"accepted": False, "dispatchState": NOT_SENT,
                "error_code": "E_PROMPT_TRANSPORT_LIMIT",
                "error": "命令参数包含非法 NUL 字节，未发送。"}
    if os.name != "nt":
        return None
    command_line = subprocess.list2cmdline(args)
    length = len(command_line.encode("utf-16-le", errors="surrogatepass")) // 2 + 1
    if length <= WIN_CMDLINE_LIMIT:
        return None
    return {"accepted": False, "dispatchState": NOT_SENT,
            "error_code": "E_PROMPT_TRANSPORT_LIMIT",
            "error": (f"Prompt 经命令行 -p 传递超出 Windows 命令行上限（{length} > "
                      f"{WIN_CMDLINE_LIMIT} 个 UTF-16 代码单元，含终止符）；未发送、未裁剪。请改用支持 stdin/文件输入的"
                      "执行者，或在本轮目标中精简后重试。")}


def timeout_receipt(started: float, timeout_s: int | None) -> dict:
    return {"accepted": False,
            "error_code": LOCAL_WAIT_UNCONFIRMED,
            "dispatchState": "unknown",
            "error": (f"local wait unconfirmed after {timeout_s}s：{LOCAL_WAIT_MESSAGE}"
                      "（不视为远端失败或停止；已交付产物仍由 accept_order 独立核验）"),
            "elapsed_ms": int((time.monotonic() - started) * 1000)}


def parse_json_object(text: str) -> dict | None:
    """统一 JSON 解析入口：整体 json.loads → NDJSON 逐行取最后一个合法对象 →
    json.JSONDecoder().raw_decode 从首个 { 严格解析多行（含前导日志噪声）。
    顶层必须是 dict；不做正则猜测，解析不出返回 None。"""
    text = (text or "").strip()
    if not text:
        return None
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except ValueError:
        pass
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    if rows:
        return rows[-1]
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        return value if isinstance(value, dict) else None
    return None


def _receipt_shape_ok(value) -> bool:
    if not isinstance(value, dict) or not isinstance(value.get("accepted"), bool):
        return False
    return all(value.get(key) is None or isinstance(value.get(key), str)
               for key in ("dispatchState", "reply", "error"))


def parse_driver_output(stdout: str) -> dict | None:
    """驱动回执解析：统一入口 + 必需字段类型校验（accepted 必须是 bool）。"""
    value = parse_json_object(stdout)
    return value if value is not None and _receipt_shape_ok(value) else None


def write_io_logs(base: Path, stdout: str, stderr: str) -> dict:
    """完整 stdout/stderr 脱敏后落盘（<base>.stdout.log / <base>.stderr.log），
    回执只带摘要+日志路径。落盘失败不阻断派工，如实置 None。"""
    paths = {}
    try:
        base.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return {"stdout_log": None, "stderr_log": None}
    for key, suffix, text in (("stdout_log", "stdout", stdout), ("stderr_log", "stderr", stderr)):
        path = base.with_name(f"{base.name}.{suffix}.log")
        try:
            path.write_text(redact(text or ""), encoding="utf-8")
            paths[key] = str(path)
        except OSError:
            paths[key] = None
    return paths


def timeout_logs(base: Path, exc: subprocess.TimeoutExpired) -> dict:
    out, err = exc.stdout or b"", exc.stderr or b""
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    if isinstance(err, bytes):
        err = err.decode("utf-8", "replace")
    return write_io_logs(base, out, err)


def driver_result_receipt(result: dict | None, *, stdout: str, stderr: str, exit_code: int,
                          elapsed_ms: int, log_base: Path) -> dict:
    """驱动回执统一收尾：完整日志落盘 + 退出码交叉保留 + 预览附日志路径。
    解析失败/类型错 → E_DRIVER_OUTPUT_INVALID（执行终态未知，不伪造 not_sent）。"""
    logs = write_io_logs(log_base, stdout, stderr)
    if result is None:
        return {"accepted": False, "error_code": "E_DRIVER_OUTPUT_INVALID",
                "error": (f"driver output invalid; stdout_tail={redact(stdout)[-400:]}; "
                          f"stderr_tail={redact(stderr)[-400:]}; stdout_log={logs['stdout_log']}"),
                "elapsed_ms": elapsed_ms, "exit_code": exit_code, **logs}
    result["elapsed_ms"] = result.get("elapsed_ms") or elapsed_ms
    result["exit_code"] = exit_code
    result["stderr_tail"] = redact(stderr)[-600:] or None
    result.update(logs)
    if result.get("accepted") is True and exit_code != 0:
        result["accepted"] = False
        result["dispatchState"] = "unknown"
        result["error_code"] = result.get("error_code") or "E_DRIVER_EXIT_MISMATCH"
        result["error"] = ((result.get("error") or "")
                           + f"（驱动回执 accepted 但退出码 {exit_code} 非零，终态降级 unknown，继续查询同一 runId）").strip()
    return result


def _wait_driver(proc, timeout_s, cancel_requested, cancel_pipe):
    if cancel_requested is None:
        return proc.communicate(timeout=timeout_s)
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    while True:
        if not cancel_pipe.closed and cancel_requested():
            try:
                cancel_pipe.write(b"cancel\n")
            except BrokenPipeError:
                logging.getLogger(__name__).warning("Driver %s closed its cancellation pipe", proc.pid)
            finally:
                cancel_pipe.close()
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout_s)
        try:
            return proc.communicate(timeout=0.25 if remaining is None else min(0.25, remaining))
        except subprocess.TimeoutExpired:
            continue


def run_driver(driver: str, cfg_path: Path, cfg: dict, timeout_s: int | None = None, *,
               on_spawn=None, cancel_requested: Callable[[], bool] | None = None) -> dict:
    """派工给 drivers/*.mjs 薄驱动。驱动 stdout 只输出机器结果 JSON，stderr 诊断。
    timeout_s=None 完成驱动：subprocess 等待不带截止，进程退出即完成事件。"""
    write_json(cfg_path, cfg)
    t0 = time.monotonic()
    try:
        with ExitStack() as stack:
            driver_input = cancel_pipe = None
            if cancel_requested is not None:
                read_fd, write_fd = os.pipe()
                driver_input = stack.enter_context(os.fdopen(read_fd, "rb"))
                cancel_pipe = stack.enter_context(os.fdopen(write_fd, "wb", buffering=0))
            spawn_kwargs = hidden_console_kwargs() if driver == "qoder_turn.mjs" else {"creationflags": NO_WINDOW}
            proc = stack.enter_context(popen([NODE.require(), str(DRIVERS_DIR / driver), str(cfg_path)],
                                            stdin=driver_input, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            **spawn_kwargs))
            if driver_input is not None:
                driver_input.close()
            try:
                if on_spawn is not None:
                    on_spawn(proc.pid)
                stdout, stderr = _wait_driver(proc, timeout_s, cancel_requested, cancel_pipe)
            except subprocess.TimeoutExpired as exc:
                end_process(proc)
                exc.stdout, exc.stderr = proc.communicate()
                raise
            except BaseException:
                end_process(proc)
                proc.communicate()
                raise
    except subprocess.TimeoutExpired as exc:
        return {**timeout_receipt(t0, timeout_s), **timeout_logs(cfg_path, exc)}
    out = stdout.decode("utf-8", "replace")
    err = stderr.decode("utf-8", "replace")
    elapsed = int((time.monotonic() - t0) * 1000)
    return driver_result_receipt(parse_driver_output(out), stdout=out, stderr=err,
                                 exit_code=proc.returncode, elapsed_ms=elapsed, log_base=cfg_path)
