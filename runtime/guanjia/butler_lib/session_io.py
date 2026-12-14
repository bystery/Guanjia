"""Child NDJSON session I/O, stream deduplication, and native turn progress files."""
from __future__ import annotations

import json
import logging
import queue
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from . import runs_store
from .fs_safety import read_json_dict
from .process_identity import end_process
from .secrets import redact, sanitize_obj
from .storage import write_json


class NativeTurnFiles:
    """Observe stop requests and persist progress for one native turn."""

    def __init__(self, run_dir: Path):
        self.run_id = run_dir.name
        self.progress_path = run_dir / "native-turn.json"
        self._progress_error = None

    def cancel_requested(self) -> bool:
        return runs_store.cancel_requested(self.run_id)

    def read_progress(self) -> dict:
        return read_json_dict(self.progress_path)

    def write_progress(self, **fields) -> None:
        try:
            write_json(self.progress_path, {"updatedAt": time.time(), **fields})
        except OSError as exc:
            detail = redact(str(exc))
            if detail != self._progress_error:
                logging.getLogger(__name__).warning("Native progress unavailable at %s: %s: %s",
                                                    self.progress_path, type(exc).__name__, detail)
            self._progress_error = detail


def extract_message_text(message: dict) -> str:
    """Extract user-visible text blocks from a native assistant message payload."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "".join(
        block["text"]
        for block in content
        if isinstance(block, dict) and block.get("type") in ("text", "output_text")
        and isinstance(block.get("text"), str)
    )


class StreamReplyAccumulator:
    """Deduplicate streamed assistant deltas against authoritative messages across tool turns."""

    def __init__(self) -> None:
        self._order: list[str] = []
        self._texts: dict[str, str] = {}
        self._superseded: set[str] = set()
        self._after_tool: dict[str, bool] = {}
        self._generation = 0
        self._anonymous = 0

    def add(self, key: str | None, text: str, *, append: bool,
            authoritative: bool = False) -> bool:
        if not text:
            return False
        if authoritative:
            self._superseded.add(f"__stream__-{self._generation}")
            if not key or key == "__stream__":
                self._anonymous += 1
                key = f"authoritative-{self._anonymous}"
        elif not key or key == "__stream__":
            key = f"__stream__-{self._generation}"
        self._texts[key] = self._texts.get(key, "") + text if append else text
        self._after_tool.pop(key, None)
        self._after_tool[key] = authoritative
        if key not in self._order:
            self._order.append(key)
        if authoritative:
            self._generation += 1
        return True

    def tool_boundary(self) -> None:
        self._after_tool.clear()
        self._generation += 1

    def text(self) -> str:
        return "\n".join(self._texts[key] for key in self._order if key not in self._superseded)

    def final_message(self) -> tuple[str, bool]:
        for key in reversed(self._after_tool):
            if key not in self._superseded:
                return self._texts[key], self._after_tool[key]
        return "", False


class JsonLineSession:
    """Own a child's NDJSON frame queue, stdio logs and process shutdown."""

    def __init__(self, proc: subprocess.Popen, io_log: Path | None = None):
        self.proc = proc
        self._frames = queue.SimpleQueue()
        self._eof = False
        self._stderr = deque(maxlen=64)
        self._log_lock = threading.Lock()
        self._io_log = io_log
        self._readers = (
            threading.Thread(target=self._read_stdout, daemon=True),
            threading.Thread(target=self._read_stderr, daemon=True),
        )
        for reader in self._readers:
            reader.start()

    @staticmethod
    def _line(raw: bytes | str) -> str:
        return (raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw).rstrip("\r\n")

    def _log(self, direction: str, line: str) -> None:
        with self._log_lock:
            if self._io_log is None:
                return
            try:
                with self._io_log.open("a", encoding="utf-8") as handle:
                    handle.write(f"{direction} {line}\n")
            except OSError as exc:
                logging.getLogger(__name__).warning("Native I/O log unavailable at %s: %s: %s",
                                                    self._io_log, type(exc).__name__, redact(str(exc)))
                self._io_log = None

    def _read_stdout(self) -> None:
        try:
            for raw in self.proc.stdout:
                line = self._line(raw)
                if not line.strip():
                    continue
                try:
                    frame = json.loads(line)
                except json.JSONDecodeError:
                    self._log("<", redact(line))
                    continue
                if self._io_log is not None:
                    self._log("<", json.dumps(sanitize_obj(frame), ensure_ascii=False))
                if isinstance(frame, dict):
                    self._frames.put(frame)
        except (OSError, ValueError) as exc:
            self._frames.put(exc)
        finally:
            self._frames.put(None)

    def _read_stderr(self) -> None:
        try:
            for raw in self.proc.stderr:
                line = self._line(raw)
                if line.strip():
                    cleaned = redact(line)
                    self._stderr.append(cleaned)
                    self._log("!", cleaned)
        except (OSError, ValueError) as exc:
            self._stderr.append(f"{type(exc).__name__}: {redact(str(exc))}")

    def receive(self, timeout: float | None = None) -> dict | None:
        if self._eof:
            return None
        frame = self._frames.get(timeout=timeout)
        if isinstance(frame, Exception):
            raise OSError(f"Native stdout read failed: {type(frame).__name__}: {redact(str(frame))}") from frame
        self._eof = frame is None
        return frame

    def send(self, payload: dict) -> None:
        line = json.dumps(payload, ensure_ascii=False)
        data = line + "\n"
        self.proc.stdin.write(data.encode("utf-8") if getattr(self.proc.stdin, "encoding", None) is None else data)
        self.proc.stdin.flush()
        if self._io_log is not None:
            self._log(">", json.dumps(sanitize_obj(payload), ensure_ascii=False))

    def stderr_preview(self) -> str:
        return "\n".join(self._stderr.copy()).strip()

    def close(self, *, grace: float) -> str:
        try:
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.close()
            except OSError:
                pass  # Child may already have closed stdin (BrokenPipeError / Windows EINVAL).
            try:
                self.proc.wait(timeout=grace)
                return "exited"
            except subprocess.TimeoutExpired:
                return end_process(self.proc)
        finally:
            for reader in self._readers:
                reader.join(timeout=1)
            if any(reader.is_alive() for reader in self._readers):
                try:
                    end_process(self.proc)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                for reader in self._readers:
                    reader.join(timeout=1)
            for reader, pipe in zip(self._readers, (self.proc.stdout, self.proc.stderr)):
                if pipe is not None and not reader.is_alive():
                    try:
                        pipe.close()
                    except OSError:
                        pass
