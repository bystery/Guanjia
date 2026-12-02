"""ZCode isolated credential storage."""
from __future__ import annotations

import os
import re
import secrets
from pathlib import Path
from .storage import file_lock

ZCODE_SECRET_FILE = ".credential-secret"
ZCODE_SECRET_ENV = "ZCODE_CREDENTIAL_SECRET"


def profile_file(home: Path, name: str) -> Path:
    return home / ".zcode" / "v2" / name


def _secret_file(home: Path) -> Path:
    return profile_file(home, ZCODE_SECRET_FILE)


def ensure_credential_secret(home: Path) -> str:
    """每个隔离账号独享 >=32 字节随机 secret（0o600），enc:v1: 凭据统一用它。"""
    path = _secret_file(home)
    with file_lock(path.with_name(path.name + ".lock")):
        try:
            existing = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            value = secrets.token_hex(32)
            temporary = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
            try:
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(value + "\n")
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            return value
        if len(existing) < 32 or not re.fullmatch(r"[A-Za-z0-9]+", existing):
            raise ValueError(f"Invalid ZCode credential secret: {path}")
        return existing


def credential_secret_env(home: Path) -> dict:
    return {ZCODE_SECRET_ENV: ensure_credential_secret(home)}
