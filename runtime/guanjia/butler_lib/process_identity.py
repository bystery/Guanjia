# -*- coding: utf-8 -*-
"""Stable process identity for the cancel/stop evidence chain.

A PID alone is not proof that the original runner is gone: Windows can reuse a
PID after the runner exits.  `runner.pid` also records the process creation time
when the platform exposes it; callers compare the pair before treating a
cancelled run as terminal.  Missing creation-time evidence stays fail-closed
(the caller must keep waiting), never "dead".
"""
from __future__ import annotations

import ctypes
import os
import subprocess
from ctypes import wintypes


def _windows_create_time(pid: int) -> int | None:
    if os.name != "nt":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE
    filetime = wintypes.FILETIME

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = handle
    kernel32.GetProcessTimes.argtypes = [
        handle, ctypes.POINTER(filetime), ctypes.POINTER(filetime),
        ctypes.POINTER(filetime), ctypes.POINTER(filetime),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [handle]
    kernel32.CloseHandle.restype = wintypes.BOOL

    # PROCESS_QUERY_LIMITED_INFORMATION works for processes in other sessions;
    # access-denied returns None and is treated as "cannot prove dead".
    proc = kernel32.OpenProcess(0x1000, False, int(pid))
    if not proc:
        return None
    try:
        created = filetime()
        exited = filetime()
        kernel = filetime()
        user = filetime()
        if not kernel32.GetProcessTimes(proc, ctypes.byref(created), ctypes.byref(exited),
                                        ctypes.byref(kernel), ctypes.byref(user)):
            return None
        return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
    finally:
        kernel32.CloseHandle(proc)


def create_time(pid: int) -> int | None:
    """Return a stable creation token for `pid`, or None when unavailable."""
    if type(pid) is not int or pid <= 0:
        return None
    if os.name == "nt":
        return _windows_create_time(pid)
    try:
        import psutil  # optional; not shipped with the Windows runtime
        return int(psutil.Process(pid).create_time() * 1_000_000_000)
    except Exception:
        return None


def _os_alive(pid: int) -> bool:
    try:
        import psutil  # noqa: WPS433
    except Exception:
        psutil = None
    if psutil is not None:
        try:
            return bool(psutil.pid_exists(int(pid)))
        except Exception:
            pass
    if os.name != "nt":
        try:
            os.kill(int(pid), 0)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            return True
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "PID eq %d" % int(pid), "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception:
        return True  # fail-closed
    if result.returncode != 0:
        return True
    for line in (result.stdout or "").splitlines():
        tokens = line.split()
        if len(tokens) >= 2 and tokens[1] == str(int(pid)):
            return True
    return False


def is_alive(pid: int, expected_create_time: int | None = None) -> bool:
    """Whether `pid` is alive and (when supplied) still the same process.

    Without creation-time evidence this is the old PID-only check.  With it, a
    different/reused PID is reported as not alive; an unreadable creation time
    remains fail-closed (alive) so cancellation is never confirmed by guesswork.
    """
    if not _os_alive(int(pid)):
        return False
    if expected_create_time is None:
        return True
    actual = create_time(int(pid))
    if actual is None:
        return True
    return actual == expected_create_time