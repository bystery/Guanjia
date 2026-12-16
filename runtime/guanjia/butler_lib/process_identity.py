# -*- coding: utf-8 -*-
"""Stable process identity for the cancel/stop evidence chain.

A PID alone is not proof that the original runner is gone: Windows can reuse a
PID after the runner exits.  `runner.pid` also records the process creation time
when the platform exposes it; callers compare the pair before treating a
cancelled run as terminal.  Missing creation-time evidence stays fail-closed
(the caller must keep waiting), never "dead".
"""
from __future__ import annotations

import csv
import ctypes
import locale
import logging
import os
import signal
import subprocess
from ctypes import wintypes

from .fs_safety import read_json_dict


def windows_process_times(kernel32, handle) -> tuple[int, int] | None:
    created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
    if not kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                    ctypes.byref(kernel), ctypes.byref(user)):
        return None

    def ticks(value) -> int:
        return (value.dwHighDateTime << 32) | value.dwLowDateTime

    return ticks(created), ticks(kernel) + ticks(user)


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
        values = windows_process_times(kernel32, proc)
        return values[0] if values else None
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
    except ImportError:
        return None
    try:
        return int(psutil.Process(pid).create_time() * 1_000_000_000)
    except (psutil.Error, OSError):
        return None


def system_pids() -> set[int] | None:
    """Return a live PID snapshot, or None when the platform cannot enumerate it."""
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            return set(psutil.pids()) or None
        except (psutil.Error, OSError):
            return None
    if os.name != "nt":
        return None
    try:
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return {int(row[1]) for row in csv.reader(result.stdout.splitlines())
            if len(row) >= 2 and row[1].isdigit()} or None


def _windows_pid_alive(pid: int) -> bool:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle_t = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = handle_t
    kernel32.GetExitCodeProcess.argtypes = [handle_t, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [handle_t]
    kernel32.CloseHandle.restype = wintypes.BOOL

    proc = kernel32.OpenProcess(0x1000, False, pid)
    if not proc:
        err = ctypes.get_last_error()
        # ERROR_INVALID_PARAMETER (87) means no process with this PID exists;
        # ERROR_ACCESS_DENIED (5) or other errors stay fail-closed (alive).
        return err != 87
    try:
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(proc, ctypes.byref(code)):
            return True
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(proc)


def _os_alive(pid: int) -> bool:
    pid = int(pid)
    if pid <= 0:
        return False
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            return bool(psutil.pid_exists(pid))
        except (psutil.Error, OSError):
            pass
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    return _windows_pid_alive(pid)


def is_alive(pid: int, expected_create_time: int | None = None) -> bool:
    """Whether `pid` is alive and (when supplied) still the same process.

    Without creation-time evidence this is the old PID-only check.  With it, a
    different/reused PID is reported as not alive; an unreadable creation time
    remains fail-closed (alive) so cancellation is never confirmed by guesswork.
    """
    if not _os_alive(int(pid)):
        return False
    return matches_creation(pid, expected_create_time)


def matches_creation(pid: int, expected_create_time: int | None) -> bool:
    """Check for PID reuse when the caller has already checked PID presence."""
    if expected_create_time is None:
        return True
    actual = create_time(int(pid))
    if actual is None:
        return True
    return actual == expected_create_time


def read_runner_identity(path) -> tuple[int | None, int | None]:
    meta = read_json_dict(path)

    def number(key: str) -> int | None:
        value = meta.get(key)
        if type(value) is int or (isinstance(value, str) and value.isdecimal()):
            parsed = int(value)
            return parsed if parsed > 0 else None
        return None

    return number("pid"), number("createTime")


def end_process(child) -> str:
    if child.poll() is not None:
        return "exited"
    method = "process"
    if os.name == "nt":
        try:
            outcome = subprocess.run(["taskkill.exe", "/PID", str(child.pid), "/T", "/F"],
                                     capture_output=True, encoding=locale.getencoding(), errors="replace",
                                     creationflags=subprocess.CREATE_NO_WINDOW, timeout=4)
            if outcome.returncode == 0:
                method = "process_tree"
            else:
                logging.getLogger(__name__).warning(
                    "Process tree termination unconfirmed for PID %s (exit %s)\nstdout: %s\nstderr: %s",
                    child.pid, outcome.returncode, outcome.stdout, outcome.stderr,
                )
        except (OSError, subprocess.TimeoutExpired):
            logging.getLogger(__name__).exception("Process tree termination failed for PID %s", child.pid)
    else:
        try:
            os.killpg(child.pid, signal.SIGKILL)
            method = "process_group"
        except ProcessLookupError:
            pass
    if child.poll() is None:
        child.kill()
    child.wait(timeout=5)
    return method


class _JobBasicLimitInfo(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
        ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JobExtendedLimitInfo(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobBasicLimitInfo),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class ProcessJob:
    """Windows Job Object with KILL_ON_JOB_CLOSE so child trees die on crash or timeout."""

    def __init__(self) -> None:
        self._handle = None
        if os.name != "nt":
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return
        info = _JobExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            kernel32.CloseHandle(job)
            return
        self._handle = job

    def assign(self, child: subprocess.Popen) -> bool:
        if self._handle is None or os.name != "nt":
            return False
        proc_handle = getattr(child, "_handle", None)
        if proc_handle is None:
            return False
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        if kernel32.AssignProcessToJobObject(self._handle, int(proc_handle)):
            return True
        err = ctypes.get_last_error()
        logging.getLogger(__name__).debug(
            "AssignProcessToJobObject failed for PID %s (winerror=%s)", child.pid, err,
        )
        return False

    def terminate(self, exit_code: int = 1) -> bool:
        if self._handle is None or os.name != "nt":
            return False
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        ok = bool(kernel32.TerminateJobObject(self._handle, exit_code))
        self.close()
        return ok

    def close(self) -> None:
        handle = self._handle
        if handle is None or os.name != "nt":
            return
        self._handle = None
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(handle)
