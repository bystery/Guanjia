"""Write and verify text on the Windows clipboard used by the plugin host."""
from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 2


def copy_text(text: str) -> bool:
    if os.name != "nt" or not text or "\0" in text:
        return False

    user = ctypes.WinDLL("user32")
    kernel = ctypes.WinDLL("kernel32")
    user.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user.CreateWindowExW.restype = wintypes.HWND
    user.DestroyWindow.argtypes = [wintypes.HWND]
    user.OpenClipboard.argtypes = [wintypes.HWND]
    user.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user.SetClipboardData.restype = wintypes.HANDLE
    user.GetClipboardData.argtypes = [wintypes.UINT]
    user.GetClipboardData.restype = wintypes.HANDLE
    kernel.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalLock.restype = ctypes.c_void_p
    kernel.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel.GlobalFree.restype = wintypes.HGLOBAL

    value = text.encode("utf-16-le") + b"\0\0"
    # EmptyClipboard requires a window owner before SetClipboardData can succeed.
    owner = user.CreateWindowExW(0, "STATIC", None, 0, 0, 0, 0, 0, None, None, None, None)
    if not owner:
        return False
    memory = None
    opened = False
    try:
        memory = kernel.GlobalAlloc(GMEM_MOVEABLE, len(value))
        if not memory or not (address := kernel.GlobalLock(memory)):
            return False
        try:
            ctypes.memmove(address, value, len(value))
        finally:
            kernel.GlobalUnlock(memory)

        deadline = time.monotonic() + 0.5
        while not (opened := bool(user.OpenClipboard(owner))):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.025)
        if not user.EmptyClipboard() or not user.SetClipboardData(CF_UNICODETEXT, memory):
            return False
        memory = None  # The system owns it after SetClipboardData succeeds.

        copied = user.GetClipboardData(CF_UNICODETEXT)
        if not copied or not (address := kernel.GlobalLock(copied)):
            return False
        try:
            return ctypes.wstring_at(address) == text
        finally:
            kernel.GlobalUnlock(copied)
    finally:
        if opened:
            user.CloseClipboard()
        if memory:
            kernel.GlobalFree(memory)
        user.DestroyWindow(owner)
