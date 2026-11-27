"""Launch the Windows filesystem watcher without a console and relay its events.

活性检查职责：daemon 线程按 observation.CHECK_INTERVAL_SECONDS 轮询
observation.liveness，原生心跳静默超窗且未落终态时经 monitor.mark_stalled
落盘 stalled-event.json，并向宿主转发一行 guanjia.stalled 事件。
stalled 只是提醒不是失败——不改判结果、不触发取消/重派；ps1 的 7200s
watchdog 仍是最终兜底，其事件行原样转发。
"""
import json
import subprocess
import sys
import threading
from pathlib import Path


def _liveness_loop(run_dir: Path, run_id: str, request_id: str, order: dict,
                   stop: threading.Event) -> None:
    """活性轮询：单次提醒纪律——同一静默段只落盘/转发一次，liveness 报
    真实进展（非 stalled）后重置静默段；终态文件出现即退出，不打扰已定态 run。"""
    try:
        from butler_lib import monitor, observation
    except ImportError:
        return  # 活性模块缺失时退化为纯 ps1 兜底，转发职责不受影响
    fired = False
    while not stop.wait(observation.CHECK_INTERVAL_SECONDS):
        if (run_dir / "chain-result.json").is_file() or (run_dir / "receipt.json").is_file():
            return
        try:
            live = observation.liveness(run_dir, order)
        except Exception:
            continue  # 观察异常宁可少提醒一轮，也不让线程崩溃带走活性检查
        if live is None:
            continue
        if not live.get("stalled"):
            fired = False  # 真实进展重置静默段
            continue
        if fired:
            continue
        evidence = live.get("evidence") or {}
        try:
            monitor.mark_stalled(run_dir, run_id, request_id, evidence)
        except OSError:
            continue  # 落盘失败不置 fired，下一轮重试
        event = {"type": "guanjia.stalled", "runId": run_id,
                 "requestId": request_id, **evidence}
  # 与 ps1 事件行同一字节通道输出，避免文本/二进制双层缓冲交错断行
        sys.stdout.buffer.write((json.dumps(event, ensure_ascii=False,
                                            separators=(",", ":")) + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()
        fired = True


def main(result_file: str, run_id: str, request_id: str) -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "guanjia"))
    from butler_lib import monitor

    run_dir = Path(result_file).parent
    if not run_dir.is_dir():
        # 派工回执路径与 runner 实际落盘根可能分叉（legacy 数据目录环境变量）；
        # 原路径不存在时回退到规范数据根下的同名 run 目录。
        from butler_lib import runtime_config
        canonical = runtime_config.data_dir() / "runs" / run_id / "chain-result.json"
        if canonical.parent.is_dir():
            run_dir = canonical.parent
            result_file = str(canonical)
    stop = threading.Event()
  # order.json 提供 managedSession/产物声明等活性检查输入；缺失或损坏
  # 不起线程——ps1 watchdog 仍兜底，转发职责不因辅助输入失效而中断。
    try:
        order = json.loads((run_dir / "order.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        order = None
    if isinstance(order, dict):
        threading.Thread(target=_liveness_loop,
                         args=(run_dir, run_id, request_id, order, stop),
                         daemon=True).start()
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
           str(Path(__file__).with_name("watch_run.ps1")), "-ResultFile", result_file,
           "-RunId", run_id, "-RequestId", request_id, "-SignalReady"]
    try:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NO_WINDOW) as watcher:
            for line in watcher.stdout:
                if line.strip() == b"guanjia.monitor.ready":
                    record = monitor.read_expected(run_dir)
                    if record and record.get("requestId") == request_id:
                        try:
                            monitor.confirm(run_dir, run_id)
                        except (OSError, ValueError):
                            pass
                else:
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
            return watcher.wait()
    finally:
        stop.set()


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))