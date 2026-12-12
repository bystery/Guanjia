# -*- coding: utf-8 -*-
"""File-based discovery of native executables backed by SQLite."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from . import db


def windows_file_version(path: str) -> str | None:
    if os.name != "nt":
        return None
    try:
        info = Path(path).stat()
        return _file_version(path, info.st_mtime_ns, info.st_size)
    except OSError:
        return None


@lru_cache(maxsize=32)
def _file_version(path: str, _modified: int, _size: int) -> str | None:
    import ctypes
    from ctypes import wintypes

    version = ctypes.WinDLL("version", use_last_error=True)
    size = version.GetFileVersionInfoSizeW(path, None)
    if not size:
        return None
    buffer = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(path, 0, size, buffer):
        return None
    pointer, length = ctypes.c_void_p(), wintypes.UINT()
    if not version.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)) or length.value < 24:
        return None
    words = ctypes.cast(pointer, ctypes.POINTER(wintypes.DWORD))
    if words[0] != 0xFEEF04BD:
        return None
    high, low = words[4], words[5]
    return ".".join(map(str, (high >> 16, high & 0xFFFF, low >> 16)))


def saved_paths() -> dict[str, str]:
    with db.connect() as conn:
        rows = conn.execute("SELECT key, path FROM detected_paths").fetchall()
    return {row["key"]: row["path"] for row in rows}


def save_detected_paths(updates: dict[str, str]) -> None:
    if not updates:
        return
    now = time.time()
    with db.transaction() as conn:
        for key, path in updates.items():
            conn.execute(
                """INSERT INTO detected_paths (key, path, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET path = excluded.path,
                                                  updated_at = excluded.updated_at""",
                (key, path, now),
            )


def _version_sort_key(path: Path) -> tuple:
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.casefold())
        for part in re.split(r"([0-9]+)", path.name)
        if part
    )


def _file_version_key(path: str) -> tuple[int, ...]:
    version = windows_file_version(path)
    if not version:
        return ()
    return tuple(int(part) for part in version.split(".") if part.isdigit())


@lru_cache(maxsize=32)
def _cli_version_key(path: str, _modified: int, _size: int, arg: str) -> tuple:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    # 输出落临时文件而非管道：CLI 的孙进程继承管道会让 communicate() 在超时杀进程后仍永久阻塞。
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen(
                [path, arg],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                creationflags=flags,
            )
        except OSError:
            return ()
        try:
            returncode = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                               capture_output=True, timeout=5, check=False)
            else:
                proc.kill()
            proc.wait(timeout=5)
            return ()
        if returncode != 0:
            return ()
        out.seek(0)
        text = out.read().decode("utf-8", errors="replace").strip()
    match = re.search(r"(\d+(?:\.\d+)+)(?:-([A-Za-z0-9.]+))?", text)
    if not match:
        return ()
    core = tuple(int(part) for part in match.group(1).split("."))
    pre = match.group(2)
    if not pre:
        return (core, (1,))
    pre_parts = tuple(
        (0, int(tok)) if tok.isdigit() else (1, tok.casefold())
        for tok in pre.split(".")
    )
    return (core, (0, pre_parts))


def _executable_version_key(path: str, arg: str) -> tuple:
    try:
        info = Path(path).stat()
        return _cli_version_key(path, info.st_mtime_ns, info.st_size, arg)
    except OSError:
        return ()


def _versioned_product_path(root: Path, relative: str) -> str | None:
    if path := _existing(str(root / relative)):
        return path
    versions_dir = root / "versions"
    if versions_dir.is_dir():
        for ver_dir in sorted((p for p in versions_dir.iterdir() if p.is_dir()), key=_version_sort_key, reverse=True):
            if path := _existing(str(ver_dir / relative)):
                return path
    return None


def _existing(value) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        path = Path(value).expanduser()
        if not path.is_absolute() or not path.is_file():
            return None
        return str(path.resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return None


def command_on_path(command: str) -> str | None:
    cwd = Path.cwd().resolve()
    executable = f"{command}.exe" if os.name == "nt" else command
    for entry in os.get_exec_path():
        directory = Path(entry.strip('"'))
        try:
            if not directory.is_absolute() or directory.resolve() == cwd:
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        if path := _existing(shutil.which(str(directory / executable))):
            return path
    return None


@dataclass(frozen=True)
class InstallPath:
    key: str
    default: str
    candidates: tuple[Path, ...] = ()
    commands: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    candidate_globs: tuple[tuple[Path, str], ...] = ()
    windows_product: tuple[str, str] | None = None
    msix_product: tuple[str, str] | None = None
    prefer_newest: bool = False
    version_arg: str | None = None

    def explicit(self) -> str | None:
        for key in (self.key, *self.aliases):
            value = os.environ.get(key, "").strip()
            if value:
                return shutil.which(value) or value
        return None

    def value(self) -> str:
        return self.inspect(saved_paths())["value"]

    def require(self) -> str:
        row = self.inspect(saved_paths())
        if not row["verified"]:
            raise FileNotFoundError(f"{self.key}: {row['value']}")
        return row["value"]

    def _auto_candidates(self) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()

        def add(raw: str | None) -> None:
            if path := _existing(raw):
                norm = os.path.normcase(path)
                if norm not in seen:
                    seen.add(norm)
                    found.append(path)

        if self.msix_product:
            prefix, relative = self.msix_product
            for root in _msix_package_roots(prefix):
                add(str(root / relative))
        for candidate in self.candidates:
            add(str(candidate))
        if self.windows_product:
            product, relative = self.windows_product
            for root in _registered_install_roots(product):
                add(_versioned_product_path(root, relative))
        for directory, pattern in self.candidate_globs:
            for candidate in sorted(directory.glob(pattern), reverse=True):
                add(str(candidate))
        for command in self.commands:
            add(command_on_path(command))
        add(self.default)
        return found

    def inspect(self, saved: dict) -> dict:
        if (explicit := self.explicit()) is not None:
            verified = _existing(explicit)
            return self._report(verified or explicit, "explicit", verified is not None)
        saved_path = _existing(saved.get(self.key))
        if self.version_arg or self.prefer_newest:
            auto = self._auto_candidates()
            if saved_path and os.path.normcase(saved_path) not in {os.path.normcase(p) for p in auto}:
                return self._report(saved_path, "saved", True)
            pool = ([saved_path] if saved_path else []) + [
                p for p in auto if not saved_path or os.path.normcase(p) != os.path.normcase(saved_path)
            ]
            if pool:
                version_key = (
                    (lambda p: _executable_version_key(p, self.version_arg))
                    if self.version_arg
                    else _file_version_key
                )
                best = pool[0] if len(pool) == 1 else max(
                    enumerate(pool),
                    key=lambda item: (version_key(item[1]), -item[0]),
                )[1]
                default_norm = os.path.normcase(_existing(self.default) or "")
                if saved_path and os.path.normcase(best) == os.path.normcase(saved_path):
                    return self._report(best, "saved", True)
                if default_norm and os.path.normcase(best) == default_norm:
                    return self._report(best, "default", True)
                return self._report(best, "detected", True)
            return self._report(self.default, "default", False)
        if saved_path:
            return self._report(saved_path, "saved", True)
        if path := _existing(self.default):
            return self._report(path, "default", True)
        for candidate in self.candidates:
            if path := _existing(str(candidate)):
                return self._report(path, "detected", True)
        if self.windows_product:
            product, relative = self.windows_product
            for root in _registered_install_roots(product):
                if path := _versioned_product_path(root, relative):
                    return self._report(path, "detected", True)
        if self.msix_product:
            prefix, relative = self.msix_product
            for root in _msix_package_roots(prefix):
                if path := _existing(str(root / relative)):
                    return self._report(path, "detected", True)
        for directory, pattern in self.candidate_globs:
            for candidate in sorted(directory.glob(pattern), reverse=True):
                if path := _existing(str(candidate)):
                    return self._report(path, "detected", True)
        for command in self.commands:
            if path := command_on_path(command):
                return self._report(path, "detected", True)
        return self._report(self.default, "default", False)

    def _report(self, value: str, source: str, verified: bool) -> dict:
        return {"key": self.key, "value": value, "source": source, "verified": verified}


def probe(settings: tuple[InstallPath, ...], *, apply: bool = False) -> dict:
    _registered_install_roots.cache_clear()
    _msix_package_roots.cache_clear()
    saved = saved_paths()
    rows = [setting.inspect(saved) for setting in settings]
    updates = {row["key"]: row["value"] for row in rows if row["source"] == "detected"}
    if not apply or not updates:
        return {"paths": rows, "changed": []}
    save_detected_paths(updates)
    return {"paths": rows, "changed": sorted(updates)}


def windows_install_candidates(product: str, relative: str) -> tuple[Path, ...]:
    if os.name != "nt":
        return ()
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    roots = [local / "Programs" / product, local / product]
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        if parent := os.environ.get(key):
            roots.append(Path(parent) / product)
    return tuple(root / relative for root in roots)


@lru_cache
def _msix_package_roots(package_prefix: str) -> tuple[Path, ...]:
    if os.name != "nt":
        return ()
    import winreg

    prefix = f"{package_prefix.casefold()}_"
    subkey = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    entries: list[tuple[str, Path]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, access=winreg.KEY_READ) as parent:
            for index in range(winreg.QueryInfoKey(parent)[0]):
                try:
                    name = winreg.EnumKey(parent, index)
                    if not name.casefold().startswith(prefix):
                        continue
                    with winreg.OpenKey(parent, name) as item:
                        root = str(winreg.QueryValueEx(item, "PackageRootFolder")[0]).strip()
                    if root:
                        entries.append((name, Path(root)))
                except OSError:
                    continue
    except OSError:
        return ()
    entries.sort(key=lambda pair: _version_sort_key(Path(pair[0])), reverse=True)
    return tuple(dict.fromkeys(root for _, root in entries))


@lru_cache
def _registered_install_roots(product: str) -> tuple[Path, ...]:
    if os.name != "nt":
        return ()
    import winreg

    match = re.compile(rf"^{re.escape(product)}(?:\s+v?\d[^ ]*)?(?: \(User\))?$", re.IGNORECASE)
    roots = []
    subkey = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, subkey, access=winreg.KEY_READ | view) as parent:
                    for index in range(winreg.QueryInfoKey(parent)[0]):
                        try:
                            name = winreg.EnumKey(parent, index)
                            with winreg.OpenKey(parent, name) as item:
                                if not match.fullmatch(str(winreg.QueryValueEx(item, "DisplayName")[0])):
                                    continue
                                for field in ("InstallLocation", "DisplayIcon"):
                                    try:
                                        raw = str(winreg.QueryValueEx(item, field)[0])
                                    except OSError:
                                        continue
                                    path = Path(os.path.expandvars(raw.split(",")[0].strip().strip('"')))
                                    if path.is_absolute():
                                        roots.append(path if field == "InstallLocation" else path.parent)
                        except OSError:
                            continue
            except OSError:
                continue
    return tuple(dict.fromkeys(roots))


def windows_product_path(key: str, product: str, relative: str, *, registry_product: str | None = None,
                         **kwargs) -> InstallPath:
    return InstallPath(
        key,
        relative,
        windows_install_candidates(product, relative),
        windows_product=(registry_product or product, relative),
        **kwargs,
    )
