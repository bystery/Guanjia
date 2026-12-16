"""CatxPassport OAuth browser login and isolated auth store for Miaoshou (CatPaw)."""
from __future__ import annotations

import hashlib
import http.server
import json
import logging
import os
import secrets
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import SplitResult, urlencode, urlsplit
from urllib.request import Request, build_opener

from .backend_core import NoRedirect

from .account_login import (
    BrowserLogin,
    LoginFailure,
    profile_directory,
    reported_failure,
    retry_transient_http,
)
from .secrets import redact
from .storage import write_json

GATEWAY_BASE = "https://catx.nocode.cn"
AGENT_BASE = "https://ai.catpaw.meituan.com"
_ALLOWED_AUTH_HOSTS = frozenset(("catpaw.meituan.com", "catx.nocode.cn"))
_ALLOWED_CALLBACK_HOSTS = _ALLOWED_AUTH_HOSTS | frozenset(("ai.catpaw.meituan.com",))
_LOGIN_TIMEOUT_S = 540.0
_POLL_INTERVAL_S = 1.5
_MAX_CALLBACK_BYTES = 65536


def home(entry: dict) -> Path | None:
    """Resolve the isolated native profile directory for one Miaoshou account."""
    reference = entry.get("nativeProfile")
    return profile_directory("miaoshou", reference) if reference else None


def identity_digest(uid: str) -> str:
    """Hash one Miaoshou stable userId into a deterministic account identity digest."""
    return hashlib.sha256(b"miaoshou-uid:" + str(uid).strip().encode("utf-8")).hexdigest()


def token_digest(token: str) -> str:
    """Hash one Miaoshou passport access token for short-lived cache keying."""
    return hashlib.sha256(b"miaoshou-token:" + token.encode("utf-8")).hexdigest()


def credentials(directory: Path) -> dict:
    """Read auth.json from an isolated profile directory without following symlinks."""
    path = directory / "auth.json"
    if path.is_symlink() or not path.is_file():
        return {}
    if path.resolve() != path.parent.resolve() / path.name:
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def token_from_credentials(cred: dict) -> str | None:
    """Extract a validated ASCII passport accessToken from auth.json data."""
    auth = cred.get("auth")
    token = auth.get("accessToken") if isinstance(auth, dict) else None
    if (not isinstance(token, str) or not token or not token.isascii()
            or any(ch.isspace() for ch in token)):
        return None
    return token


def uid_from_credentials(cred: dict) -> str | None:
    """Extract the validated CatPaw userId from auth.json data."""
    account = cred.get("account")
    uid = account.get("uid") if isinstance(account, dict) else None
    if isinstance(uid, int) and not isinstance(uid, bool):
        uid = str(uid)
    if not isinstance(uid, str) or not uid.strip() or not uid.isascii() or not uid.isprintable():
        return None
    return uid.strip()


def gateway_headers(token: str | None = None) -> dict[str, str]:
    """Build standard CatPaw external gateway headers."""
    headers = {"Accept": "application/json", "gray-set": "new-agent-sdk"}
    if token:
        headers["X-Auth-Token"] = token
    return headers


def gateway_get(path: str, *, query: dict | None = None, token: str | None = None, timeout: float = 10.0) -> dict:
    """Issue a GET request against the CatPaw personal gateway and parse its envelope."""
    url = f"{GATEWAY_BASE}{path}"
    if query:
        url = f"{url}?{urlencode(query)}"
    req = Request(url, headers=gateway_headers(token))
    with build_opener(NoRedirect()).open(req, timeout=timeout) as resp:
        data = json.loads(resp.read(1_000_000))
    if not isinstance(data, dict):
        raise ValueError("Gateway response must be a JSON object")
    return data


def allowed_link(url: SplitResult) -> bool:
    """Accept only official Miaoshou Passport login URLs over HTTPS."""
    return url.scheme == "https" and url.netloc in _ALLOWED_AUTH_HOSTS and "/passport/" in url.path


