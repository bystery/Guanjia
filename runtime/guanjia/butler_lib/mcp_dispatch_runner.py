"""Run a submitted order in a detached process and persist its final result.

执行进程（原生 CLI）挂死时 runner 不能永久存活：看门狗按空闲/绝对上限触发，
先把超时证据落成 chain-result，再杀掉自身进程树。
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

# 检查粒度：看门狗只做粗粒度判活，30s 足够且不扰动 runner 主线程。
WATCH_INTERVAL_S = 30
DEFAULT_MAX_RUNTIME_S = 21600
DEFAULT_IDLE_TIMEOUT_S = 900
MAX_RUNTIME_ENV = "GUANJIA_RUN_MAX_RUNTIME_S"
IDLE_TIMEOUT_ENV = "GUANJIA_RUN_IDLE_TIMEOUT_S"
IDLE_ERROR_CODE = "E_RUNNER_IDLE_TIMEOUT"
MAX_ERROR_CODE = "E_RUNNER_TIMEOUT"
# 活动证据按固定优先级取单一来源：native-frame.json（逐帧更新，WorkBuddy）
# 优先于 native-io.log（Qoder 等驱动日志），两者都缺失才放弃活动判定。
ACTIVITY_FILES = ("native-frame.json", "native-io.log")
NATIVE_REPLY_FILENAME = "native-reply.txt"
# 超时抢占终态后，主线程迟到的正常执行结果另存此后缀，供只读补证（不覆盖超时证据）。
LATE_RESULT_SUFFIX = ".normal"
_TIMEOUT_ERRORS = {
    "idle": (IDLE_ERROR_CODE,
             "执行进程被本地看门狗收尾，非执行者失败；已有产物可验收"
             "（空闲超时，勿整单重派，可继续查询同一 runId）"),
    "max": (MAX_ERROR_CODE,
            "执行进程被本地看门狗收尾，非执行者失败；已有产物可验收"
            "（超出绝对运行上限，勿整单重派，可继续查询同一 runId）"),
}


def _bootstrap_sys_path() -> None:
    """支持两种启动方式：`python -m butler_lib.mcp_dispatch_runner`（包内）与
    直接 `python .../butler_lib/mcp_dispatch_runner.py`（脚本；此时把上级目录
    ——即 routes.py 所在的 BASE_DIR——插入 sys.path）。"""
    if __package__ in (None, ""):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _env_seconds(name: str, default: int) -> int:
    """正整数环境变量；缺失/非法/非正数回退默认（不因配置手误让看门狗失效）。"""
    try:
        value = int(os.environ.get(name, ""))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def decide_timeout(now: float, started: float, last_activity: float | None,
                   idle_s: int, max_s: int) -> str | None:
    """看门狗触发判定（纯函数）：绝对上限优先于空闲上限。
    last_activity=None 表示无活动证据文件——只判绝对上限，绝不凭空判空闲。
    使用 >= 边界：恰好到达上限即触发。"""
    if now - started >= max_s:
        return "max"
    if last_activity is not None and now - last_activity >= idle_s:
        return "idle"
    return None


def activity_epoch(run_dir: Path) -> float | None:
    """活动证据 mtime（epoch）：按 ACTIVITY_FILES 顺序取第一个存在的文件。"""
    for name in ACTIVITY_FILES:
        try:
            return (Path(run_dir) / name).stat().st_mtime
        except OSError:
            continue
    return None


def read_native_reply(run_dir: Path) -> str:
    """读取累计流式文本（native-reply.txt）：缺失/不可读/非 UTF-8 按无文本处理，绝不抛错。"""
    try:
        raw = (Path(run_dir) / NATIVE_REPLY_FILENAME).read_bytes()
    except OSError:
        return ""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ""


def build_timeout_chain(order: dict, run_dir: Path, kind: str, elapsed_s: float) -> dict:
    """看门狗超时 chain-result（纯函数）：终态 unknown，不伪造 accepted/replyComplete；
    过程文本来自本 run 的流式累计，让主控能核对已有产物而不是误判“外部没干活”。"""
    error_code, message = _TIMEOUT_ERRORS[kind]
    text = read_native_reply(run_dir)
    receipt = {
        "accepted": False,
        "dispatchState": "unknown",
        "error_code": error_code,
        "error": message,
        "reply": text,
        "replySource": "stream" if text else "none",
        "partialReply": bool(text),
        "replyComplete": False,
        "streamChars": len(text),
    }
    return {
        "runId": order.get("runId"),
        "requestId": order.get("requestId"),
        "backend": order.get("backend"),
        "order": order,
        "accepted": False,
        "error": error_code,
        "receipt": receipt,
        "timeout": {"kind": kind, "elapsedSeconds": int(max(0.0, elapsed_s))},
        "processCleanup": {"by": "watchdog", "kind": kind},
    }


def _write_json_atomic(path: Path, value: dict) -> None:
  # 延迟导入：模块本身要能在 sys.path 未就绪的测试环境直接 import。
    from butler_lib.storage import write_json
    write_json(path, value)


def _claim_terminal(out_path: Path, payload: dict) -> bool:
    """终态抢占唯一入口：先序列化并校验非空，写临时文件后 os.link 原子建链
    抢占（Windows NTFS 目标存在即 FileExistsError）。磁盘永不出现 0 字节
    chain-result.json——序列化/落盘失败直接抛，绝不留下空占位堵死恢复。
    False 表示已有终态（正常完成/取消/超时）——调用方只退出，不杀树、不覆盖。"""
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    if not data.strip():
        raise ValueError("E_EMPTY_TERMINAL_JSON")
    raw = data.encode("utf-8")
    tmp = path.with_name(path.name + ".tmp." + str(os.getpid()))
    try:
        tmp.write_bytes(raw)
        try:
            os.link(str(tmp), str(path))  # 原子抢占：目标存在即 FileExistsError
        except FileExistsError:
            return False
        return True
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def write_timeout_result(run_dir: Path, order: dict, out_path: Path, kind: str,
                         elapsed_s: float) -> bool:
    """抢占并落超时 chain-result；已有终态返回 False。
    返回是否由本次写入；杀树仅在本次抢占成功时由调用方执行。"""
    return _claim_terminal(out_path, build_timeout_chain(order, run_dir, kind, elapsed_s))


def commit_normal_result(out_path: Path, chain: dict) -> bool:
    """主线程正常终态：与看门狗共用抢占，先到先赢。
    超时已落盘时不覆盖超时证据，把迟到的执行结果另存供只读补证。"""
    if _claim_terminal(out_path, chain):
        return True
    try:
        _write_json_atomic(Path(str(out_path) + LATE_RESULT_SUFFIX), chain)
    except Exception:
        pass  # 补证副产物写失败不影响已落盘的超时终态
    return False


def _kill_self_tree() -> None:
    """杀掉自身进程树（先落证据再收尾）；Windows 用 taskkill /T /F，POSIX 杀进程组。"""
    pid = os.getpid()
    try:
        if os.name == "nt":
            outcome = subprocess.run(
                ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=15)
            if outcome.returncode == 0:
                return
        else:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
  # 树杀失败也必须让 runner 自身退出：runner 活着会被恢复逻辑当成仍在执行，
  # 比留下孤儿子进程更难收拾（chain-result 已落盘，子进程随后由恢复侧观察）。
    os._exit(3)


def _watchdog(run_dir: Path, order: dict, out_path: Path, started: float,
              stop: threading.Event, *, clock=None, terminate=None,
              interval=None) -> None:
    """daemon 看门狗：判活 → 抢占终态 → 落超时证据 → 终止；主线程完成时经 stop 取消。
    clock/terminate/interval 仅用于注入模拟时钟与终止动作（默认走真实实现）。"""
    clock = time.time if clock is None else clock
    terminate = _kill_self_tree if terminate is None else terminate
    interval = WATCH_INTERVAL_S if interval is None else interval
    max_s = _env_seconds(MAX_RUNTIME_ENV, DEFAULT_MAX_RUNTIME_S)
    idle_s = _env_seconds(IDLE_TIMEOUT_ENV, DEFAULT_IDLE_TIMEOUT_S)
    while not stop.wait(interval):
        now = clock()
        kind = decide_timeout(now, started, activity_epoch(run_dir), idle_s, max_s)
        if kind is None:
            continue
        if stop.is_set():
            return  # 主线程已进入正常收尾，落盘/收尾交给它
        try:
            won = write_timeout_result(run_dir, order, out_path, kind, now - started)
        except Exception:
            won = True  # 落盘失败也不能留下永久存活的 runner，仍需终止
        if not won:
            return  # 已有终态：只退出，不杀树、不覆盖
        try:
            terminate()
        except Exception:
            pass  # 终止失败也必须让 runner 退出（证据已落盘，进程存活交给恢复侧）
        return


def _cancelled_chain(order: dict) -> dict:
    """排队等待期间被取消的终态 chain：未发送、已定态（cancelled），
    恢复/观察侧按既有取消语义收口，不会误判失联。"""
    return {
        "runId": order.get("runId"), "requestId": order.get("requestId"),
        "backend": order.get("backend"), "order": order,
        "accepted": False, "error": "E_CANCELLED_BEFORE_SEND",
        "receipt": {"accepted": False, "dispatchState": "cancelled",
                    "error_code": "E_CANCELLED_BEFORE_SEND",
                    "error": "任务在统一派工队列等待期间被取消，未发送任何执行者"},
        "processCleanup": {"by": "dispatch_queue", "kind": "cancelled"},
    }


def _refused_chain(order: dict, error_code, error) -> dict:
    """队列拒单（从未受理且自愈被拒）的终态 chain：not_sent 明确未发送。"""
    return {
        "runId": order.get("runId"), "requestId": order.get("requestId"),
        "backend": order.get("backend"), "order": order,
        "accepted": False, "error": error_code or "E_QUEUE_REFUSED",
        "receipt": {"accepted": False, "dispatchState": "not_sent",
                    "error_code": error_code or "E_QUEUE_REFUSED",
                    "error": error or "统一队列拒收该任务"},
    }


def main(argv: list) -> int:
    if len(argv) != 2:
        sys.stderr.write("usage: python -m butler_lib.mcp_dispatch_runner "
                         "<order.json> <chain-result 输出路径>\n")
        return 2
    order_path, out_path = Path(argv[0]), Path(argv[1])
    try:
        order = json.loads(order_path.read_text(encoding="utf-8"))
        if not isinstance(order, dict):
            raise ValueError("order.json 顶层不是 JSON object")
    except Exception as exc:
        sys.stderr.write("E_BAD_ORDER: %r\n" % exc)
        return 2

    import routes
    from butler_lib import process_identity

  # 活性证据：取消收口/失联观察需要"执行进程已消失"的硬证据，而 order 在
  # 派工时并不知道 runner pid。runner 自己落盘 pid，恢复只读它、绝不杀进程。
  # createTime 防 PID 复用；平台不支持时省略，旧恢复逻辑按 PID-only 回退。
    try:
        meta = {"pid": os.getpid(), "startedAt": routes._now_iso()}
        created = process_identity.create_time(os.getpid())
        if created is not None:
            meta["createTime"] = created
        routes.write_json(order_path.parent / "runner.pid", meta)
    except Exception as exc:
        sys.stderr.write("E_RUNNER_PID_WRITE_FAILED: %r\n" % (exc,))

    stop_watchdog = threading.Event()

    def _start_watchdog() -> None:
        """看门狗延迟起点：正常派工在 execute 前启动；排队派工由
        dispatch_queue.run_queued 在出槽后回调——排队期无活动证据文件，
        提前启动会把纯等待误判成空闲超时。"""
        threading.Thread(target=_watchdog,
                         args=(order_path.parent, order, out_path, time.time(),
                               stop_watchdog),
                         name="guanjia-runner-watchdog", daemon=True).start()

    try:
        try:
            if order.get("backend") in (None, ""):
              # 统一队列路径：backend 未定的订单由队列分配执行者与账号，
              # 出槽后才补齐订单并启动看门狗。取消以 run 目录的
              # cancel-request.json 为准（与原生取消同一通道）。
                from butler_lib import dispatch_queue
                chain = dispatch_queue.run_queued(
                    order, order_path.parent, routes.execute,
                    cancel_requested=lambda:
                        (order_path.parent / "cancel-request.json").is_file(),
                    on_launch=_start_watchdog)
                if isinstance(chain, dict) and chain.get("state") == "cancelled":
                    chain = _cancelled_chain(order)
                elif isinstance(chain, dict) and chain.get("state") == "refused":
                    chain = _refused_chain(order, chain.get("error_code"),
                                           chain.get("error"))
            else:
                _start_watchdog()
                chain = routes.execute(order)
        except Exception as exc:  # 执行层崩溃也要落 chain-result，不留永久 running
          # 队列模式补一刀排队条目回收（run_queued 等待期已自清理，这里兜住
          # 更早/更晚的窗口）；runner 即将退出，无自愈复活风险。
            if order.get("backend") in (None, ""):
                try:
                    from butler_lib import dispatch_queue
                    dispatch_queue.cancel(str(order.get("runId") or ""))
                except Exception as cleanup_exc:
                    sys.stderr.write("E_QUEUE_CLEANUP_FAILED: %r\n" % (cleanup_exc,))
            chain = {
                "accepted": False,
                "error": "E_RUNNER_EXCEPTION",
                "one_line_report": "runner 执行异常：%s: %s" % (type(exc).__name__, exc),
                "traceback": traceback.format_exc(limit=8),
            }
        if not isinstance(chain, dict):
            chain = {"accepted": False, "error": "E_RUNNER_BAD_CHAIN", "raw": repr(chain)}
    finally:
  # 正常完成先停看门狗，缩窄“回执已写、看门狗仍判超时”的竞态窗口。
        stop_watchdog.set()

    if not chain.get("same_run"):
        commit_normal_result(out_path, {
            **chain, "runId": order.get("runId"), "requestId": order.get("requestId"),
        })
    return 0 if chain.get("accepted") else 1


if __name__ == "__main__":
    _bootstrap_sys_path()
    sys.exit(main(sys.argv[1:]))