"""Serve the picker on loopback for hosts that only expose text tools."""
from __future__ import annotations

import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread


def _app_version() -> str:
    # 版本来源与 mcp_server._server_version（resources/read 注入用）一致：
    # GUANJIA_PLUGIN_VERSION 覆盖优先，其次 <插件根>/.qoder-plugin/plugin.json，
    # 均不可得回退 "dev"。回退沿用参考实现的容错语义（清单缺失时面板仍可打开，
    # 与 resources/read 路径行为对齐），不是新增吞错。本文件在
    # <root>/runtime/guanjia/butler_lib/，插件根为 parents[3]（mcp_server 在
    # runtime/mcp/ 下故用 parents[2]，层级差一层）。
    configured = os.environ.get("GUANJIA_PLUGIN_VERSION")
    if configured:
        return configured
    manifest = Path(__file__).resolve().parents[3] / ".qoder-plugin" / "plugin.json"
    try:
        return json.loads(manifest.read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError):
        return "dev"


class LocalPicker:
    def __init__(self, page: Path | None, actions: dict):
        key = secrets.token_urlsafe(32)
        self.key = key
        self.actions = actions
        key_bytes = key.encode("ascii")
        document = None
        if page is not None:
            # 与 mcp_server resources/read（mcp_server.py:957-958）产出一致：
            # 把带引号的 "__GUANJIA_APP_VERSION__" 占位符替换为 json.dumps(版本)
            # （自带引号与转义，值无法逃出 JS 字符串字面量）。不做 import
            # mcp_server 复用——mcp_server 反向 import 本模块，会成环；3 行级
            # 重复好过跨模块耦合。字节级替换与文本级替换等价：占位符为纯
            # ASCII，UTF-8 多字节序列不含 ASCII 字节，不会误伤页面其他内容。
            document = page.read_bytes().replace(
                b'"__GUANJIA_APP_VERSION__"', json.dumps(_app_version()).encode("utf-8"))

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
                                 "style-src 'unsafe-inline'; connect-src 'self'; "
                                 "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
                self.end_headers()
                self.wfile.write(content)

            def _json(self, status, value):
                self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                           "application/json; charset=utf-8")

            def do_GET(self):
                if document is None or self.headers.get("Host") != host or self.path != "/":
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
                    action = actions.get(body.get("action")) if isinstance(body.get("action"), str) else None
                    if action is None:
                        raise ValueError
                except (OSError, ValueError):
                    self._json(400, {"error": "无效的面板请求"})
                    return
                try:
                    result = action(body["args"])
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                except OSError:
                    self._json(500, {"error": "本机设置或程序暂时无法访问"})
                    return
                except Exception:
  # 未预期异常也如实回 500，而非断开连接让前端误报“无法连接本机管家”。
                    self._json(500, {"error": "管家内部错误，与用户操作无关；请重试，若持续出现请重新打开面板"})
                    return
                self._json(400 if result.get("isError") else 200, result)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        host = f"127.0.0.1:{self._server.server_port}"
        origin = f"http://{host}"
        self.url = f"{origin}/#{key}"
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
