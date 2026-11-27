"""CDP transport + streaming monitor. Python 3.11+; no site-specific DOM claims.

Protocol errors propagate; eval_js ALWAYS checks exceptionDetails (never silently
swallowed); conditions must return bool; page mutations are never implicitly
retried. Streaming toolkit: wait_for_condition / wait_for_change / stream_until_stable
(conditional polling 100-200ms + cooldown second confirmation; a None probe resets
stability; per-eval 15s, fallback 180s; no fixed blind sleep).
"""
from __future__ import annotations

import asyncio
import json
import time
from collections import deque

class CdpError(RuntimeError):
    pass

class SessionClosed(CdpError):
    pass

class CommandTimeout(CdpError):
    """The command may have reached the browser. Do not blindly resend mutations."""

class ProtocolError(CdpError):
    def __init__(self, method, error):
        self.method, self.error = method, error
        super().__init__(f"{method}: {error}")

class JavaScriptError(CdpError):
    pass

class ConditionContractError(CdpError):
    pass

class CdpSession:
    def __init__(self, ws_url, verbose=False, *, connector, event_limit=200):
        self.ws_url = ws_url
        self.ws = None
        self._connector = connector
        self._pending = {}
        self._mid = 0
        self._epoch = 0
        self._reader_task = None
        self._lifecycle = asyncio.Lock()
        self._events = deque(maxlen=event_limit)
        self.dropped_events = 0
        self._log = []
        self._verbose = verbose
        self._transport_uncertain = False
        self._detached_sends = set()

    def log(self, message):
        self._log.append(message)

    def _fail_pending(self, error):
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    async def connect(self, timeout_s=10):
        async with self._lifecycle:
            if self.ws is not None and self._reader_task and not self._reader_task.done() and not self._transport_uncertain:
                return self
            await self._close_resources()
            async with asyncio.timeout(timeout_s):
                socket = await self._connector(self.ws_url, max_size=16 * 1024 * 1024)
            self._epoch += 1
            self._transport_uncertain = False
            self.ws = socket
            self._reader_task = asyncio.create_task(self._reader_loop(socket, self._epoch))
            return self

    async def _close_resources(self):
        self._fail_pending(SessionClosed("CDP session closed"))
        reader, socket = self._reader_task, self.ws
        self._reader_task, self.ws = None, None
        if reader:
            reader.cancel()
            try:
                await reader
            except asyncio.CancelledError:
                pass
        if socket:
            try:
                async with asyncio.timeout(3):
                    await socket.close()
            except (TimeoutError, OSError):
                self.log("socket close did not finish cleanly")

    async def close(self):
        async with self._lifecycle:
            await self._close_resources()

    async def __aenter__(self):
        return await self.connect()

    async def __aexit__(self, *_):
        await self.close()

    async def _reader_loop(self, socket, epoch):
        failure = SessionClosed("CDP reader ended")
        try:
            async for raw in socket:
                try:
                    message = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message:
                    future = self._pending.get(message["id"])
                    if future is not None and not future.done():
                        future.set_result(message)
                else:
                    if len(self._events) == self._events.maxlen:
                        self.dropped_events += 1
                    self._events.append(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = SessionClosed(f"CDP reader failed: {type(exc).__name__}: {exc}")
        finally:
            if epoch == self._epoch:
                self._fail_pending(failure)

    async def _send_and_wait(self, method, params, timeout_s=5):
        socket = self.ws
        if socket is None or self._reader_task is None or self._reader_task.done() or self._transport_uncertain:
            raise SessionClosed("connect a live CDP session before issuing commands")
        self._mid += 1
        request_id = self._mid
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        send_task = None
        try:
            async with asyncio.timeout(timeout_s):
                send_task = asyncio.create_task(socket.send(json.dumps({
                    "id": request_id, "method": method, "params": params,
                })))
  # A failed reader/close also interrupts a blocked send operation.
                await asyncio.wait((send_task, future), return_when=asyncio.FIRST_COMPLETED)
                if future.done():
                    message = await future
                else:
                    await send_task
                    message = await future
            if "error" in message:
                raise ProtocolError(method, message["error"])
            if not isinstance(message.get("result"), dict):
                raise ProtocolError(method, {"message": "missing object result"})
            return message["result"]
        except TimeoutError as exc:
            raise CommandTimeout(f"{method}: total command deadline exceeded; delivery may be unknown") from exc
        finally:
            self._pending.pop(request_id, None)
            if send_task:
                if not send_task.done():
                    send_task.cancel()
                    done, _ = await asyncio.wait({send_task}, timeout=0.05)
                    if not done:
                        self._transport_uncertain = True
                        self._detached_sends.add(send_task)
                        def finished(task):
                            self._detached_sends.discard(task)
                            if not task.cancelled():
                                task.exception()
                        send_task.add_done_callback(finished)
                if send_task.done():
                    try:
                        send_task.result()
                    except (asyncio.CancelledError, Exception):
                        pass
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()  # consume an already reported close/error during send

    async def send_cdp_wait(self, method, params, timeout_s=5):
        return await self._send_and_wait(method, params, timeout_s)

    async def _evaluate(self, expression, *, await_promise, timeout_s, read_only, retries):
        if retries and not read_only:
            raise ValueError("retries require an explicitly read-only probe")
        deadline = time.monotonic() + timeout_s
        for attempt in range(retries + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CommandTimeout("evaluate total deadline exceeded")
            try:
                result = await self._send_and_wait("Runtime.evaluate", {
                    "expression": expression, "returnByValue": True,
                    "awaitPromise": await_promise,
                }, remaining)
            except CommandTimeout:
                if attempt == retries:
                    raise
                continue
            if "exceptionDetails" in result:
                raise JavaScriptError(json.dumps(result["exceptionDetails"], ensure_ascii=False))
            remote = result.get("result")
            if not isinstance(remote, dict):
                raise ProtocolError("Runtime.evaluate", {"message": "missing remote object"})
            if "unserializableValue" in remote:
                raise ProtocolError("Runtime.evaluate", {"message": "value is not JSON serializable"})
            return remote.get("value")

    async def eval_js(self, expression, *, timeout_s=15, read_only=False, retries=0):
  # Streaming: the Chromium main thread is busy, Runtime.evaluate queues 5-15s,
  # so the default per-eval deadline is 15s. exceptionDetails is ALWAYS
  # checked in _evaluate (never silently swallowed).
        return await self._evaluate(expression, await_promise=False, timeout_s=timeout_s,
                                    read_only=read_only, retries=retries)

    async def wait_for_condition(self, expression, timeout_s=30, interval_ms=100):
        deadline = time.monotonic() + timeout_s
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                value = await self.eval_js(expression, timeout_s=remaining, read_only=True)
            except CommandTimeout:
                break
            if type(value) is not bool:
                raise ConditionContractError("condition must return true/false, not a string or truthy value")
            if value is True:
                return True, True
            await asyncio.sleep(min(interval_ms / 1000, max(0, deadline - time.monotonic())))
        return False, False

    async def wait_for_change(self, expression, *, initial, timeout_s=30, interval_ms=100):
        """The caller supplies the single baseline captured BEFORE sending."""
        if initial is None:
            raise ConditionContractError("an explicit pre-action baseline is required")
        deadline = time.monotonic() + timeout_s
        while (remaining := deadline - time.monotonic()) > 0:
            value = await self.eval_js(expression, timeout_s=remaining, read_only=True)
            if value is not None and value != initial:
                return True, value
            await asyncio.sleep(min(interval_ms / 1000, max(0, deadline - time.monotonic())))
        return False, initial

    async def stream_until_stable(self, expression, *, interval_ms=200, stable_count=3,
                                  cooldown_s=2.5, timeout_s=180, probe_timeout_s=15,
                                  clock=time.monotonic, sleeper=asyncio.sleep):
        """Stream a read-only probe until stable, then re-confirm after a cooldown.

        Polling discipline: conditional polling (100-200ms)
        until ``stable_count`` consecutive
        identical readings, THEN wait ``cooldown_s`` (a thinking model's 1-2s
        reasoning pause causes FALSE stability) and re-probe; only an unchanged
        re-read confirms. A probe returning None (unreadable / CommandTimeout)
        RESETS stability — "读不到" != "没变化", otherwise a false stable truncates
        the reply. Per-eval deadline is probe_timeout_s=15s (Chromium main thread busy
        during streaming, retries=0 fast-fail); total fallback budget timeout_s=180s
        (Gemini extended thinking can take 30s+ to first token). No fixed blind
        sleep: ``sleeper`` is only the polling interval / cooldown. clock/sleeper are
        injectable for deterministic offline tests. Returns (stable: bool, value).
        """
        if stable_count < 1 or interval_ms <= 0 or timeout_s <= 0 or cooldown_s < 0 or probe_timeout_s <= 0:
            raise ConditionContractError("positive budgets/interval and stable_count>=1 required")
        deadline = clock() + timeout_s
        last = None
        stable = 0
        while (remaining := deadline - clock()) > 0:
            try:
                value = await self.eval_js(expression, timeout_s=min(probe_timeout_s, remaining),
                                           read_only=True, retries=0)
            except CommandTimeout:
                value = None
            if value is None:
                stable, last = 0, None  # unreadable probe != unchanged: reset
            elif value == last:
                stable += 1
            else:
                stable, last = 1, value
            if stable >= stable_count:
  # cooldown second confirmation against a thinking-pause false stable
                await sleeper(min(cooldown_s, max(0, deadline - clock())))
                remaining = deadline - clock()
                if remaining <= 0:
                    break
                try:
                    recheck = await self.eval_js(expression, timeout_s=min(probe_timeout_s, remaining),
                                                 read_only=True, retries=0)
                except CommandTimeout:
                    recheck = None
                if recheck is not None and recheck == last:
                    return True, last
                stable, last = 0, None  # changed/unreadable during cooldown -> false stable
            await sleeper(min(interval_ms / 1000, max(0, deadline - clock())))
        return False, last
