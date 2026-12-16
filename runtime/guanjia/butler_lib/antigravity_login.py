"""Register one Antigravity profile through a browser loopback callback."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import sys
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from . import antigravity_network
from .antigravity_profile import TOKEN_FILE
from .account_login import report_failure, retry_transient_http
from .backend_core import NoRedirect as _NoRedirect
from .secrets import redact
from .storage import write_json

_AUTHORIZE = "https://accounts.google.com/o/oauth2/auth"
_TOKEN = "https://oauth2.googleapis.com/token"
_IDENTITY = "https://openidconnect.googleapis.com/v1/userinfo"
_SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/cclog",
    "https://www.googleapis.com/auth/experimentsandconfigs",
    "https://www.googleapis.com/auth/aicode",
    "openid",
)
# Identify the installed desktop OAuth client configuration at runtime.
_CLIENT_HASH = "bf00c418024ba6bf606ccdc37120976e41bc429dd1d46ecf16a729aa532626ea"
_PAIR_HASH = "1d2f041093fd95aa8995a038c711d50a7960da09a505381c09a745d6ad0ecc60"

def client_material(executable: Path) -> tuple[str, str]:
    env_id = os.environ.get("GUANJIA_AGY_OAUTH_CLIENT_ID", "").strip()
    env_secret = os.environ.get("GUANJIA_AGY_OAUTH_CLIENT_SECRET", "").strip()
    if env_id or env_secret:
        if not env_id or not env_secret:
            raise ValueError("需同时设置 GUANJIA_AGY_OAUTH_CLIENT_ID 与 GUANJIA_AGY_OAUTH_CLIENT_SECRET")
        return env_id, env_secret

    data = executable.read_bytes()

    def match(pattern, fingerprint):
        found = list(dict.fromkeys(item.group().decode("ascii") for item in re.finditer(pattern, data)))
        verified = next(
            (val for val in found if hashlib.sha256(val.encode("ascii")).hexdigest() == fingerprint),
            None,
        )
        if verified is not None:
            return verified, found
        return (found[0] if len(found) == 1 else None), found

    client, client_candidates = match(
        rb"[0-9]{8,16}-[A-Za-z0-9_-]{20,48}\.apps\.googleusercontent\.com", _CLIENT_HASH
    )
    pairing, pairing_candidates = match(rb"GOCSPX-[A-Za-z0-9_-]{28}", _PAIR_HASH)
    if not client or not pairing:
        raise ValueError(
            f"本机 Antigravity 版本的浏览器授权配置未识别 "
            f"(executable={executable.name}, bytes={len(data)}, "
            f"client_candidates={len(client_candidates)}, pairing_candidates={len(pairing_candidates)})"
        )
    return client, pairing

def _json(request: Request) -> dict:
    if message := antigravity_network.proxy_error():
        raise ValueError(message)
    handlers = [_NoRedirect()]
    if proxy := antigravity_network.proxy():
        handlers.append(ProxyHandler({"http": proxy, "https": proxy}))
    with build_opener(*handlers).open(request, timeout=15) as response:
        value = json.loads(response.read(65_537))
    if not isinstance(value, dict):
        raise ValueError("授权响应格式不正确")
    return value

def exchange(code: str, verifier: str, redirect: str, client: str, pairing: str) -> dict:
    token = retry_transient_http(
        lambda: _json(Request(_TOKEN, data=urlencode({
            "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "redirect_uri": redirect, "client_id": client, "client_secret": pairing,
        }).encode("ascii"), headers={"Content-Type": "application/x-www-form-urlencoded"})),
        delay_s=0.5,
    )
    access, refresh, seconds = token.get("access_token"), token.get("refresh_token"), token.get("expires_in")
    if (not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh
            or type(seconds) is not int or not 0 < seconds <= 86_400):
        raise ValueError("授权响应缺少可保存的凭据")
    identity = retry_transient_http(
        lambda: _json(Request(_IDENTITY, headers={"Authorization": "Bearer " + access})),
        delay_s=0.5,
    )
    email = identity.get("email")
    if identity.get("email_verified") is not True or not isinstance(email, str) or "@" not in email:
        raise ValueError("Google 未确认账号身份")
    expiry = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    return {"auth_method": "consumer", "id_token_email": email,
            "token": {"access_token": access, "refresh_token": refresh, "token_type": "Bearer",
                      "expiry": expiry.isoformat().replace("+00:00", "Z")}}

def browser_flow(directory: Path, client: str, pairing: str, *, timeout: int = 540) -> bool:
    if message := antigravity_network.proxy_error():
        print(message, flush=True)
        report_failure("authorization_failed")
        return False
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    outcome = None

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def log_message(self, *_args):
            pass

        def reply(self, status, message):
            data = ("<!doctype html><meta charset=utf-8><title>管家授权</title><p>" + message + "</p>").encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            nonlocal outcome
            try:
                parsed = urlsplit(self.path)
                params = parse_qs(parsed.query, max_num_fields=24)
            except ValueError:
                self.reply(400, "授权回调格式无效。")
                return
            if self.headers.get("Host") not in allowed_hosts or parsed.path != "/oauth2callback":
                self.reply(404, "授权回调地址无效。")
                return
            received = params.get("state", [])
            if len(received) != 1 or not secrets.compare_digest(received[0].encode(), state.encode()):
                self.reply(400, "授权请求已失效，请从管家设置页重新打开。")
                return
            codes = params.get("code", [])
            if params.get("error") or len(codes) != 1 or not 0 < len(codes[0]) <= 2048:
                outcome = "authorization_denied"
                self.reply(400, "未完成授权，可以在管家中重试。")
                return
            try:
                saved = exchange(codes[0], verifier, redirect, client, pairing)
            except (OSError, ValueError):
                outcome = "authorization_failed"
                self.reply(502, "授权回执无法核验，请回管家查看。")
                return
            try:
                target = directory / TOKEN_FILE
                write_json(target, saved)
                target.chmod(0o600)
            except (OSError, ValueError):
                outcome = "profile_save_failed"
                self.reply(502, "授权已核验，账号档案保存失败，请回管家查看。")
                return
            outcome = True
            self.reply(200, "授权已核验，可以关闭此页并返回管家。")

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        host = f"localhost:{port}"
        allowed_hosts = frozenset((host, f"127.0.0.1:{port}", f"[::1]:{port}"))
        redirect = f"http://{host}/oauth2callback"
        server.timeout = 0.5
        print(_AUTHORIZE + "?" + urlencode({
            "client_id": client, "redirect_uri": redirect, "response_type": "code",
            "access_type": "offline", "prompt": "select_account consent", "scope": " ".join(_SCOPES),
            "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        }), flush=True)
        deadline = time.monotonic() + timeout
        while outcome is None and time.monotonic() < deadline:
            server.handle_request()
    if outcome is True:
        return True
    report_failure(outcome or "expired")
    return False

def run(executable: str, directory: str) -> None:
    try:
        client, pairing = client_material(Path(executable))
    except (OSError, ValueError) as exc:
        print(
            f"antigravity_login: client material check failed for {redact(executable)}: "
            f"{type(exc).__name__}: {redact(str(exc))}",
            file=sys.stderr,
            flush=True,
        )
        report_failure("incompatible_version")
        sys.exit(1)
    sys.exit(0 if browser_flow(Path(directory), client, pairing) else 1)
