"""Completion-monitor watchdog configuration."""
import os

WATCHDOG_ENV = "GUANJIA_WATCHDOG_SECONDS"
WATCHDOG_DEFAULT_SECONDS = 7200
WATCHDOG_MIN_SECONDS = 60
WATCHDOG_MAX_SECONDS = 86400

def watchdog_seconds() -> int:
    """监视看门狗秒数：环境变量覆盖，非法值回退默认，clamp 到 60..86400。
    只决定提醒节奏，绝不据此杀任务。"""
    try:
        seconds = int(os.environ.get(WATCHDOG_ENV, "").strip())
    except ValueError:
        return WATCHDOG_DEFAULT_SECONDS
    return min(max(seconds, WATCHDOG_MIN_SECONDS), WATCHDOG_MAX_SECONDS)

DEFAULT_WATCHDOG_SECONDS = watchdog_seconds()
