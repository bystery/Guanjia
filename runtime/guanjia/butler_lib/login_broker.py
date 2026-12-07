"""Keep the native login and its acknowledgement alive across MCP reconnects."""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from . import account_login
from .picker_http import LocalPicker
from .process_identity import create_time, is_alive
from .runtime_config import data_dir
from .storage import file_lock, write_json

from .backend_runtime import NoRedirect as _NoRedirect

def _endpoint() -> Path:
    # Versioned endpoint filename: a plugin upgrade starts a fresh broker rather
    # than reusing an old process still holding outdated CLI adapters.
    return data_dir() / "login-broker-v6.json"

class LoginBroker:
    def __init__(self, launch):
        self._launch = launch

    @staticmethod
    def _request(scope, args):
        try:
            value = json.loads(_endpoint().read_text(encoding="utf-8"))
            if type(value["pid"]) is not int or type(value["created"]) is not int or not is_alive(
                    value["pid"], value["created"]):
                return None
            address = value["url"]
            match = re.fullmatch(r"(http://127\.0\.0\.1:\d{1,5})/#([A-Za-z0-9_-]{43})", address)
        except (OSError, ValueError, TypeError, KeyError):
            return None
        if not match:
            return None
        origin, key = match.groups()
        payload = {"action": "login", "args": {"scope": scope, **args}}
        request = Request(origin + "/api", data=json.dumps(payload).encode(), headers={
            "Origin": origin, "X-Guanjia-Key": key, "Content-Type": "application/json"})
        try:
            with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=5) as response:
                return json.loads(response.read(65_537))
        except HTTPError as exc:
            if exc.code == 400:
                raise ValueError(json.loads(exc.read(65_537))["error"]) from None
            if exc.code != 403:
                raise OSError("登录服务暂时无法查询") from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise OSError("登录服务暂时无法查询") from None
        return None

    def request(self, scope, args):
        if (result := self._request(scope, args)) is not None:
            return result
        operation = args["operation"]
        recover = operation in ("active", "status", "retry-save", "ack") and account_login.recoverable(
            scope, args.get("id"))
        if operation == "active" and not recover:
            return {"job": None}
        if operation in ("status", "cancel", "retry-save") and not recover:
            return {"id": args["id"], "state": "lost"}
        if operation != "start" and not recover:
            raise ValueError("登录服务已断开，请重新打开设置")
        with file_lock(_endpoint().with_suffix(".lock")):
            if (result := self._request(scope, args)) is not None:
                return result
            root = str(Path(__file__).resolve().parents[1])
            bootstrap = ("import sys; sys.path.insert(0, sys.argv[1]); "
                         "from butler_lib.login_broker import serve; serve()")
            process = self._launch([sys.executable, "-u", "-c", bootstrap, root])
            for _ in range(60):
                if (result := self._request(scope, args)) is not None:
                    return result
                if process.poll() is not None:
                    break
                time.sleep(0.05)
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
        raise OSError("无法启动网页登录服务")

def serve():
    from .backends import get_backend

    jobs = account_login.LoginJobs(lambda backend: get_backend(backend).default_pool())
    last_use = time.monotonic()

    def action(args):
        nonlocal last_use
        last_use = time.monotonic()
        operation, scope, reference = args["operation"], args["scope"], args.get("id")
        if operation == "active":
            return {"job": jobs.active(scope)}
        if operation == "start":
            backend = args["backend"]
            adapter = get_backend(backend)
            login, provider = adapter.select_browser_login(args.get("provider"))
            if login is None:
                raise ValueError("当前脚手架没有可用的网页登录入口")
            return jobs.start(backend, login, adapter.default_pool(), args["nickname"], scope=scope, provider=provider)
        if operation == "ack":
            return jobs.acknowledge(reference, scope=scope)
        try:
            if operation == "retry-save":
                return jobs.retry_save(reference, scope=scope)
            return jobs.status(reference, cancel=operation == "cancel", scope=scope)
        except account_login.LoginNotFound:
            return {"id": reference, "state": "lost"}

    server = LocalPicker(None, {"login": action}, port=0)
    endpoint = _endpoint()
    pid = os.getpid()
    document = {"url": f"{server.url}#{server.key}", "pid": pid, "created": create_time(pid)}
    try:
        if document["created"] is None:
            raise OSError("无法识别登录服务进程")
        write_json(endpoint, document)
        while time.monotonic() - last_use < 60 or not jobs.idle():
            time.sleep(1)
    finally:
        server.close()
        try:
            jobs.close()
        finally:
            with file_lock(endpoint.with_suffix(".lock")):
                try:
                    recorded = json.loads(endpoint.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    recorded = None
                if recorded == document:
                    endpoint.unlink(missing_ok=True)
