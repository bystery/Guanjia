# -*- coding: utf-8 -*-
"""butler_lib.process_usage — 发行运行时（无 psutil）的进程占用探测。

发行包内置 Python 不带 psutil，而会话/孤儿回收需要知道"某个档案是否正被
进程占用"。本模块只用标准库 ctypes 枚举进程，并经由 PEB 读取命令行、当前
目录与 HOME/USERPROFILE。单个进程读不到只降级该条记录，绝不让整张表失败：
调用方必须把 unreadable 当作"可能占用"处理，而不是"空闲"。

只读实现：除 PROCESS_QUERY_LIMITED_INFORMATION|PROCESS_VM_READ 外不申请任何
权限，不写文件、不结束进程。
"""
from __future__ import annotations

import ctypes
import re
import os
import struct
from ctypes import wintypes
from functools import cache
from pathlib import Path

from .path_security import normalized_path, within
from .process_identity import windows_process_times

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
ERROR_INVALID_PARAMETER = 87
ERROR_ACCESS_DENIED = 5
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# x64 PEB / RTL_USER_PROCESS_PARAMETERS 固定偏移（已在真实进程上核对）。
PEB_PROCESS_PARAMETERS_OFFSET = 0x20
CURRENT_DIRECTORY_OFFSET = 0x38
COMMAND_LINE_OFFSET = 0x70
ENVIRONMENT_OFFSET = 0x80
ENVIRONMENT_SIZE_OFFSET = 0x3F0

# 读取上限：命令行/路径 ≤32768 字符，环境块 ≤128KB，防止被异常长度拖入大块分配。
MAX_UNICODE_CHARS = 32768
MAX_ENVIRONMENT_BYTES = 128 * 1024

# 只对可能持有执行者档案的进程标记 unreadable：系统进程读不到与档案无关，
# 若一并标记会让调用方把所有档案都按占用保留。
@cache
def _backend_markers() -> dict:
    from .backends import REGISTRY

    return {name: backend.profile_spec.process_markers
            for name, backend in REGISTRY.items() if backend.profile_spec}


@cache
def _profile_hints() -> tuple:
    return (*{marker for group in _backend_markers().values() for marker in group},
            "chrome", "msedge", "electron", "claude", "node", "python")


@cache
def _profile_env_keys() -> tuple[str, ...]:
    from .backends import REGISTRY

    extra = [
        key
        for backend in REGISTRY.values()
        if backend.profile_spec is not None
        for key in backend.profile_spec.profile_env_keys
    ]
    return tuple(dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", *extra)))


_COMMAND_NAMES = re.compile(r"(?<![\w.-])([\w.-]+\.(?:exe|mjs|cjs|js|py))\b", re.IGNORECASE)

_PROCESS_BASIC_INFORMATION = 0


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260)]


class _PROCESS_BASIC_INFORMATION_STRUCT(ctypes.Structure):
    _fields_ = [("ExitStatus", ctypes.c_long),
                ("PebBaseAddress", ctypes.c_void_p),
                ("AffinityMask", ctypes.c_size_t),
                ("BasePriority", ctypes.c_long),
                ("UniqueProcessId", ctypes.c_size_t),
                ("InheritedFromUniqueProcessId", ctypes.c_size_t)]


if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                            ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    _kernel32.ReadProcessMemory.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.IsWow64Process.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    _kernel32.IsWow64Process.restype = wintypes.BOOL
    _ntdll.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                 wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
    _ntdll.NtQueryInformationProcess.restype = ctypes.c_long

    _IS_WOW64_PROCESS2 = getattr(_kernel32, "IsWow64Process2", None)
    if _IS_WOW64_PROCESS2 is not None:
        _IS_WOW64_PROCESS2.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.USHORT),
                                       ctypes.POINTER(wintypes.USHORT)]
        _IS_WOW64_PROCESS2.restype = wintypes.BOOL


def _read_memory(handle, address: int, size: int) -> bytes | None:
    if not address or size <= 0:
        return None
    buffer = ctypes.create_string_buffer(size)
    read = ctypes.c_size_t(0)
    if not _kernel32.ReadProcessMemory(handle, ctypes.c_void_p(address), buffer, size,
                                       ctypes.byref(read)):
        return None
    if read.value != size:
        return None
    return buffer.raw


def _read_unicode(handle, address: int) -> str | None:
    """读 UNICODE_STRING（Length/MaxLength/Buffer）；空串与读失败区分开。"""
    raw = _read_memory(handle, address, 16)
    if raw is None:
        return None
    length, _maximum, pointer = struct.unpack("<HH4xQ", raw)
    if length == 0:
        return ""
    if length % 2 or length > MAX_UNICODE_CHARS * 2:
        return None
    data = _read_memory(handle, pointer, length)
    if data is None:
        return None
    return data.decode("utf-16-le", "replace")


