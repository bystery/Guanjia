# -*- coding: utf-8 -*-
"""Local AI host MCP registration, single-toggle switch, and live-session tracking."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
import tomllib
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import db, process_identity
from .runtime_config import data_dir

_DISABLED_KEY = "host_links.disabled"
_LIVE_PREFIX = "host_links.live:"
_SERVER_NAME = "guanjia"
_TOGGLE_LOCK = threading.Lock()


@dataclass(frozen=True)
class HostSpec:
    id: str
    label: str
    config_rel: Callable[[Path, Path], Path]
    detect_paths: Callable[[Path, Path], tuple[Path, ...]]
    kind: str = "json_mcp_servers"  # json_mcp_servers | json_zcode | json_vscode | toml_codex
    mirror_rel: Callable[[Path, Path], tuple[Path, ...]] = lambda _h, _a: ()
    detect_command: str | None = None


def _win_appdata(home: Path) -> Path:
    env = os.environ.get("APPDATA", "").strip()
    return Path(env) if env else home / "AppData" / "Roaming"


def _specs() -> tuple[HostSpec, ...]:
    return (
        HostSpec(
            id="qoder_cn",
            label="Qoder CN",
            config_rel=lambda h, _a: h / ".qoder-cn" / "mcp.json",
            detect_paths=lambda h, _a: (h / ".qoder-cn",),
            mirror_rel=lambda h, _a: (h / ".qoder-cn" / "settings.json",),
        ),
        HostSpec(
            id="qoder",
            label="Qoder 国际版",
            config_rel=lambda h, _a: h / ".qoder" / "mcp.json",
            detect_paths=lambda h, _a: (h / ".qoder",),
            mirror_rel=lambda h, _a: (h / ".qoder" / "settings.json",),
        ),
        HostSpec(
            id="qoderwork_cn",
            label="QoderWork CN",
            config_rel=lambda h, _a: h / ".qoderworkcn" / "mcp.json",
            detect_paths=lambda h, _a: (h / ".qoderworkcn",),
            mirror_rel=lambda h, _a: (h / ".qoderworkcn" / "settings.json",),
        ),
        HostSpec(
            id="codex",
            label="Codex",
            config_rel=lambda h, _a: h / ".codex" / "config.toml",
            detect_paths=lambda h, _a: (h / ".codex",),
            kind="toml_codex",
            detect_command="codex",
        ),
        HostSpec(
            id="antigravity",
            label="Antigravity",
            config_rel=lambda h, _a: h / ".gemini" / "config" / "mcp_config.json",
            detect_paths=lambda h, _a: (h / ".gemini" / "antigravity", h / ".gemini" / "config"),
        ),
        HostSpec(
            id="claude",
            label="Claude Code",
            config_rel=lambda h, _a: h / ".claude.json",
            detect_paths=lambda h, _a: (h / ".claude.json", h / ".claude"),
            detect_command="claude",
        ),
        HostSpec(
            id="cursor",
            label="Cursor",
            config_rel=lambda h, _a: h / ".cursor" / "mcp.json",
            detect_paths=lambda h, _a: (h / ".cursor",),
        ),
        HostSpec(
            id="zcode",
            label="ZCode",
            config_rel=lambda h, _a: h / ".zcode" / "cli" / "config.json",
            detect_paths=lambda h, _a: (h / ".zcode",),
            kind="json_zcode",
        ),
        HostSpec(
            id="workbuddy",
            label="WorkBuddy / CodeBuddy",
            config_rel=lambda h, _a: (
                Path(os.environ["WORKBUDDY_CONFIG_DIR"].strip()) / "mcp.json"
                if os.environ.get("WORKBUDDY_CONFIG_DIR", "").strip()
                else (
                    h / ".codebuddy" / "mcp.json"
                    if not (h / ".workbuddy").exists() and (h / ".codebuddy").exists()
                    else h / ".workbuddy" / "mcp.json"
                )
            ),
            detect_paths=lambda h, _a: (h / ".workbuddy", h / ".codebuddy"),
            mirror_rel=lambda h, _a: (
                (h / ".workbuddy" / "mcp.json",)
                if not os.environ.get("WORKBUDDY_CONFIG_DIR", "").strip()
                and not (h / ".workbuddy").exists()
                and (h / ".codebuddy").exists()
                else (h / ".codebuddy" / "mcp.json",)
            ),
        ),
        HostSpec(
            id="trae_cn",
            label="Trae CN",
            config_rel=lambda _h, a: a / "Trae CN" / "User" / "mcp.json",
            detect_paths=lambda h, a: (a / "Trae CN", h / ".trae-cn"),
        ),
        HostSpec(
            id="vscode",
            label="VS Code",
            config_rel=lambda _h, a: a / "Code" / "User" / "mcp.json",
            detect_paths=lambda _h, a: (a / "Code",),
            kind="json_vscode",
        ),
    )


_SPECS_BY_ID = {spec.id: spec for spec in _specs()}
_HOST_ID_ALIASES = {"workbuddy_ai": "workbuddy"}


def _canonical_host_id(host_id: str | None) -> str | None:
    if not isinstance(host_id, str) or not host_id:
        return None
    return _HOST_ID_ALIASES.get(host_id, host_id)


def _read_kv_conn(conn, key: str, default):
    row = conn.execute("SELECT value_json FROM kv_settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row["value_json"])
    except (ValueError, TypeError):
        return default


def _write_kv_conn(conn, key: str, value) -> None:
    now = time.time()
    payload = json.dumps(value, ensure_ascii=False)
    conn.execute(
        """INSERT INTO kv_settings (key, value_json, updated_at) VALUES (?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json,
                                          updated_at = excluded.updated_at""",
        (key, payload, now),
    )


def _read_kv(key: str, default):
    with db.connect() as conn:
        return _read_kv_conn(conn, key, default)


def _disabled_set() -> set[str]:
    raw = _read_kv(_DISABLED_KEY, [])
    return {item for item in raw if isinstance(item, str) and item} if isinstance(raw, list) else set()


def is_disabled(host_id: str | None) -> bool:
    canon = _canonical_host_id(host_id)
    return bool(canon) and canon in _disabled_set()


def _set_disabled(host_id: str, disabled: bool) -> None:
    canon = _canonical_host_id(host_id)
    if not canon:
        return
    with db.transaction() as conn:
        raw = _read_kv_conn(conn, _DISABLED_KEY, [])
        items = {item for item in raw if isinstance(item, str) and item} if isinstance(raw, list) else set()
        if disabled:
            items.add(canon)
        else:
            items.discard(canon)
        _write_kv_conn(conn, _DISABLED_KEY, sorted(items))


def _filter_alive(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    alive = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("pid")
        created = entry.get("created")
        if type(pid) is int and type(created) is int and process_identity.is_alive(pid, created):
            alive.append(entry)
    return alive


def _prune_live(host_id: str) -> list[dict]:
    canon = _canonical_host_id(host_id)
    if not canon:
        return []
    key = _LIVE_PREFIX + canon
    with db.transaction() as conn:
        raw = _read_kv_conn(conn, key, [])
        alive = _filter_alive(raw)
        if not isinstance(raw, list) or len(alive) != len(raw):
            _write_kv_conn(conn, key, alive)
        return alive


def register_live(host_id: str | None) -> None:
    canon = _canonical_host_id(host_id)
    if not canon or canon == "standalone":
        return
    pid = os.getpid()
    created = process_identity.create_time(pid)
    if created is None:
        return
    key = _LIVE_PREFIX + canon
    with db.transaction() as conn:
        alive = [
            e for e in _filter_alive(_read_kv_conn(conn, key, []))
            if not (e.get("pid") == pid and e.get("created") == created)
        ]
        alive.append({"pid": pid, "created": created, "startedAt": time.time()})
        _write_kv_conn(conn, key, alive)


def unregister_live(host_id: str | None) -> None:
    canon = _canonical_host_id(host_id)
    if not canon or canon == "standalone":
        return
    pid = os.getpid()
    created = process_identity.create_time(pid)
    key = _LIVE_PREFIX + canon
    with db.transaction() as conn:
        raw = _read_kv_conn(conn, key, [])
        if not isinstance(raw, list):
            return
        kept = [
            e for e in raw
            if isinstance(e, dict)
            and not (e.get("pid") == pid and (created is None or e.get("created") == created))
        ]
        if len(kept) != len(raw):
            _write_kv_conn(conn, key, kept)


def _gui_python() -> str:
    exe = Path(sys.executable)
    if os.name == "nt":
        pythonw = exe.with_name("pythonw.exe")
        if pythonw.is_file():
            return str(pythonw)
    return str(exe)


def _resolve_launcher_command(host_id: str, launcher: Path | None = None) -> tuple[str, list[str], dict[str, str]]:
    if launcher is None:
        candidate = Path(__file__).resolve().parents[3] / "bin" / "launch_mcp.py"
        if candidate.is_file():
            launcher = candidate
    env = {"GUANJIA_HOST": host_id}
    if launcher is not None and Path(launcher).is_file():
        resolved_launcher = Path(launcher).resolve()
        # Standalone Windows installer layout (<install>/app/bin/launch_mcp.py -> <install>/bin/guanjia-mcp.exe):
        # prefer the native console shim so both direct spawn and PowerShell 5.1 wrappers keep stdio intact.
        if os.name == "nt" and len(resolved_launcher.parents) >= 3:
            bundled_mcp = resolved_launcher.parents[2] / "bin" / "guanjia-mcp.exe"
            if bundled_mcp.is_file() and (resolved_launcher.parents[2] / "python" / "python.exe").is_file():
                return str(bundled_mcp), [], env
        return _gui_python(), ["-X", "utf8", str(resolved_launcher)], env
    if found := shutil.which("guanjia-mcp"):
        return found, [], env
    return _gui_python(), ["-X", "utf8", "-m", "runtime.mcp.mcp_server"], env


def _backup_file(host_id: str, path: Path) -> Path | None:
    if not path.is_file():
        return None
    backup_dir = data_dir() / "host-config-backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    target = backup_dir / f"{host_id}-{path.name}-{stamp}.bak"
    counter = 1
    while target.exists():
        target = backup_dir / f"{host_id}-{path.name}-{stamp}-{counter}.bak"
        counter += 1
    shutil.copy2(path, target)
    return target


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.guanjia-{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        for attempt in range(4):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if os.name != "nt" or attempt == 3:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _strip_jsonc(raw: str) -> str:
    """Strip // and /* */ comments plus trailing commas outside JSON strings."""
    out: list[str] = []
    i, n = 0, len(raw)
    in_str = False
    while i < n:
        ch = raw[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and raw[i + 1] == "/":
            i += 2
            while i < n and raw[i] not in ("\n", "\r"):
                i += 1
        elif ch == "/" and i + 1 < n and raw[i + 1] == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i = i + 2 if i + 1 < n else n
        else:
            out.append(ch)
            i += 1
    no_comments = "".join(out)
    # Remove trailing commas before } or ] outside strings.
    cleaned: list[str] = []
    i, n = 0, len(no_comments)
    in_str = False
    while i < n:
        ch = no_comments[i]
        if in_str:
            cleaned.append(ch)
            if ch == "\\" and i + 1 < n:
                cleaned.append(no_comments[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            cleaned.append(ch)
            i += 1
            continue
        if ch == ",":
            j = i + 1
            while j < n and no_comments[j] in " \t\r\n":
                j += 1
            if j < n and no_comments[j] in "}]":
                i += 1
                continue
        cleaned.append(ch)
        i += 1
    return "".join(cleaned)


def _read_json_obj(path: Path, *, allow_jsonc: bool = False) -> dict:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8-sig")
    if not raw.strip():
        return {}
    try:
        obj = json.loads(raw)
    except ValueError:
        if not allow_jsonc:
            raise
        obj = json.loads(_strip_jsonc(raw))
    if not isinstance(obj, dict):
        raise ValueError(f"{path} 顶层必须是 JSON 对象")
    return obj


def _json_servers_holder(doc: dict, kind: str, *, create: bool) -> dict | None:
    if kind == "json_zcode":
        mcp = doc.get("mcp")
        if mcp is None:
            if not create:
                return None
            mcp = {}
            doc["mcp"] = mcp
        if not isinstance(mcp, dict):
            raise ValueError("mcp 字段不是对象")
        servers = mcp.get("servers")
        if servers is None:
            if not create:
                return None
            servers = {}
            mcp["servers"] = servers
        if not isinstance(servers, dict):
            raise ValueError("mcp.servers 字段不是对象")
        return servers
    key = "servers" if kind == "json_vscode" else "mcpServers"
    servers = doc.get(key)
    if servers is None:
        if not create:
            return None
        servers = {}
        doc[key] = servers
    if not isinstance(servers, dict):
        raise ValueError(f"{key} 字段不是对象")
    return servers


def _build_json_entry(spec: HostSpec, launcher: Path | None) -> dict:
    command, args, env = _resolve_launcher_command(spec.id, launcher)
    entry: dict = {"command": command, "args": args, "env": env}
    if spec.id in ("qoder_cn", "qoderwork_cn", "vscode"):
        entry = {"type": "stdio", **entry}
    return entry


def _toml_quote(value: str) -> str:
    # Single-quoted literal string when safe (Windows paths read cleanly); escape otherwise.
    if "'" not in value and "\n" not in value and "\r" not in value:
        return f"'{value}'"
    return json.dumps(value, ensure_ascii=False)


def _parse_toml_section_header(line: str) -> tuple[str, bool] | None:
    """Parse a TOML [table] or [[array]] header line while allowing brackets inside quoted keys."""
    s = line.strip()
    if not s.startswith("["):
        return None
    is_array = s.startswith("[[")
    idx = 2 if is_array else 1
    in_quote: str | None = None
    n = len(s)
    while idx < n:
        ch = s[idx]
        if in_quote:
            if ch == "\\" and in_quote == '"' and idx + 1 < n:
                idx += 2
                continue
            if ch == in_quote:
                in_quote = None
            idx += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            idx += 1
            continue
        if ch == "]":
            if is_array:
                if idx + 1 >= n or s[idx + 1] != "]":
                    return None
                tail = s[idx + 2:].strip()
                header = s[2:idx].strip()
            else:
                tail = s[idx + 1:].strip()
                header = s[1:idx].strip()
            if not header or (tail and not tail.startswith("#")):
                return None
            return header, is_array
        idx += 1
    return None


def _is_guanjia_toml_header(header: str) -> bool:
    parts = re.findall(r'"[^"]*"|\'[^\']*\'|[^.\s]+', header.strip())
    if len(parts) < 2:
        return False
    norm = [p.strip().strip('"\'') for p in parts]
    return norm[0] == "mcp_servers" and norm[1] == _SERVER_NAME


def _without_toml_guanjia(parsed: dict) -> dict:
    copy = json.loads(json.dumps(parsed, default=str))
    servers = copy.get("mcp_servers")
    if isinstance(servers, dict):
        servers.pop(_SERVER_NAME, None)
        if not servers:
            copy.pop("mcp_servers", None)
    return copy


def _strip_toml_guanjia_sections(text: str) -> tuple[str, bool]:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skipping = False
    removed = False
    for line in lines:
        parsed_header = _parse_toml_section_header(line)
        if parsed_header is not None:
            header, is_array = parsed_header
            if not is_array and _is_guanjia_toml_header(header):
                skipping = True
                removed = True
                continue
            skipping = False
        if not skipping:
            out.append(line)
    result = "".join(out)
    if removed:
        result = re.sub(r"\n{3,}", "\n\n", result).rstrip() + ("\n" if result.strip() else "")
    return result, removed


def _toml_has_guanjia(text: str) -> bool:
    if not text.strip():
        return False
    parsed = tomllib.loads(text)
    servers = parsed.get("mcp_servers")
    return isinstance(servers, dict) and _SERVER_NAME in servers


def _build_toml_block(host_id: str, launcher: Path | None) -> str:
    command, args, env = _resolve_launcher_command(host_id, launcher)
    args_toml = ", ".join(_toml_quote(arg) for arg in args)
    env_lines = "\n".join(f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in env.items())
    return (
        f"[mcp_servers.{_SERVER_NAME}]\n"
        f"command = {_toml_quote(command)}\n"
        f"args = [{args_toml}]\n"
        f"\n"
        f"[mcp_servers.{_SERVER_NAME}.env]\n"
        f"{env_lines}\n"
    )


def _inspect_configured(spec: HostSpec, home: Path, appdata: Path) -> tuple[bool, str | None]:
    primary = spec.config_rel(home, appdata)
    parse_error: str | None = None
    try:
        if spec.kind == "toml_codex":
            if primary.is_file() and _toml_has_guanjia(primary.read_text(encoding="utf-8-sig")):
                return True, None
        elif primary.is_file():
            allow_jsonc = spec.kind == "json_vscode" or spec.id == "trae_cn"
            doc = _read_json_obj(primary, allow_jsonc=allow_jsonc)
            servers = _json_servers_holder(doc, spec.kind, create=False)
            if servers is not None and _SERVER_NAME in servers:
                return True, None
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        parse_error = f"{type(exc).__name__}: {exc}"
    try:
        for mirror in spec.mirror_rel(home, appdata):
            if mirror.is_file():
                doc = _read_json_obj(mirror, allow_jsonc=True)
                servers = _json_servers_holder(doc, "json_mcp_servers", create=False)
                if servers is not None and _SERVER_NAME in servers:
                    return True, None
    except (OSError, ValueError) as exc:
        if parse_error is None:
            parse_error = f"{type(exc).__name__}: {exc}"
    return False, parse_error


def _is_configured(spec: HostSpec, home: Path, appdata: Path) -> bool:
    configured, _ = _inspect_configured(spec, home, appdata)
    return configured


def _write_host_config(spec: HostSpec, enabled: bool, home: Path, appdata: Path, launcher: Path | None) -> list[str]:
    touched: list[str] = []
    primary = spec.config_rel(home, appdata)
    if spec.kind == "toml_codex":
        original = primary.read_text(encoding="utf-8-sig") if primary.is_file() else ""
        before_parsed = tomllib.loads(original) if original.strip() else {}
        cleaned, removed = _strip_toml_guanjia_sections(original)
        if enabled:
            block = _build_toml_block(spec.id, launcher)
            sep = "" if not cleaned.strip() else ("\n" if cleaned.endswith("\n\n") else "\n\n" if not cleaned.endswith("\n") else "\n")
            updated = (cleaned.rstrip() + sep + block) if cleaned.strip() else block
        else:
            if not removed and not _toml_has_guanjia(original):
                return touched
            updated = cleaned
        try:
            after_parsed = tomllib.loads(updated) if updated.strip() else {}
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(
                "Codex config.toml 中 guanjia 配置段使用了内联表或点分键，无法自动合并，请手动清理后重试"
            ) from exc
        if _without_toml_guanjia(before_parsed) != _without_toml_guanjia(after_parsed):
            raise ValueError("Codex config.toml 结构包含无法安全编辑的内容，已取消写入以保护原有配置")
        has_after = isinstance(after_parsed.get("mcp_servers"), dict) and _SERVER_NAME in after_parsed["mcp_servers"]
        if enabled and not has_after:
            raise ValueError("写入后未检测到 guanjia 配置段，已取消写入")
        if not enabled and has_after:
            raise ValueError("未能完整移除 guanjia 配置段（可能为内联表格式），请手动检查 config.toml")
        _backup_file(spec.id, primary)
        _write_atomic(primary, updated)
        touched.append(str(primary))
        return touched

    # Plan & validate ALL JSON targets before writing any file.
    planned: list[tuple[Path, bytes | None, str]] = []
    if enabled or primary.is_file():
        orig_bytes = primary.read_bytes() if primary.is_file() else None
        try:
            doc = _read_json_obj(primary)
        except ValueError as exc:
            if (spec.kind == "json_vscode" or spec.id == "trae_cn") and primary.is_file():
                try:
                    _read_json_obj(primary, allow_jsonc=True)
                except ValueError:
                    pass
                else:
                    raise ValueError(
                        f"{spec.label} 配置文件包含注释或尾逗号（JSONC），为避免丢失注释请手动编辑：{primary}"
                    ) from exc
            raise
        servers = _json_servers_holder(doc, spec.kind, create=enabled)
        changed = False
        if enabled and servers is not None:
            servers[_SERVER_NAME] = _build_json_entry(spec, launcher)
            changed = True
        elif not enabled and servers is not None and _SERVER_NAME in servers:
            servers.pop(_SERVER_NAME, None)
            changed = True
        if changed:
            planned.append((primary, orig_bytes, json.dumps(doc, ensure_ascii=False, indent=2) + "\n"))

    # Mirror JSON files (e.g., Qoder CN settings.json): keep in sync on ON if it already hosts mcpServers.
    for mirror in spec.mirror_rel(home, appdata):
        if not mirror.is_file():
            continue
        orig_bytes = mirror.read_bytes()
        try:
            doc = _read_json_obj(mirror)
        except ValueError as exc:
            try:
                jsonc_doc = _read_json_obj(mirror, allow_jsonc=True)
            except ValueError:
                raise exc
            jsonc_servers = _json_servers_holder(jsonc_doc, "json_mcp_servers", create=False)
            if jsonc_servers is None or (not enabled and _SERVER_NAME not in jsonc_servers):
                continue
            raise ValueError(
                f"镜像配置文件包含注释或尾逗号（JSONC），为避免丢失注释请手动编辑：{mirror}"
            ) from exc
        servers = _json_servers_holder(doc, "json_mcp_servers", create=False)
        if servers is None:
            continue
        if enabled:
            servers[_SERVER_NAME] = _build_json_entry(spec, launcher)
        elif _SERVER_NAME in servers:
            servers.pop(_SERVER_NAME, None)
        else:
            continue
        planned.append((mirror, orig_bytes, json.dumps(doc, ensure_ascii=False, indent=2) + "\n"))

    written: list[tuple[Path, bytes | None]] = []
    try:
        for path, orig_bytes, new_text in planned:
            _backup_file(spec.id, path)
            _write_atomic(path, new_text)
            written.append((path, orig_bytes))
            touched.append(str(path))
    except Exception:
        for path, orig_bytes in reversed(written):
            try:
                if orig_bytes is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(orig_bytes)
            except OSError:
                pass
        raise
    return touched


def _host_row(spec: HostSpec, *, home: Path, appdata: Path, disabled: set[str]) -> dict:
    primary = spec.config_rel(home, appdata)
    installed = any(p.exists() for p in spec.detect_paths(home, appdata)) or bool(
        spec.detect_command and shutil.which(spec.detect_command)
    )
    configured, parse_error = _inspect_configured(spec, home, appdata)
    enabled = configured and spec.id not in disabled
    live = _prune_live(spec.id)
    active = enabled and bool(live)
    if parse_error:
        status, note = "error", f"配置文件无法解析：{parse_error}"
    elif active:
        status, note = "connected", f"已连接并在线（{len(live)} 个会话）"
    elif enabled:
        status, note = "configured", "已开启"
    elif installed:
        status, note = "disconnected", "未开启"
    else:
        status, note = "disconnected", "未检测到安装目录，开启将自动创建配置"
    return {
        "id": spec.id,
        "label": spec.label,
        "installed": installed,
        "configured": configured,
        "enabled": enabled,
        "active": active,
        "activeCount": len(live) if enabled else 0,
        "status": status,
        "parseError": parse_error,
        "configPath": str(primary),
        "note": note,
    }


def list_hosts(
    *,
    home_dir: Path | None = None,
    appdata_dir: Path | None = None,
) -> list[dict]:
    home = Path(home_dir) if home_dir is not None else Path.home()
    appdata = Path(appdata_dir) if appdata_dir is not None else _win_appdata(home)
    disabled = _disabled_set()
    rows = [_host_row(spec, home=home, appdata=appdata, disabled=disabled) for spec in _specs()]
    rows.sort(key=lambda r: (0 if r["active"] else 1 if r["enabled"] else 2 if r["installed"] else 3, r["label"]))
    return rows


def set_host_enabled(
    host_id: str,
    enabled: bool,
    *,
    home_dir: Path | None = None,
    appdata_dir: Path | None = None,
    launcher: Path | None = None,
) -> dict:
    if not isinstance(host_id, str) or host_id not in _SPECS_BY_ID:
        raise ValueError(f"未知宿主：{host_id!r}")
    if type(enabled) is not bool:
        raise ValueError("enabled 必须是布尔值")
    spec = _SPECS_BY_ID[host_id]
    home = Path(home_dir) if home_dir is not None else Path.home()
    appdata = Path(appdata_dir) if appdata_dir is not None else _win_appdata(home)
    with _TOGGLE_LOCK:
        was_disabled = host_id in _disabled_set()
        if not enabled:
            # Soft-disconnect FIRST so active MCP sessions stop exposing tools immediately.
            _set_disabled(host_id, True)
        try:
            touched = _write_host_config(spec, enabled, home, appdata, launcher)
        except Exception:
            if not enabled and not was_disabled:
                _set_disabled(host_id, False)
            raise
        if enabled:
            _set_disabled(host_id, False)
        row = _host_row(spec, home=home, appdata=appdata, disabled=_disabled_set())
        return {
            "host": row,
            "touchedFiles": touched,
            "hosts": list_hosts(home_dir=home, appdata_dir=appdata),
        }


def _config_points_to_dir(spec: HostSpec, install_dir: Path, home: Path, appdata: Path) -> bool:
    """Return True only when the host's guanjia MCP entry references a path inside install_dir."""
    root_norm = os.path.normcase(str(install_dir.resolve())).rstrip("\\/")
    candidates = (spec.config_rel(home, appdata), *spec.mirror_rel(home, appdata))
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        if spec.kind == "toml_codex":
            if not _toml_has_guanjia(raw):
                continue
            try:
                entry = (tomllib.loads(raw).get("mcp_servers") or {}).get(_SERVER_NAME)
            except tomllib.TOMLDecodeError:
                continue
        else:
            try:
                doc = _read_json_obj(path, allow_jsonc=True)
            except ValueError:
                continue
            holder = _json_servers_holder(doc, spec.kind if path == candidates[0] else "json_mcp_servers", create=False)
            entry = holder.get(_SERVER_NAME) if isinstance(holder, dict) else None
        if not isinstance(entry, dict):
            continue
        parts = [entry.get("command")]
        if isinstance(entry.get("args"), list):
            parts.extend(entry["args"])
        for item in parts:
            if not isinstance(item, str) or not item.strip():
                continue
            norm = os.path.normcase(os.path.normpath(item.strip()))
            if norm == root_norm or norm.startswith(root_norm + os.sep):
                return True
    return False


def uninstall_cleanup_for_install(
    install_dir: Path,
    *,
    home_dir: Path | None = None,
    appdata_dir: Path | None = None,
) -> dict:
    """Safely remove guanjia MCP entries that point inside install_dir, leaving external installs untouched."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    appdata = Path(appdata_dir) if appdata_dir is not None else _win_appdata(home)
    cleaned: list[str] = []
    skipped: list[str] = []
    errors: dict[str, str] = {}
    for spec in _specs():
        if not _config_points_to_dir(spec, install_dir, home, appdata):
            skipped.append(spec.id)
            continue
        try:
            set_host_enabled(spec.id, False, home_dir=home, appdata_dir=appdata)
            cleaned.append(spec.id)
        except Exception as exc:
            errors[spec.id] = f"{type(exc).__name__}: {exc}"
    return {"cleaned": cleaned, "skipped": skipped, "errors": errors}
