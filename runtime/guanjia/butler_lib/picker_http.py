"""Serve the picker on loopback for hosts that only expose text tools."""
from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import sys
import traceback
import urllib.request
import webbrowser
from http import client as http_client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from . import panel_assets
from .backend_core import NoRedirect
from .secrets import redact
from .process_identity import create_time, is_alive
from .runtime_config import data_dir, panel_port, panel_url
from .storage import write_json


PANEL_MARKER = b"guanjia-model-picker"  # 页面标记：探测端口上是否已有健康的管家面板


def _panel_endpoint_path(port: int) -> Path:
    return data_dir() / f"panel-endpoint-{port}.json"


def _panel_healthy(port: int) -> bool:
    """无代理 /health 探测（1.5s 超时）：须同时匹配本地端点文件的活进程身份与 probe nonce。"""
    endpoint = _panel_endpoint_path(port)
    try:
        meta = json.loads(endpoint.read_text(encoding="utf-8"))
        pid = meta["pid"]
        created = meta["created"]
        probe = meta["probe"]
        if (type(pid) is not int or type(created) is not int
                or not isinstance(probe, str) or not probe
                or not is_alive(pid, created)):
            return False
    except (OSError, ValueError, TypeError, KeyError):
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    req = urllib.request.Request(f"{panel_url(port).rstrip('/')}/health", headers={"Host": f"127.0.0.1:{port}"})
    try:
        with opener.open(req, timeout=1.5) as response:
            got = response.headers.get("X-Guanjia-Panel-Probe", "")
            return response.status == 204 and secrets.compare_digest(got, probe)
    except (OSError, http_client.HTTPException):
        return False


class _PanelServer(ThreadingHTTPServer):
    # HTTPServer 默认 allow_reuse_address=True；Windows 的 SO_REUSEADDR 允许重复
    # 绑定同一端口（连接归属不定），会破坏“固定端口 + 占用即复用”的确定性。
    # 显式关闭，让第二次绑定如实抛 EADDRINUSE 走探测复用路径。
    allow_reuse_address = False


class _ReusedPicker:
    """端口上已有健康面板（属于其他进程/连接）时的占位句柄：只暴露 url，不持有
    服务，key 恒为 None；close() 为空操作。"""

    def __init__(self, url: str):
        self.url = url
        self.key = None
        self.actions: dict = {}

    def close(self) -> None:
        pass


