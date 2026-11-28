"""Serve the picker on loopback for hosts that only expose text tools."""
from __future__ import annotations

import json
import os
import secrets
import sys
import urllib.request
from http import client as http_client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread


PANEL_PORT = 18765  # 固定入口端口：面板地址不再随进程漂移；GUANJIA_PICKER_PORT 可覆盖
PANEL_MARKER = b"guanjia-model-picker"  # 页面标记：探测端口上是否已有健康的管家面板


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


def _panel_port(override: int | None = None) -> int:
    """显式入参 > 环境变量 GUANJIA_PICKER_PORT > 固定端口；非法配置直接抛错。"""
    raw = override if override is not None else os.environ.get("GUANJIA_PICKER_PORT")
    if raw is None or raw == "":
        return PANEL_PORT
    try:
        port = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"GUANJIA_PICKER_PORT 必须是整数端口，得到 {raw!r}") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"GUANJIA_PICKER_PORT 必须是 1..65535 的端口，得到 {raw!r}")
    return port


def _panel_healthy(port: int) -> bool:
    """GET / 探测（1.5s 超时）：响应 HTML 含面板标记即视为健康的管家面板。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1.5) as response:
            body = response.read()
    except (OSError, http_client.HTTPException):
        return False
    return PANEL_MARKER in body


class _PanelServer(ThreadingHTTPServer):
    # HTTPServer 默认 allow_reuse_address=True；Windows 的 SO_REUSEADDR 允许重复
    # 绑定同一端口（连接归属不定），会破坏“固定端口 + 占用即复用”的确定性。
    # 显式关闭，让第二次绑定如实抛 EADDRINUSE 走探测复用路径。
    allow_reuse_address = False


class _ReusedPicker:
    """端口上已有健康面板（属于其他进程/连接）时的占位句柄：只暴露 url，不持有
    服务。key 恒为 None——guanjia_picker_action 的 key 匹配自然失效，如实回
    “请从当前会话重新打开设置”；close() 为空操作（mcp_server 退出清理会对
    _local_pickers 逐个 close，这里不能炸）。"""

    def __init__(self, url: str):
        self.url = url
        self.key = None
        self.actions: dict = {}

    def close(self) -> None:
        pass


class LocalPicker:
    def __init__(self, page: Path | None, actions: dict, port: int | None = None):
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
            # 面板密钥同法注入：GET / 下发带密钥的页面，裸地址即可打开；POST /api
            # 的 Host/Origin/X-Guanjia-Key 校验原样保留，CSRF 防线不变。页面在
            # 【值位置】消费密钥：先 window.__GUANJIA_PANEL_KEY__ =
            # "__GUANJIA_PANEL_KEY__" 再读同一属性（见 model_picker.html 的
            # localKey 定义；占位符若落在属性名位置会变成"以 key 为属性名读
            # window"，恒 undefined——面板裸链接即废）。旧 #key 链接仍可用
            # （JS 优先取注入密钥）。
            document = page.read_bytes().replace(
                b'"__GUANJIA_APP_VERSION__"', json.dumps(_app_version()).encode("utf-8")).replace(
                b'"__GUANJIA_PANEL_KEY__"', json.dumps(key).encode("utf-8"))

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

        self._server = _PanelServer(("127.0.0.1", _panel_port(port)), Handler)
        host = f"127.0.0.1:{self._server.server_port}"
        origin = f"http://{host}"
        # 固定入口：对外广告的地址不再携带 #key 片段（密钥由 GET / 注入页面）。
        self.url = f"{origin}/"
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @classmethod
    def attach_or_create(cls, page: Path | None, actions: dict,
                         port: int | None = None) -> tuple["_ReusedPicker | LocalPicker", bool]:
        """固定端口接入：绑定成功返回 (LocalPicker, False)；端口被占且其上是健康
        面板返回 (_ReusedPicker, True)；否则抛 RuntimeError（MCP 层如实上报，
        不静默崩）。"""
        resolved = _panel_port(port)
        try:
            return cls(page, actions, resolved), False
        except OSError as exc:
            url = f"http://127.0.0.1:{resolved}/"
            if _panel_healthy(resolved):
                return _ReusedPicker(url), True
            raise RuntimeError(
                f"端口 {resolved} 绑定失败且其上没有健康的管家面板："
                f"请检查 GUANJIA_PICKER_PORT 或释放该端口后重试") from exc

    def close(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


def _bootstrap_sys_path() -> None:
    """与 mcp_dispatch_runner._bootstrap_sys_path 同源：支持
    `python -m butler_lib.picker_http`（包内）与直接脚本运行；另把 runtime/mcp
    加进 sys.path，routes/mcp_tools_account/mcp_server 才可导入。"""
    base = Path(__file__).resolve().parent.parent  # runtime/guanjia
    if __package__ in (None, ""):
        sys.path.insert(0, str(base))
    mcp_dir = str(base.parent / "mcp")
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)


def main() -> int:
    """独立入口：`python -m butler_lib.picker_http`——脱机直接打开配置台，
    不依赖宿主对话；动作与面板页同 MCP 进程共用一套来源（picker_actions）。"""
    _bootstrap_sys_path()
    try:
        from mcp_tools_account import picker_actions
    except Exception as exc:
        sys.stderr.write(f"无法加载管家面板动作（routes/mcp_tools_account 导入失败）："
                         f"{type(exc).__name__}: {exc}\n")
        return 1
    page = Path(__file__).resolve().parents[2] / "mcp" / "model_picker.html"
    if not page.is_file():
        sys.stderr.write(f"找不到面板页面：{page}\n")
        return 1
    try:
        picker, reused = LocalPicker.attach_or_create(page, picker_actions(None))
    except (OSError, RuntimeError, ValueError) as exc:
        sys.stderr.write(f"管家面板启动失败：{exc}\n")
        return 1
    if reused:
        print(f"已有健康的管家面板在 {picker.url} 运行，复用")
        return 0
    print(f"管家面板已启动：{picker.url}（Ctrl+C 退出）")
    try:
        picker._thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        picker.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