def _read_environment(handle, parameters: int) -> dict | None:
    """返回大写键的环境字典；块指针/长度不可信时返回 None（不猜大小）。"""
    size_raw = _read_memory(handle, parameters + ENVIRONMENT_SIZE_OFFSET, 4)
    pointer_raw = _read_memory(handle, parameters + ENVIRONMENT_OFFSET, 8)
    if size_raw is None or pointer_raw is None:
        return None
    size = struct.unpack("<I", size_raw)[0]
    pointer = struct.unpack("<Q", pointer_raw)[0]
    if not pointer or size <= 0 or size > MAX_ENVIRONMENT_BYTES:
        return None
    raw = _read_memory(handle, pointer, size)
    if raw is None:
        return None
    values = {}
    for chunk in raw.decode("utf-16-le", "replace").split("\x00"):
        if not chunk:
            continue
        key, separator, value = chunk.partition("=")
        if not separator or not key:
            continue
        values[key.upper()] = value
    return values


def _is_32bit(handle) -> bool | None:
    """目标进程为 32 位（含 WOW64）时返回 True；无法判定返回 None。"""
    if _IS_WOW64_PROCESS2 is not None:
        machine = wintypes.USHORT()
        native = wintypes.USHORT()
        if _IS_WOW64_PROCESS2(handle, ctypes.byref(machine), ctypes.byref(native)):
            return machine.value != 0
        return None
    flag = wintypes.BOOL()
    if not _kernel32.IsWow64Process(handle, ctypes.byref(flag)):
        return None
    return bool(flag.value)


def _is_profile_process(name: str, cmdline: str) -> bool:
    text = (str(name or "") + " " + str(cmdline or "")).casefold()
    return any(hint in text for hint in _profile_hints())


def _parameters_address(handle) -> int | None:
    """PEB.ProcessParameters；结构/读取失败返回 None。"""
    info = _PROCESS_BASIC_INFORMATION_STRUCT()
    status = _ntdll.NtQueryInformationProcess(handle, _PROCESS_BASIC_INFORMATION,
                                              ctypes.byref(info), ctypes.sizeof(info), None)
    if status < 0 or not info.PebBaseAddress:
        return None
    raw = _read_memory(handle, info.PebBaseAddress + PEB_PROCESS_PARAMETERS_OFFSET, 8)
    if raw is None:
        return None
    parameters = struct.unpack("<Q", raw)[0]
    return parameters or None


def _record_from(handle, pid: int, name: str) -> dict:
    """读取一个进程的命令行/cwd/env；跨位目标不做跨位读取。"""
    record = {"pid": pid, "name": name, "cmdline": "", "cwd": None,
              "env": {"HOME": None, "USERPROFILE": None}, "unreadable": False}
    cmdline = ""
    cwd = None
    environment = None
    if _is_32bit(handle) is not True:
        parameters = _parameters_address(handle)
        if parameters is not None:
            cmdline = _read_unicode(handle, parameters + COMMAND_LINE_OFFSET) or ""
            cwd = _read_unicode(handle, parameters + CURRENT_DIRECTORY_OFFSET)
            environment = _read_environment(handle, parameters)
    record["cmdline"] = cmdline
    record["cwd"] = cwd
    if environment is not None:
        record["env"] = {key: environment.get(key) for key in _profile_env_keys()}
    record["unreadable"] = _is_profile_process(name, cmdline) and (
        not cmdline or cwd is None or environment is None)
    return record


def _snapshot(pid: int, name: str) -> dict | None:
    """单个进程快照；进程在枚举与打开之间消失返回 None（跳过）。"""
    handle = _kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid)
    if not handle:
        if ctypes.get_last_error() == ERROR_INVALID_PARAMETER:
            return None
        return {"pid": pid, "name": name, "cmdline": "", "cwd": None,
                "env": {"HOME": None, "USERPROFILE": None},
                "unreadable": _is_profile_process(name, "")}
    try:
        return _record_from(handle, pid, name)
    finally:
        _kernel32.CloseHandle(handle)


def _process_table() -> list[tuple[int, int, str]] | None:
    snapshot = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return None
    entries = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not _kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return None
        while True:
            entries.append((int(entry.th32ProcessID), int(entry.th32ParentProcessID), str(entry.szExeFile)))
            if not _kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                return entries
    finally:
        _kernel32.CloseHandle(snapshot)


def scan_processes() -> list[dict] | None:
    """Read command and profile evidence for the current process table."""
    if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8:
        return None  # 32 位解释器无法按 x64 偏移读取目标 PEB
    entries = _process_table()
    if entries is None:
        return None
    return [record for pid, _, name in entries if pid > 4
            and (record := _snapshot(pid, name)) is not None]


