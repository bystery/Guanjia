"""Keep Antigravity CLI credentials in a per-account native file store."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

from .account_login import BrowserLogin, profile_directory, reported_failure
from .storage import write_json

CLI_DATA = Path(".gemini/antigravity-cli")
TOKEN_FILE = CLI_DATA / "antigravity-oauth-token"


def home(entry: dict) -> Path | None:
    reference = entry.get("nativeProfile")
    return profile_directory("antigravity", reference) if reference else None


def profile_env(base: dict, directory: Path) -> dict:
    env = {key: value for key, value in base.items() if key.upper() not in (
        "AGY_ADC_AUTH", "GOOGLE_APPLICATION_CREDENTIALS", "GEMINI_API_KEY", "GOOGLE_API_KEY",
        "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION",
    )}
    return {**env, "HOME": str(directory), "USERPROFILE": str(directory),
            "SSH_CONNECTION": "127.0.0.1 1234 127.0.0.1 22",
            # agy.exe 仅认精确小写 "true"；写 "1" 会继续拉起 --bg-updater/--version 弹出控制台窗口。
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}


def credentials(directory: Path) -> dict:
    path = directory / TOKEN_FILE
    if path.resolve() != path:
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) and value.get("auth_method") == "consumer" else {}


def identity(credential: dict) -> str | None:
    email, token = credential.get("id_token_email"), credential.get("token")
    if (isinstance(email, str) and "@" in email and isinstance(token, dict)
            and token.get("access_token") and token.get("refresh_token")):
        return hashlib.sha256(email.strip().casefold().encode("utf-8")).hexdigest()
    return None


def _enable_file_store(directory: Path) -> None:
    marker = directory / CLI_DATA / "cache/antigravity-keyring-unavailable"
    marker.parent.mkdir(parents=True)
    marker.touch(mode=0o600)
    now = time.time()
    os.utime(marker, (now, now + 10 * 365 * 86400))


def _identity_fields(credential: dict) -> dict:
    digest = identity(credential)
    if not digest:
        raise ValueError("当前 Antigravity 登录缺少可保存的账号凭据")
    return {"identityDigest": digest, "identityName": credential["id_token_email"].strip()}


def save_credentials(directory: Path, credential: dict) -> None:
    """刷新后写回隔离档案；不实现从本机导入，只允许写已隔离的 nativeProfile 目录。"""
    path = directory / TOKEN_FILE
    if path.resolve() != path:
        raise ValueError("Antigravity 凭据只能写入隔离账号档案")
    write_json(path, credential)
    path.chmod(0o600)
    if identity(credentials(directory)) != identity(credential):
        raise ValueError("Antigravity 凭据写回后回读失败")


def browser_login(executable, env):
    def launch(directory):
        directory.chmod(0o700)
        _enable_file_store(directory)
        root = str(Path(__file__).resolve().parents[1])
        entry = ("import sys; sys.path.insert(0, sys.argv[1]); "
                 "from butler_lib.antigravity_login import run; run(sys.argv[2], sys.argv[3])")
        return [sys.executable, "-u", "-c", entry, root, executable.require(), str(directory)], env()

    def confirm(directory, _output):
        saved = credentials(directory)
        if identity(saved):
            (directory / TOKEN_FILE).chmod(0o600)
            return _identity_fields(saved)
        return None

    def accept_url(url):
        return url.netloc == "accounts.google.com" and url.path in ("/o/oauth2/auth", "/o/oauth2/v2/auth")

    return BrowserLogin(launch, accept_url, confirm, failure_message=reported_failure)
