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
    return REGISTRY[name if name in REGISTRY else f"{name}_cli"]


def display_name(name: str) -> str:
    adapter = REGISTRY.get(name) or REGISTRY.get(f"{name}_cli")
    return (adapter.display_name if adapter else "") or name