def runner_tree_cpu_times(root_pid: int) -> dict[tuple[int, int], float] | None:
    """Read CPU seconds by PID and creation FILETIME for a Windows runner tree."""
    if os.name != "nt":
        return None
    entries = _process_table()
    if entries is None or all(pid != root_pid for pid, _, _ in entries):
        return None
    children = {}
    for pid, parent, _ in entries:
        children.setdefault(parent, []).append(pid)
    times = {}
    visited = set()
    todo = [root_pid]
    while todo:
        pid = todo.pop()
        if pid in visited:
            continue
        visited.add(pid)
        todo.extend(children.get(pid, ()))
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            continue
        try:
            if values := windows_process_times(_kernel32, handle):
                created, ticks = values
                times[pid, created] = ticks / 10_000_000
        finally:
            _kernel32.CloseHandle(handle)
    return times or None


def usage_snapshot() -> list[dict] | None:
    """Collect path evidence from the running processes without retaining full environments."""
    try:
        import psutil
    except ImportError:
        snapshot = scan_processes()
        if snapshot is None:
            return None
        return [
            {**record, "error": "进程信息不可读（ctypes）"} if record["unreadable"] else record
            for record in snapshot
        ]

    records = []
    try:
        for proc in psutil.process_iter(["pid", "name"]):
            name = proc.info["name"] or ""
            record = {"pid": proc.info["pid"], "name": name}
            getters = [("cwd", proc.cwd), ("env", proc.environ), ("cmdline", proc.cmdline)]
            if not name or _is_profile_process(name, ""):
                getters.append(("openFiles", proc.open_files))
            try:
                for key, getter in getters:
                    try:
                        value = getter()
                    except (psutil.AccessDenied, OSError):
                        record["error"] = "进程信息不可读（psutil）"
                        continue
                    if key == "env":
                        value = {key: value.get(key) for key in _profile_env_keys()}
                    elif key == "cmdline":
                        value = " ".join(value)
                    elif key == "openFiles":
                        value = [item.path for item in value]
                    record[key] = value
            except psutil.NoSuchProcess:
                continue
            records.append(record)
    except (psutil.Error, OSError):
        return None
    return records


def profile_usage(backend: str, profile: Path, snapshot) -> str | None:
    """Positive path evidence wins for any process. Unreadable records protect their own executor family."""
    if snapshot is None:
        return "无法枚举进程，按占用保留"
    markers = _backend_markers().get(backend)
    if markers is None:
        return f"未知档案执行者 {backend}，无法判断进程归属"
    target = normalized_path(profile)
    for record in snapshot:
        if not isinstance(record, dict):
            return "进程快照记录形状无效，无法判定"
        env = record.get("env") or {}
        values = (record.get("cwd"), *env.values(), *(record.get("openFiles") or ()))
        pid = record.get("pid", "?")
        for value in values:
            if not isinstance(value, str) or not os.path.isabs(value):
                continue
            path = normalized_path(value)
            if path and target and within(path, [target]):
                return f"进程 {pid} 正在使用该档案"
        cmdline = str(record.get("cmdline") or "")
        normalized_cmdline = os.path.normcase(cmdline)
        if target and target in normalized_cmdline:
            return f"进程 {pid} 的命令行引用该档案"
        if record.get("error"):
            command_names = (str(record.get("name") or ""), *_COMMAND_NAMES.findall(cmdline))
            if any(marker in name.casefold() for name in command_names for marker in markers):
                return f"执行者进程 {pid} 的占用无法判定：{record['error']}"
    return None


def directory_in_use(directory: Path, snapshot=None) -> str | None:
    """Return a reason if any other live process references `directory` via cwd, env, open files, or cmdline."""
    target = normalized_path(directory)
    if not target:
        return None
    records = usage_snapshot() if snapshot is None else snapshot
    if records is None:
        return "无法枚举进程，按占用保留"
    self_pid = os.getpid()
    for record in records:
        if not isinstance(record, dict) or record.get("pid") == self_pid:
            continue
        pid = record.get("pid", "?")
        env = record.get("env") or {}
        values = (record.get("cwd"), *env.values(), *(record.get("openFiles") or ()))
        for value in values:
            if not isinstance(value, str) or not os.path.isabs(value):
                continue
            path = normalized_path(value)
            if path and within(path, [target]):
                return f"进程 {pid} 正在占用工作目录"
        cmdline = str(record.get("cmdline") or "")
        if target in os.path.normcase(cmdline):
            return f"进程 {pid} 命令行仍引用工作目录"
    return None