def _start_loopback(expected_state: str):
    """Start a local HTTP callback listener matching CatxPassportLoginProvider."""
    event = threading.Event()
    result: dict[str, str] = {}
    base_headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }
    allowed_hosts: frozenset[str] = frozenset()

    def _allowed_origin(origin: str | None) -> str | None:
        if not origin:
            return None
        parsed = urlsplit(origin)
        if parsed.scheme == "https" and parsed.netloc in _ALLOWED_CALLBACK_HOSTS and not parsed.path and not parsed.query:
            return origin
        return None

    class Handler(http.server.BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def log_message(self, format, *args):  # noqa: A002
            return

        def _cors_headers(self) -> dict[str, str] | None:
            origin = self.headers.get("Origin")
            if not origin:
                return dict(base_headers)
            allowed = _allowed_origin(origin)
            if allowed is None:
                return None
            return {
                **base_headers,
                "Access-Control-Allow-Origin": allowed,
                "Access-Control-Allow-Private-Network": "true",
                "Vary": "Origin",
            }

        def do_OPTIONS(self):
            if self.headers.get("Host") not in allowed_hosts or urlsplit(self.path).path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            headers = self._cors_headers()
            if headers is None:
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(204)
            for k, v in {**headers, "Access-Control-Allow-Methods": "POST, OPTIONS",
                         "Access-Control-Allow-Headers": "Content-Type"}.items():
                self.send_header(k, v)
            self.end_headers()

        def do_POST(self):
            if self.headers.get("Host") not in allowed_hosts or urlsplit(self.path).path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            headers = self._cors_headers()
            if headers is None:
                self.send_response(403)
                self.end_headers()
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self.send_response(400)
                self.end_headers()
                return
            if length < 0 or length > _MAX_CALLBACK_BYTES:
                self.send_response(413 if length > _MAX_CALLBACK_BYTES else 400)
                self.end_headers()
                return
            raw = self.rfile.read(length).decode("utf-8", "replace")
            ctype = (self.headers.get("Content-Type") or "").lower()
            token = state = None
            if "application/json" in ctype:
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = None
                if isinstance(body, dict):
                    token = body.get("token")
                    state = body.get("state")
            else:
                parsed = urllib.parse.parse_qs(raw, keep_blank_values=False)
                token = (parsed.get("token") or [None])[0]
                state = (parsed.get("state") or [None])[0]
            state_ok = isinstance(state, str) and secrets.compare_digest(state.encode("utf-8"), expected_state.encode("utf-8"))
            if not isinstance(token, str) or not token or not state_ok:
                html = "<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'><body>登录校验失败，请返回重试。</body></html>"
                self.send_response(400)
                for k, v in {**headers, "Content-Type": "text/html; charset=utf-8"}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
                return
            result["token"] = token
            event.set()
            html = "<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'><title>登录成功</title><h1>登录成功</h1><p>可关闭此页面并返回管家面板。</p></html>"
            self.send_response(200)
            for k, v in {**headers, "Content-Type": "text/html; charset=utf-8"}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    allowed_hosts = frozenset((f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port, event, result


def _verified_user(token: str) -> tuple[str, str]:
    """Fetch and validate user identity via /api/gateway/passport/current-user."""
    resp = retry_transient_http(
        lambda: gateway_get("/api/gateway/passport/current-user", token=token, timeout=10.0),
        delay_s=0.5,
    )
    if resp.get("code") != 0 or not isinstance(resp.get("data"), dict):
        raise ValueError("Gateway current-user verification failed")
    user = resp["data"]
    uid = user.get("userId")
    if isinstance(uid, int) and not isinstance(uid, bool):
        uid = str(uid)
    if not isinstance(uid, str) or not uid.strip() or not uid.isascii():
        raise ValueError("Gateway current-user returned invalid userId")
    name = str(user.get("userName") or user.get("mobile") or "").strip()
    return uid.strip(), name or f"妙手 {uid.strip()}"


def run(directory: Path) -> None:
    """Execute CatxPassport browser login and store auth.json inside directory."""
    try:
        cfg = gateway_get("/api/gateway/passport/login-config", timeout=10.0)
        entry_url = (cfg.get("data") or {}).get("loginEntryUrl")
        if cfg.get("code") != 0 or not isinstance(entry_url, str) or not allowed_link(urlsplit(entry_url)):
            raise ValueError("Invalid login-config")
    except (OSError, ValueError, TypeError) as exc:
        detail = f"{type(exc).__name__}: {redact(str(exc))}"
        logging.getLogger(__name__).warning("miaoshou login config failed: %s", detail)
        print(f"miaoshou_login link_unavailable: {detail}", file=sys.stderr, flush=True)
        raise LoginFailure("link_unavailable", f"未能生成授权链接（{detail}）") from exc

    state = uuid.uuid4().hex
    sid = uuid.uuid4().hex
    server = None
    event = threading.Event()
    callback_result: dict[str, str] = {}
    redirect_url = "http://127.0.0.1:0/callback"
    try:
        server, port, event, callback_result = _start_loopback(state)
        redirect_url = f"http://127.0.0.1:{port}/callback"
    except OSError:
        server = None

    try:
        parts = urlsplit(entry_url)
        query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        query.extend([("state", state), ("redirect", redirect_url), ("sid", sid)])
        authorize_url = urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
        )
        print(authorize_url, flush=True)

        token = None
        until = time.monotonic() + _LOGIN_TIMEOUT_S
        while time.monotonic() < until:
            if event.wait(timeout=_POLL_INTERVAL_S):
                token = callback_result.get("token")
                if token:
                    break
            try:
                polled = gateway_get("/api/gateway/passport/poll-token", query={"sid": sid}, timeout=8.0)
            except HTTPError as exc:
                detail = f"HTTP {exc.code}: {redact(str(exc))}"
                logging.getLogger(__name__).warning("miaoshou login poll failed: %s", detail)
                print(f"miaoshou_login poll_token: {detail}", file=sys.stderr, flush=True)
                if exc.code in (401, 403):
                    raise LoginFailure("authorization_denied", f"厂商未完成授权（{detail}）") from exc
                if exc.code not in (408, 429) and exc.code < 500:
                    raise LoginFailure("authorization_failed", f"厂商授权回执无法取得或核验（{detail}）") from exc
                continue
            except (URLError, TimeoutError, ValueError):
                continue
            if polled.get("code") == 0 and isinstance(polled.get("data"), str) and polled["data"]:
                token = polled["data"]
                break

        if not token:
            raise LoginFailure("expired")
        if not token.isascii() or any(ch.isspace() for ch in token):
            raise LoginFailure("identity_unverified")

        try:
            uid, label = _verified_user(token)
        except (OSError, ValueError, TypeError) as exc:
            detail = f"{type(exc).__name__}: {redact(str(exc))}"
            logging.getLogger(__name__).warning("miaoshou login userinfo failed: %s", detail)
            print(f"miaoshou_login identity_unverified: {detail}", file=sys.stderr, flush=True)
            raise LoginFailure("identity_unverified", f"无法确认 CLI 账号身份（{detail}）") from exc

        try:
            auth_file = directory / "auth.json"
            write_json(auth_file, {
                "auth": {"accessToken": token},
                "account": {"uid": uid, "userName": label},
            })
            auth_file.chmod(0o600)
        except OSError as exc:
            detail = f"{type(exc).__name__}: {redact(str(exc))}"
            logging.getLogger(__name__).warning("miaoshou login profile save failed: %s", detail)
            print(f"miaoshou_login profile_save_failed: {detail}", file=sys.stderr, flush=True)
            raise LoginFailure("profile_save_failed", f"授权完成，CLI 账号档案保存失败（{detail}）") from exc
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()


def browser_login() -> BrowserLogin:
    """Return LoginJobs configuration for Miaoshou isolated web login."""

    def launch(directory: Path):
        directory.chmod(0o700)
        root = str(Path(__file__).resolve().parents[1])
        entry = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "from butler_lib.account_login import run_login_process; "
            "from butler_lib.miaoshou_login import run; "
            "run_login_process(run, Path(sys.argv[2]))"
        )
        return [sys.executable, "-u", "-c", entry, root, str(directory)], dict(os.environ)

    def confirm(directory: Path, _output: str) -> dict | None:
        cred = credentials(directory)
        token = token_from_credentials(cred)
        uid = uid_from_credentials(cred)
        if not token or not uid:
            return None
        name = str((cred.get("account") or {}).get("userName") or "").strip() or f"妙手 {uid}"
        auth_file = directory / "auth.json"
        return {
            "authSource": str(auth_file),
            "uid": uid,
            "identityName": name,
            "identityDigest": identity_digest(uid),
        }

    return BrowserLogin(launch, allowed_link, confirm, failure_message=reported_failure)
