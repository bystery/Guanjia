"""Worker-local watchdog signal and ownership of executor subprocesses."""
from __future__ import annotations

import os
import subprocess
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar

from .process_identity import ProcessJob, end_process


class RunTimedOut(RuntimeError):
    def __init__(self, kind: str, elapsed_s: float):
        super().__init__(f"Dispatch watchdog: {kind} timeout after {elapsed_s:.1f}s")
        self.kind = kind
        self.elapsed_s = elapsed_s
        self.workspace = None


class RunControl:
    def __init__(self):
        self.stop = threading.Event()
        self._lock = threading.Lock()
        self._timeout: tuple[str, float] | None = None
        self._children: list[subprocess.Popen] = []
        self._job: ProcessJob | None = None

    def expire(self, kind: str, elapsed_s: float) -> None:
        with self._lock:
            if self.stop.is_set():
                return
            self._timeout = (kind, elapsed_s)
            self.stop.set()
            terminated = self._job.terminate(1) if self._job is not None else False
            for child in self._children:
                if terminated:
                    try:
                        child.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
                if child.poll() is not None:
                    continue
                try:
                    end_process(child)
                except (OSError, subprocess.TimeoutExpired):
                    pass

    def _check(self) -> None:
        if self._timeout is not None:
            raise RunTimedOut(*self._timeout)

    def check(self) -> None:
        with self._lock:
            self._check()

    def finish_dispatch(self) -> None:
        with self._lock:
            self.stop.set()
            self._check()

    def close(self) -> None:
        with self._lock:
            if self._job is not None:
                self._job.close()

    def popen(self, *args, **kwargs) -> subprocess.Popen:
        with self._lock:
            self._check()
            self._children = [child for child in self._children if child.poll() is None]
            if os.name != "nt":
                kwargs["start_new_session"] = True
            child = subprocess.Popen(*args, **kwargs)
            if os.name == "nt":
                if self._job is None:
                    self._job = ProcessJob()
                self._job.assign(child)
            self._children.append(child)
            return child


_active: ContextVar[RunControl | None] = ContextVar("dispatch_run_control", default=None)


@contextmanager
def bind(control: RunControl):
    token = _active.set(control)
    try:
        yield
    finally:
        _active.reset(token)


def current() -> RunControl | None:
    return _active.get()


def check() -> None:
    if control := current():
        control.check()


def wait(seconds: float) -> None:
    if control := current():
        control.stop.wait(seconds)
        control.check()
    else:
        time.sleep(seconds)


def popen(*args, **kwargs) -> subprocess.Popen:
    if control := current():
        return control.popen(*args, **kwargs)
    return subprocess.Popen(*args, **kwargs)
