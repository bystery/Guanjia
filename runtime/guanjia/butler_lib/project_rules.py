"""Maintain Butler's own section of project instructions while preserving user rules."""
from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path

from .runtime_config import data_dir
from .backends import get_backend
from .storage import file_lock

_BEGIN = "<!-- guanjia:begin -->"
_END = "<!-- guanjia:end -->"


def path_for(cwd: Path, backend: str) -> Path:
    filenames = get_backend(backend).project_rule_files
    return next((cwd / name for name in filenames if (cwd / name).exists() or (cwd / name).is_symlink()),
                cwd / filenames[0])


def prepare(cwd: Path, backend: str, instructions: str | None = None,
            expected_sha: str | None = None) -> dict:
    cwd = cwd.resolve()
    path = path_for(cwd, backend)
    if not cwd.is_dir() or path.is_symlink() or not path.resolve().is_relative_to(cwd):
        raise ValueError("项目规则路径无法安全确认：规则文件须位于工作目录内且不是符号链接")
    name = hashlib.sha256(os.fsencode(path)).hexdigest()
    lock = data_dir() / "project-rule-locks" / (name + ".lock")
    with file_lock(lock):
        previous = path.read_bytes() if path.is_file() else None
        previous_hash = hashlib.sha256(previous).hexdigest() if previous is not None else None
        if expected_sha is not None and expected_sha != previous_hash:
            raise ValueError("项目规则已变更，请重新读取后再提交")
        if instructions is None:
            return {"path": str(path), "exists": previous is not None,
                    "sha256": previous_hash, "changed": False}
        if any(marker in instructions for marker in (_BEGIN, _END)):
            raise ValueError("项目说明不能包含管家的段落标记")
        text = previous.decode("utf-8") if previous else ""
        newline = "\r\n" if "\r\n" in text else "\n"
        body = newline.join((_BEGIN, "## 管家项目约定", *instructions.strip().splitlines(), _END))
        start, end = text.find(_BEGIN), text.find(_END)
        if start < 0 and end < 0:
            updated = text + (newline if not text or text.endswith(newline) else newline * 2) + body + newline
        elif text.count(_BEGIN) == text.count(_END) == 1 and end > start:
            updated = text[:start] + body + text[end + len(_END):]
        else:
            raise ValueError("现有管家段落标记不完整，请先核对项目规则")
        data = updated.encode("utf-8")
        changed = data != previous
        if changed:
            temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                temporary.write_bytes(data)
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    return {"path": str(path), "exists": True, "sha256": hashlib.sha256(data).hexdigest(),
            "changed": changed}
