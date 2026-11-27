"""WorkBuddy's per-invocation context setting."""
from functools import lru_cache
import json
from pathlib import Path


@lru_cache(maxsize=8)
def _has_native_setting(path: Path, size: int, modified: int) -> bool:
    try:
        source = path.read_bytes()
    except OSError:
        return False
    return all(marker in source for marker in (b"seedContextWindow(", b"setOverrideContextWindow",
                                                b"--settings <file-or-json>"))


def supported(cli_path: str) -> bool:
    bundle = Path(cli_path).parent.parent / "dist" / "codebuddy-lite-wb.mjs"
    try:
        stat = bundle.stat()
    except OSError:
        return False
    return _has_native_setting(bundle, stat.st_size, stat.st_mtime_ns)


def choices(model: dict) -> list[int]:
    window = model.get("contextWindow")
    sizes = window.get("supportedLengths") if isinstance(window, dict) else None
    maximum = model.get("maxInputTokens")
    if not isinstance(sizes, list) or type(maximum) not in (int, float):
        return []
    allowed = sorted({size for size in sizes if type(size) is int and 0 < size <= maximum})
    return allowed if len(allowed) > 1 else []


def arguments(size: int | None) -> list[str]:
    return [] if size is None else ["--settings", json.dumps({"contextWindow": size})]
