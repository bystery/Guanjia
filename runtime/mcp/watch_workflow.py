# -*- coding: utf-8 -*-
"""Watch a Butler workflow state directory and report its completion.

工作流是异步的：主对话把本脚本挂成宿主后台任务，workflow-summary.json
落盘时输出一行 guanjia.workflow.completed 并退出；后台任务完成通知即唤醒
主会话收结果。没有这个后台任务，工作流结束不会主动唤醒会话。
runner.pid 由 workflow runner 写入 (pid, createTime)；若 runner 已退出却没有
summary，本脚本输出 guanjia.workflow.error(E_WORKFLOW_RUNNER_EXITED)，不会
无限空等；无法探活时按存活保守等待。

用法：pythonw -X utf8 watch_workflow.py <stateDir>
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "guanjia"))
from butler_lib import process_identity  # noqa: E402

POLL_SECONDS = 2.0


def _runner_alive(meta_path: Path):
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or type(meta.get("pid")) is not int:
        return None
    return process_identity.is_alive(meta["pid"], meta.get("createTime"))


def main(state_dir: str) -> int:
    directory = Path(state_dir)
    waited = 0.0
    while not directory.is_dir() and waited < 120:
        time.sleep(0.5)
        waited += 0.5
    if not directory.is_dir():
        print(json.dumps({"type": "guanjia.workflow.error", "stateDir": state_dir,
                          "error": "E_WATCH_DIR_MISSING"}, ensure_ascii=False), flush=True)
        return 1

    summary = directory / "workflow-summary.json"
    runner_pid = directory / "runner.pid"
    while not summary.is_file():
        alive = _runner_alive(runner_pid) if runner_pid.is_file() else None
        if alive is False:
            print(json.dumps({
                "type": "guanjia.workflow.error",
                "workflowId": directory.name,
                "stateDir": str(directory),
                "error": "E_WORKFLOW_RUNNER_EXITED",
                "detail": "工作流 runner 已退出且未写 workflow-summary.json",
            }, ensure_ascii=False), flush=True)
            return 1
        time.sleep(POLL_SECONDS)

    payload = {"type": "guanjia.workflow.completed", "workflowId": directory.name,
               "stateDir": str(directory), "summaryPath": str(summary)}
    try:
        data = json.loads(summary.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            for key in ("status", "ok", "workflowId", "failed", "cancelled"):
                if key in data:
                    payload[key] = data[key]
    except (OSError, ValueError):
        pass
    print(json.dumps(payload, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))