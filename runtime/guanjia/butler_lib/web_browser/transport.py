"""Loopback CDP transport using the configured Node runtime."""

import asyncio
import json
import os
import re
import threading
import time
from functools import partial
from http.client import HTTPConnection, HTTPException
from urllib.parse import quote

from ..backend_runtime import DRIVERS_DIR, NODE, NO_WINDOW
from .cdp_stream import CdpSession, SessionClosed


_READY_TTL_SECONDS = 1.0
_ready_lock = threading.Lock()
_ready_cache: tuple[float, bool] | None = None


def debug_port() -> int:
    port = int(os.environ.get("GUANJIA_BROWSER_CDP_PORT", "9333"))
    if not 1 <= port <= 65535:
        raise ValueError("invalid browser debug port")
    return port


def _http(port: int, method: str, path: str, timeout: float) -> bytes:
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        if response.status != 200:
            raise OSError(f"browser CDP HTTP {response.status}")
        return response.read(65536)
    finally:
        connection.close()


def browser_ready() -> bool:
    """Short-TTL single-flight probe: every web executor shares one CDP port."""
    global _ready_cache
    with _ready_lock:
        cached = _ready_cache
        if cached is not None and time.monotonic() - cached[0] < _READY_TTL_SECONDS:
            return cached[1]
        ready = _probe_ready()
        _ready_cache = (time.monotonic(), ready)
        return ready


def clear_ready_cache() -> None:
    """Drop the shared readiness snapshot before a check that must see live state."""
    global _ready_cache
    with _ready_lock:
        _ready_cache = None


def _probe_ready() -> bool:
    try:
        version = json.loads(_http(debug_port(), "GET", "/json/version", 2.0))
        return isinstance(version, dict) and bool(version.get("Protocol-Version"))
    except (OSError, HTTPException, ValueError):
        return False


def open_tab(port: int, url: str) -> str:
    target = json.loads(_http(port, "PUT", "/json/new?" + quote(url, safe=":/"), 3))
    target_id = target.get("id") if isinstance(target, dict) else None
    if not isinstance(target_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", target_id):
        raise ValueError("invalid CDP target identity")
    return target_id


def close_tab(port: int, target_id: str) -> None:
    _http(port, "GET", f"/json/close/{target_id}", 1)


class _NodeSocket:
    def __init__(self, process):
        self._process = process
        self.stderr_tail = bytearray()
        self._stderr_reader = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self):
        while chunk := await self._process.stderr.read(4096):
            self.stderr_tail.extend(chunk)
            del self.stderr_tail[:-8192]

    async def send(self, message):
        self._process.stdin.write(message.encode("utf-8") + b"\n")
        await self._process.stdin.drain()

    def __aiter__(self):
        return self

    async def __anext__(self):
        line = await self._process.stdout.readline()
        if not line:
            raise StopAsyncIteration
        return json.loads(line)

    async def close(self):
        if self._process.returncode is None:
            try:
                self._process.kill()
            except ProcessLookupError:
                pass
        # The session has stopped its stdout reader. Keep the existing stderr reader
        # as the sole consumer while we drain stdout and wait for the bridge to exit.
        await asyncio.gather(self._process.stdout.read(), self._stderr_reader)
        await self._process.wait()


async def _connect(ws_url: str, *, max_size: int, node: str):
    proc = await asyncio.create_subprocess_exec(
        node, str(DRIVERS_DIR / "browser_cdp.mjs"), ws_url,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, limit=2 * max_size + 16, creationflags=NO_WINDOW,
    )
    socket = _NodeSocket(proc)
    try:
        if await proc.stdout.readline() == b"ready\n":
            return socket
    except (Exception, asyncio.CancelledError):
        await socket.close()
        raise
    await socket.close()
    detail = socket.stderr_tail.decode("utf-8", "replace").strip()
    raise SessionClosed(f"local CDP WebSocket could not be opened: {detail}" if detail
                        else "local CDP WebSocket could not be opened")


class BrowserTab(CdpSession):
    """Prevent site scripts from running after a redirect outside the executor origin."""

    def __init__(self, port: int, target_id: str, origin: str):
        super().__init__(f"ws://127.0.0.1:{port}/devtools/page/{target_id}",
                         connector=partial(_connect, node=NODE.value()))
        self.origin = origin

    async def wait_for_origin(self):
        async with asyncio.timeout(12):
            while not await super()._evaluate(f"location.origin === {json.dumps(self.origin)}",
                                              await_promise=False, timeout_s=3, read_only=True, retries=0):
                await asyncio.sleep(0.2)

    async def _evaluate(self, expression, **options):
        origin = json.dumps(self.origin)
        guarded = (f"location.origin === {origin} ? ({expression.strip().rstrip(';')}) : "
                   "(() => { throw new Error('Unexpected browser origin'); })()")
        return await super()._evaluate(guarded, **options)

    async def send_cdp_wait(self, method, params, timeout_s=5):
        await self.eval_js("true", read_only=True, timeout_s=timeout_s)
        return await super().send_cdp_wait(method, params, timeout_s)
