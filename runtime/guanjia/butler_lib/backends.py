"""Explicit registrations for the native executor adapters."""
from . import backend_antigravity, backend_browser, backend_codex, backend_qoder, backend_workbuddy, backend_zcode

REGISTRY = {
    **backend_workbuddy.BACKENDS,
    **backend_qoder.BACKENDS,
    **backend_codex.BACKENDS,
    **backend_antigravity.BACKENDS,
    **backend_zcode.BACKENDS,
    **backend_browser.BACKENDS,
}


def get_backend(name: str):
    return REGISTRY[name]


def display_name(name: str) -> str:
    adapter = REGISTRY.get(name)
    return (adapter.display_name if adapter else "") or name


def backend_name(name) -> str | None:
    return name if isinstance(name, str) and name in REGISTRY else None


def backend_scope(name=None) -> list[str]:
    if name is None:
        return sorted(REGISTRY)
    key = backend_name(name)
    if key is None:
        raise ValueError("未知执行者")
    return [key]
