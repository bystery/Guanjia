"""Shared NDJSON JSON-RPC child session loop for CLI app-server/ACP protocols."""
from __future__ import annotations

import queue
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from .secrets import redact
from .session_io import JsonLineSession


class ChildRpcSession:
    """Request/response pairing and server-request dispatch over a ``JsonLineSession``."""

    def __init__(
        self,
        proc: subprocess.Popen,
        io_log: Path | None = None,
        *,
        server_handlers: dict[str, dict | Callable[[dict], dict]] | None = None,
        include_jsonrpc_on_reply: bool = False,
        unsupported_message: str | None = None,
    ):
        self.transport = JsonLineSession(proc, io_log)
        self.proc = proc
        self._next_id = 1
        self._server_handlers = {k.casefold(): v for k, v in (server_handlers or {}).items()}
        self._include_jsonrpc_on_reply = include_jsonrpc_on_reply
        self._unsupported_message = unsupported_message

    def write(self, payload: dict) -> bool:
        try:
            self.transport.send(payload)
            return True
        except BrokenPipeError:
            return False

    def send_rpc(self, message: dict) -> None:
        self.transport.send({"jsonrpc": "2.0", **message})

    def stderr_preview(self) -> str:
        return self.transport.stderr_preview()

    def next_request_id(self) -> int:
        request_id = self._next_id
        self._next_id += 1
        return request_id

    def answer_server_request(self, frame: dict) -> bool:
        request_id = frame.get("id")
        if request_id is None:
            return False
        method = str(frame.get("method") or "").casefold()
        handler = self._server_handlers.get(method)
        if handler is not None:
            result = handler(frame) if callable(handler) else dict(handler)
            payload = {"id": request_id, "result": result}
        else:
            message = self._unsupported_message or f"unsupported server request: {method}"
            payload = {"id": request_id, "error": {"code": -32601, "message": message}}
        if self._include_jsonrpc_on_reply:
            payload = {"jsonrpc": "2.0", **payload}
        return self.write(payload)

    def handle_incoming(self, frame: dict, on_notification: Callable[[dict], None] | None = None) -> bool:
        """Handle a server request or notification; return True if consumed."""
        method = frame.get("method")
        if not method:
            return False
        if frame.get("id") is not None:
            self.answer_server_request(frame)
            return True
        if on_notification is not None:
            on_notification(frame)
        return True

    def poll(self, deadline: float | None, *, on_timeout: Callable[[], Exception],
             on_closed: Callable[[str | None], Exception]) -> dict:
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        try:
            frame = self.transport.receive(remaining)
        except queue.Empty as exc:
            raise on_timeout() from exc
        except OSError as exc:
            raise on_closed(redact(str(exc))) from exc
        if frame is None:
            raise on_closed(None)
        return frame

    def call(
        self,
        method: str,
        params: dict | None,
        *,
        deadline: float | None = None,
        poll_interval_s: float | None = None,
        on_notification: Callable[[dict], None] | None = None,
        on_tick: Callable[[], None] | None = None,
        request_cancel: Callable[[], bool] | None = None,
        cancel_grace_s: float = 0.0,
        on_write_error: Callable[[], Exception] | None = None,
        on_timeout: Callable[[bool], Exception],
        on_closed: Callable[[str | None], Exception],
        on_rpc_error: Callable[[object], Exception],
        on_invalid_result: Callable[[dict], Exception],
    ) -> dict:
        request_id = self.next_request_id()
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
        if on_write_error is not None:
            if not self.write(payload):
                raise on_write_error()
        else:
            self.transport.send(payload)
        cancelling = False
        while True:
            if on_tick is not None:
                on_tick()
            remaining = None if deadline is None else deadline - time.monotonic()
            if request_cancel and not cancelling and request_cancel():
                cancelling = True
                deadline = time.monotonic() + cancel_grace_s
                remaining = cancel_grace_s
            if remaining is not None and remaining <= 0:
                raise on_timeout(cancelling)
            wait_s = remaining
            if poll_interval_s is not None:
                wait_s = poll_interval_s if remaining is None else min(poll_interval_s, remaining)
            try:
                frame = self.transport.receive(timeout=wait_s)
            except queue.Empty as exc:
                if poll_interval_s is not None:
                    continue
                raise on_timeout(cancelling) from exc
            except OSError as exc:
                raise on_closed(redact(str(exc))) from exc
            if frame is None:
                raise on_closed(None)
            if self.handle_incoming(frame, on_notification):
                continue
            if frame.get("id") != request_id:
                continue
            if "error" in frame:
                raise on_rpc_error(frame["error"])
            result = frame.get("result")
            if not isinstance(result, dict):
                raise on_invalid_result(frame)
            return result

    def close(self, *, grace: float) -> int | None:
        self.transport.close(grace=grace)
        return self.proc.returncode