class LocalPicker:
    def __init__(self, page: Path | None, actions: dict, port: int | None = None, *, standalone: bool = False):
        key = secrets.token_urlsafe(32)
        probe = secrets.token_urlsafe(24)
        self.key = key
        self.actions = dict(actions)
        self_actions = self.actions  # 供嵌套 Handler 闭包读取合并后的动作表（含队列 API）
        key_bytes = key.encode("ascii")
        document = None
        favicon = None
        if page is not None:
            document = panel_assets.render_panel_bytes(page, key=key)
            ico_path = page.with_name("guanjia.ico")
            if ico_path.is_file():
                favicon = ico_path.read_bytes()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, status, content, mime):
                self.send_response(status)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; script-src 'unsafe-inline'; "
                                 "style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; "
                                 "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
                self.end_headers()
                try:
                    self.wfile.write(content)
                except ConnectionError:
                    # Closing the browser can interrupt a pending snapshot response.
                    return

            def _json(self, status, value):
                self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8")

            def do_GET(self):
                if self.headers.get("Host") != host:
                    self._json(404, {"error": "找不到页面"})
                    return
                if self.path == "/health" and document is not None:
                    self.send_response(204)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Guanjia-Panel-Probe", probe)
                    self.end_headers()
                    return
                fetch_site = self.headers.get("Sec-Fetch-Site")
                if fetch_site and fetch_site not in ("none", "same-origin"):
                    self._json(403, {"error": "禁止跨站读取面板页面"})
                    return
                if self.path == "/favicon.ico" and favicon is not None:
                    self._send(200, favicon, "image/x-icon")
                    return
                if document is None or self.path != "/":
                    self._json(404, {"error": "找不到页面"})
                    return
                self._send(200, document, "text/html; charset=utf-8")

            def do_POST(self):
                token = self.headers.get("X-Guanjia-Key", "").encode("utf-8")
                if (self.path != "/api" or self.headers.get("Host") != host
                        or self.headers.get("Origin") != origin
                        or not secrets.compare_digest(token, key_bytes)):
                    self._json(403, {"error": "面板链接无效，请从当前会话重新打开"})
                    return
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 65536 or self.headers.get_content_type() != "application/json":
                        raise ValueError
                    self.connection.settimeout(5)
                    body = json.loads(self.rfile.read(size))
                    if not isinstance(body, dict) or not isinstance(body.get("args"), dict):
                        raise ValueError
                    action = self_actions.get(body.get("action")) if isinstance(body.get("action"), str) else None
                    if action is None:
                        raise ValueError
                except (OSError, ValueError):
                    self._json(400, {"error": "无效的面板请求"})
                    return
                try:
                    result = action(body["args"])
                except ValueError as exc:
                    self._json(400, {"error": redact(str(exc))})
                    return
                except Exception:
                    detail = redact(traceback.format_exc())
                    logging.getLogger(__name__).error("Panel action %s crashed:\n%s", body.get("action"), detail)
                    print(detail, file=sys.stderr, end="")
                    self._json(500, {"error": "管家内部错误；请重试，若持续出现请重新打开面板"})
                    return
                self._json(400 if result.get("isError") else 200, result)

        self._server = _PanelServer(("127.0.0.1", panel_port(port)), Handler)
        host = f"127.0.0.1:{self._server.server_port}"
        origin = f"http://{host}"
        self.url = f"{origin}/"
        self._endpoint_path: Path | None = None
        self._endpoint_doc: dict | None = None
        if document is not None:
            pid = os.getpid()
            created = create_time(pid)
            if created is not None:
                self._endpoint_path = _panel_endpoint_path(self._server.server_port)
                self._endpoint_doc = {
                    "pid": pid,
                    "created": created,
                    "port": self._server.server_port,
                    "probe": probe,
                    "standalone": bool(standalone),
                }
                try:
                    write_json(self._endpoint_path, self._endpoint_doc)
                except OSError:
                    self._endpoint_path = None
                    self._endpoint_doc = None
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @classmethod
    def attach_or_create(cls, page: Path | None, actions: dict,
                         port: int | None = None, *, standalone: bool = False) -> tuple["_ReusedPicker | LocalPicker", bool]:
        """固定端口接入：绑定成功返回 (LocalPicker, False)；端口被占且其上是健康
        面板返回 (_ReusedPicker, True)；否则抛 RuntimeError（MCP 层如实上报，
        不静默崩）。"""
        resolved = panel_port(port)
        try:
            return cls(page, actions, resolved, standalone=standalone), False
        except OSError as exc:
            url = panel_url(resolved)
            if _panel_healthy(resolved):
                return _ReusedPicker(url), True
            raise RuntimeError(
                f"端口 {resolved} 绑定失败且其上没有健康的管家面板："
                f"请检查 GUANJIA_PICKER_PORT 或释放该端口后重试") from exc

    def wait(self) -> None:
        self._thread.join()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        if self._endpoint_path is not None and self._endpoint_doc is not None:
            try:
                recorded = json.loads(self._endpoint_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                recorded = None
            if recorded == self._endpoint_doc:
                self._endpoint_path.unlink(missing_ok=True)


def _find_app_browser() -> Path | None:
    if os.name != "nt":
        return None
    from .install_paths import saved_paths
    from . import setup_probe

    candidates: list[Path] = []
    pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    local_app = Path(os.environ.get("LOCALAPPDATA", ""))
    for base in (pf86, pf, local_app):
        if str(base):
            candidates.append(base / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    for base in (pf, pf86, local_app):
        if str(base):
            candidates.append(base / "Google" / "Chrome" / "Application" / "chrome.exe")
    info = setup_probe.BROWSER_EXE.inspect(saved_paths())
    if info.get("verified") and info.get("value"):
        candidates.append(Path(info["value"]))
    for exe in candidates:
        if exe.is_file():
            return exe
    return None


def open_panel_app(url: str) -> dict:
    """Open the panel as a frameless desktop App window (Edge/Chrome --app), falling back to default browser."""
    if os.name == "nt":
        exe = _find_app_browser()
        if exe is not None:
            profile_dir = data_dir() / "panel-app-profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            cmd = [
                str(exe),
                f"--app={url}",
                f"--user-data-dir={profile_dir}",
                "--window-size=1180,780",
                "--no-first-run",
            ]
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            try:
                subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    creationflags=flags,
                )
                return {"opened": True, "mode": "app", "browser": exe.name}
            except OSError:
                pass
        try:
            os.startfile(url)
            return {"opened": True, "mode": "browser"}
        except OSError as exc:
            return {"opened": False, "mode": "browser", "openError": str(exc)}
    opened = bool(webbrowser.open(url))
    return {"opened": opened, "mode": "browser"}
