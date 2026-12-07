# -*- coding: utf-8 -*-
"""File-based discovery of native executables backed by SQLite."""
from __future__ import annotations

import os
import re
import shutil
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

    def inspect(self, saved: dict) -> dict:
        if (explicit := self.explicit()) is not None:
            verified = _existing(explicit)
            return self._report(verified or explicit, "explicit", verified is not None)
        if path := _existing(saved.get(self.key)):
            return self._report(path, "saved", True)
        if path := _existing(self.default):
            return self._report(path, "default", True)
        for candidate in self.candidates:
            if path := _existing(str(candidate)):
                return self._report(path, "detected", True)
        if self.windows_product:
            product, relative = self.windows_product
            for root in _registered_install_roots(product):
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
