"""Serve the picker on loopback for hosts that only expose text tools."""
from __future__ import annotations

import dataclasses
import json
import secrets
import traceback
import urllib.request
from http import client as http_client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from . import executor_contract, panel_assets
from .runtime_config import panel_port, panel_url


PANEL_MARKER = b"guanjia-model-picker"  # 页面标记：探测端口上是否已有健康的管家面板


def _panel_healthy(port: int) -> bool:
    """GET / 探测（1.5s 超时）：响应 HTML 含面板标记即视为健康的管家面板。"""
    try:
        with urllib.request.urlopen(panel_url(port), timeout=1.5) as response:
            body = response.read()
    except (OSError, http_client.HTTPException):
        return False
    return PANEL_MARKER in body


def _quota_summary(quota: object) -> str:
    """把只读查询到的余额台账压成一行摘要（ProbeOutcome.quota_summary）。"""
    if not isinstance(quota, dict):
        return "余额未查询"
    status = quota.get("status")
    if status == "authentication_required":
        return "登录已失效"
    if status != "observed":
        return "余额未知"
    for key in ("remainingCredits", "remainingQuota"):
        if quota.get(key) is not None:
            return f"{quota[key]} 剩余额度"
    for bucket in quota.get("planBuckets") or []:
        if isinstance(bucket, dict) and bucket.get("remaining") is not None:
            return f"{bucket.get('label') or 'Coding Plan'} {bucket['remaining']} {bucket.get('unit') or ''}".strip()
    for bucket in quota.get("creditBuckets") or []:
        if isinstance(bucket, dict) and bucket.get("remainingCredits") is not None:
            return f"{bucket.get('label') or '积分'} {bucket['remainingCredits']}"
    for limit in quota.get("limits") or []:
        if isinstance(limit, dict) and limit.get("remainingPercent") is not None:
            return f"{limit.get('label') or '额度'} {limit['remainingPercent']}%"
    return "余额未知"


def queue_probe_payload(settings_action, values: dict) -> dict:
    """只读探测：复用面板 settings 动作取登录态/余额快照，产出 ProbeOutcome 字典。

    只读语义不触碰队列；settings_action 为 None 时如实报错（面板未提供只读链路）。
    """
    backend, account = values.get("backend"), values.get("account")
    if not isinstance(backend, str) or not backend or not isinstance(account, str) or not account:
        raise ValueError("请提供有效的执行者与账号")
    if settings_action is None:
        raise ValueError("当前面板不支持只读测试")
    result = settings_action({"backend": backend, "quotaAccount": account})
    if not isinstance(result, dict):
        raise ValueError("只读测试未返回有效结果")
    rows = result.get("accounts")
    row = next((item for item in (rows or []) if isinstance(item, dict)
                and item.get("account") == account), None)
    login = str(row.get("loginStatus") or "") if row else ""
    connected = login in ("observed", "previously_used", "browser_confirmed") or (
        row is not None and row.get("authenticated") is True)
    summary = _quota_summary(row.get("quota") if row else None)
    preferences = result.get("settings")
    allowed = preferences.get("allowedModels") if isinstance(preferences, dict) else None
    models = tuple(allowed) if isinstance(allowed, list) else ()
    info = ""
    if row is not None:
        # 一行字符串，且同时带上账号与登录态；压平空白避免换行破坏单行约束。
        info = " ".join(" ".join(f"{key}={row.get(key)}".split())
                        for key in ("account", "loginStatus"))
    reason = None if connected else (summary if summary != "余额未查询" else "登录状态未核实")
    outcome = executor_contract.ProbeOutcome(
        connected=connected, account_info=info, quota_summary=summary,
        models=models, reason=reason)
    payload = dataclasses.asdict(outcome)
    # asdict 保留 tuple 类型；对外契约（与旧实现一致）要求 models 为 list。
    payload["models"] = list(payload["models"])
    return payload


def queue_actions(settings_action) -> dict:
    """面板队列动作单一来源：snapshot/set_config/reset_account/probe_test。"""
    from butler_lib import dispatch_queue as queue

    def snapshot(_values: dict) -> dict:
        return queue.snapshot()

    def set_config(values: dict) -> dict:
        patch = values.get("patch")
        if not isinstance(patch, dict):
            raise ValueError("patch 必须是 JSON object")
        return queue.set_config(patch)

    def reset_account(values: dict) -> dict:
        backend, account = values.get("backend"), values.get("account")
        if not isinstance(backend, str) or not backend or not isinstance(account, str) or not account:
            raise ValueError("请提供有效的执行者与账号")
        return queue.reset_account(backend, account)

    def probe_test(values: dict) -> dict:
        return queue_probe_payload(settings_action, values)

    return {
        "queue-snapshot": snapshot,
        "queue-set-config": set_config,
        "queue-reset-account": reset_account,
        "queue-test": probe_test,
    }


def _queue_actions(base_actions: dict) -> dict:
    return queue_actions(base_actions.get("settings") if isinstance(base_actions, dict) else None)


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
        self.actions = {**actions, **_queue_actions(actions)}
        self_actions = self.actions  # 供嵌套 Handler 闭包读取合并后的动作表（含队列 API）
        key_bytes = key.encode("ascii")
        document = None
        if page is not None:
            document = panel_assets.render_panel_bytes(page, key=key)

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
                    action = self_actions.get(body.get("action")) if isinstance(body.get("action"), str) else None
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
                except Exception:
                    traceback.print_exc()
                    self._json(500, {"error": "管家内部错误，与用户操作无关；请重试，若持续出现请重新打开面板"})
                    return
                self._json(400 if result.get("isError") else 200, result)

        self._server = _PanelServer(("127.0.0.1", panel_port(port)), Handler)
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
        resolved = panel_port(port)
        try:
            return cls(page, actions, resolved), False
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
