"""Offer Butler setup once on Qoder CN's first user prompt."""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime" / "guanjia"))

from butler_lib import catalog, managed_cli, runtime_config
from butler_lib.storage import file_lock, write_json


def _onboarding() -> str:
    if catalog.read_selection():
        return ""
    marker = runtime_config.data_dir() / "onboarding-offered.json"
    try:
        with file_lock(marker.with_suffix(".lock")):
            if marker.is_file() or catalog.read_selection():
                return ""
            write_json(marker, {"offered": True})
    except OSError:
        return ""
    return ("请先照常回答用户当前消息。回复末尾只附一次："
            "「提示：本对话尚未授权外部执行脚手架，如需将编码/调研任务分流至外部执行"
            "以节省主对话上下文，可随时让我打开『管家设置』进行配置。」"
            "用户选择现在配置时调用 guanjia_model_picker，优先使用宿主支持的界面，"
            "也可提供返回的 panelUrl。面板以当前能做什么与下一步开场；"
            "用户勾选并保存当前对话允许的执行者后，就绪状态即时更新，即可直接说目标派工。")


def _recovery() -> str:
    # pythonw（GUI 子系统）未被重定向时 sys.stdin 为 None，跳过而非崩溃。
    if sys.stdin is None:
        return ""
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return ""
        owner = payload.get("session_id")
        cwd = payload.get("cwd")
        if (not isinstance(owner, str) or not 1 <= len(owner) <= 200
                or not all(char.isalnum() or char in "-_:" for char in owner)):
            return ""
        # 把宿主明确给出的会话身份/工作区落盘，供 MCP 自动填充（复用 hook 注入链）。
        runtime_config.save_host_context(owner, cwd)
        context = (f"本轮主会话 ownerSessionId 为 {owner}：派工（guanjia_dispatch）传它；"
                   "查询/停止（guanjia_result / guanjia_stop）直接传 runId 可省略；"
                   "宿主报 unexpected parameter ownerSessionId/taskId 时（MCP schema 快照过期）"
                   "重启 MCP 或新开会话，或本轮省略该参数；"
                   "改码是否生效以 guanjia_status(detail=\"summary\") 的 codeStale 为准。")
        cwd_note = ""
        if isinstance(cwd, str) and Path(cwd).is_absolute():
            cwd_note = f" 宿主当前工作区 cwd 为 {cwd}。"
            configured = os.environ.get("GUANJIA_RUNS_ROOT")
            root = Path(configured) if configured else runtime_config.data_dir() / "runs"
            if _pending_scan_due(root):
                try:
                    pending = managed_cli.pending_for_project(
                        root, Path(cwd).resolve(), None)
                except (OSError, ValueError, RuntimeError) as exc:
                    pending = []
    # 可选扫描失败绝不能连带丢弃已经确认的 owner/cwd 上下文（串会话根因）。
                    if sys.stderr is not None:
                        print("guanjia hook pending scan failed: %s" % exc, file=sys.stderr)
                if pending:
                    context += (" 发现待验收的管家轮次 " + ", ".join(item["runId"] for item in pending)
                                + "。直接按 runId 回读原结果（ownerSessionId 可省略），"
                                  "独立验收后用对应 eventId 确认。")
        return context + cwd_note
    except (OSError, ValueError, RuntimeError):
        return ""


# 待验收扫描节流：hook 每句话都跑，但全量 journal+逐 run 读盘只在冷却窗口外做一次，
# 避免每条消息重型扫描。owner 上下文注入不受节流影响（轻量且自动填充必需）。
_PENDING_SCAN_COOLDOWN_S = 20.0


def _pending_scan_due(root: Path) -> bool:
    marker = runtime_config.data_dir() / "pending-scan.json"
    now = time.time()
    try:
        stamp = json.loads(marker.read_text(encoding="utf-8")).get("last_scan", 0)
        if now - float(stamp) < _PENDING_SCAN_COOLDOWN_S:
            return False
    except (OSError, ValueError, TypeError):
        pass
    try:
        write_json(marker, {"last_scan": now})
    except OSError:
        pass
    return True


def main():
    # 派工 worker 会话（runner 拉起）不注入任何管家上下文：onboarding 一旦被
    # worker 消费，用户本人反而永远看不到；owner/cwd 提示对 worker 也是噪声。
    if os.environ.get("GUANJIA_HOOK_ROLE") == "worker":
        return
    # 数据根由 runtime_config.data_dir() 统一裁决（GUANJIA_DATA_DIR >
    # GUANJIA_QODER_DATA_DIR > ~/.qoder-cn/guanjia），hook 不再自己搬环境变量：
    # 搬动会掩盖两个变量同时存在时的真实优先级。
    context = " ".join(filter(None, (_onboarding(), _recovery())))
    if not context or sys.stdout is None:
        return
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit",
        "additionalContext": context,
    }}, ensure_ascii=True))


if __name__ == "__main__":
    main()
