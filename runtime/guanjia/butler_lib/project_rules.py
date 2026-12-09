"""Locate backend-specific project instruction files within a working directory."""
from __future__ import annotations

from pathlib import Path

from .backends import get_backend


def path_for(cwd: Path, backend: str) -> Path:
    filenames = get_backend(backend).project_rule_files
    return next((cwd / name for name in filenames if (cwd / name).exists() or (cwd / name).is_symlink()),
                cwd / filenames[0])
