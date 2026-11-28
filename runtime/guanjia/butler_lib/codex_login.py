"""codex ChatGPT 浏览器登录编排：app-server ``account/login/start`` → authUrl → 完成通知。

本模块作为 BrowserLogin.launch 的子进程入口（同 antigravity_login 模式）：拉起一个
app-server 会话（CODEX_HOME 指向登录中的隔离账号目录），取 authUrl 打到 stdout
（LoginJobs 看门狗经 link_from 捕获展示给用户），等 ``account/login/completed``
通知后核验身份并退出。OAuth 回调端口（1455）由 codex 二进制自己监听，客户端
只负责展示 URL 与等待完成。成功退出码 0；失败打印 GUANJIA_LOGIN_ERROR=… 后
退出码 1（account_login.report_failure 的既定协议）。
"""
from __future__ import annotations

import hashlib
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from .account_login import report_failure
from .backend_runtime import redact

LOGIN_TIMEOUT_S = 540        # LoginJobs 看门狗 600s 硬超时，先于它收尾
PROBE_TIMEOUT_S = 30


def accept_url(url) -> bool:
    return url.netloc.casefold() == "auth.openai.com"


def identity_digest(identity: str) -> str:
    return hashlib.sha256(identity.strip().casefold().encode("utf-8")).hexdigest()


def identity_fields(email: str) -> dict:
    label = email.strip()
    return {"identityDigest": identity_digest(label),
            "identityLabel": label[:2] + "…" + label[-2:] if len(label) > 4 else label}


def has_credentials(home: Path) -> bool:
    """auth.json 存在且非空（只当登录已完成的旁证，身份必须经 account/read 核验）。"""
    path = Path(home) / "auth.json"
    try:
        return path.is_file() and not path.is_symlink() and path.stat().st_size > 0
    except OSError:
        return False


def run(executable: str, home: str) -> None:
    """登录子进程入口：python -u -c <entry> <runtime_root> <codex.exe> <account_home>"""
    from . import codex_app_server as server

    account_home = Path(home)
    session = None
    login_id = None
    completed: dict | None = None
    exit_code = 1
    try:
        session = server._Session(server.spawn(executable, account_home, account_home))
        session.call("initialize", {"clientInfo": server.CLIENT_INFO,
                                    "capabilities": {"experimentalApi": True}},
                     deadline=time.monotonic() + PROBE_TIMEOUT_S)
        started = session.call("account/login/start", {"type": "chatgpt"},
                               deadline=time.monotonic() + PROBE_TIMEOUT_S)
        login_id = started.get("loginId") if isinstance(started.get("loginId"), str) else None
        auth_url = started.get("authUrl")
        if not (isinstance(auth_url, str) and auth_url.startswith("https://")):
            report_failure("link_unavailable")
            sys.exit(1)
        print(auth_url, flush=True)
        deadline = time.monotonic() + LOGIN_TIMEOUT_S
        while completed is None and time.monotonic() < deadline:
            try:
                # loginId 在手：等满授权窗（LOGIN_TIMEOUT_S），poll 有帧即返回、
                # 服务端请求照常应答，长阻塞安全；缺失时只给探测级预算——completed
                # 通知认不到 loginId 就没意义。
                frame = session.poll(deadline if login_id
                                     else time.monotonic() + PROBE_TIMEOUT_S)
            except server.WaitTimeout:
                break  # 授权超时：落入下方 cancel + expired 收尾
            if not frame.get("method"):
                continue
            if frame.get("id") is not None:
                session.answer_server_request(frame)
                continue
            if str(frame["method"]) == "account/login/completed":
                params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
                if login_id and isinstance(params.get("loginId"), str) \
                        and params["loginId"] != login_id:
                    continue
                completed = params
        if completed is None:
            if login_id:
                session.write({"jsonrpc": "2.0", "id": session.next_request_id(),
                               "method": "account/login/cancel",
                               "params": {"loginId": login_id}})
            report_failure("expired")
            sys.exit(1)
        if completed.get("success") is not True:
            report_failure("authorization_failed")
            sys.exit(1)
        probe = server.probe_static(executable, account_home)
        if probe.get("status") == "authenticated" and isinstance(probe.get("email"), str) \
                and probe["email"].strip():
            exit_code = 0
            sys.exit(0)
        report_failure("identity_unverified")
        sys.exit(1)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"codex login error: {redact(str(exc))}", file=sys.stderr, flush=True)
        report_failure("authorization_failed")
        sys.exit(1)
    finally:
        if session is not None:
            session.close()
