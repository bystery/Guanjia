"""Host identity and storage resolved from the plugin launcher."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


_CLIENT_NAMES = {
    "qoder cn": "qoder_cn",
    "qoderwork cn": "qoderwork_cn",
    "workbuddy": "workbuddy",
    "workbuddy ai": "workbuddy_ai",
    "antigravity": "antigravity",
    "zcode": "zcode",
}
_reported_host: str | None = None


def observe_client(info) -> None:
    global _reported_host
    name = info.get("name") if isinstance(info, dict) else None
    key = " ".join(name.casefold().replace("-", " ").replace("_", " ").split()) if isinstance(name, str) else ""
    _reported_host = _CLIENT_NAMES.get(key)


def host_identity() -> dict:
    configured = os.environ.get("GUANJIA_HOST", "").strip()
    if configured:
        return {"host": configured, "hostSource": "launcher"}
    if os.environ.get("ZCODE_PLUGIN_ROOT", "").strip():
        return {"host": "zcode", "hostSource": "legacy_launcher"}
    if _reported_host:
        return {"host": _reported_host, "hostSource": "mcp_client"}
    return {"host": "standalone", "hostSource": "unknown"}


def host_id() -> str:
    return host_identity()["host"]


def data_dir() -> Path:
    """单一数据根：hook 与 MCP 必须读同一处，否则宿主上下文/回执会分裂成两份。

    优先级 GUANJIA_DATA_DIR > GUANJIA_QODER_DATA_DIR > ~/.qoder-cn/guanjia。
    不再参考 ZCODE_PLUGIN_DATA：它指向宿主插件数据目录，取值后落到 .zcode/...
    父目录，与已装 Qoder 的 ~/.qoder-cn/guanjia 不是同一棵树。既有 runs 原地保留，
    不迁移、不删除。"""
    for key in ("GUANJIA_DATA_DIR", "GUANJIA_QODER_DATA_DIR"):
        configured = os.environ.get(key, "").strip()
        if configured:
            return Path(configured).expanduser().resolve()
    return Path.home() / ".qoder-cn" / "guanjia"


# 开箱自动填充：宿主经 UserPromptSubmit hook 明确提供的授权工作区/会话身份。
# hook 已读到 session_id+cwd，这里把它落盘成 MCP 服务可回读的宿主上下文
# （复用 data_dir+storage.write_json，不新造来源）。自动填充只消费宿主明确给出的值，绝不猜测。
# 落盘结构是按主会话隔离的映射：全局单记录会被后到的会话覆盖，
# 导致先前的会话自动填充时错用别人的 cwd/ownerSessionId。
HOST_CONTEXT_FILENAME = "host-context.json"
HOST_CONTEXT_SCHEMA = "butler-host-context/2"
HOST_CONTEXT_MAX_SESSIONS = 8  # LRU 上限（超限淘汰最久未写入的会话记录）
HOST_CONTEXT_FRESH_SECONDS = 300.0  # 判定"本轮仍在写"的新鲜窗；窗内多个会话 = 并发主对话


def _valid_owner(owner) -> bool:
    return (isinstance(owner, str) and 1 <= len(owner) <= 200
            and all(ch.isalnum() or ch in "-_:" for ch in owner))


def _norm_path(value) -> str:
    try:
        return os.path.normcase(os.path.normpath(str(value)))
    except (TypeError, ValueError):
        return ""


def _updated_at(value) -> float:
    try:
        return float((value or {}).get("updatedAt") or 0)
    except (TypeError, ValueError):
        return 0.0


def _clean_session_record(value) -> dict | None:
    """单条会话记录清洗：cwd 缺失/非法 → 不带 cwd 的空记录；非 dict → None。"""
    if not isinstance(value, dict):
        return None
    cwd = value.get("cwd")
    if isinstance(cwd, str) and cwd.strip() and Path(cwd).is_absolute():
        return {"cwd": cwd}
    return {}


def _migrate_host_context(data: dict) -> dict:
    """旧版单记录 {ownerSessionId, cwd} → v2 会话映射（只迁移内存态；写盘时
    统一落 v2 结构）。已是 v2 → 原样返回。"""
    sessions = data.get("sessions")
    if isinstance(sessions, dict):
        return data
    if _valid_owner(data.get("ownerSessionId")):
        rec = _clean_session_record(data) or {}
        return {"sessions": {data["ownerSessionId"]: rec}}
    return {"sessions": {}}


def host_context(owner_session_id=None, cwd_hint=None) -> dict:
    """回读宿主上下文（按主会话隔离，多会话互不串用）。

    - owner_session_id 给定 → 只返回该会话自己的记录；查不到 → {}（绝不
      回退到其他会话的记录，避免跨会话污染）；
    - 否则（MCP 服务无自身份时的兜底）：先按 cwd_hint 归一化匹配，有匹配就
      只在匹配集内选；候选恰好 1 个 → 直接返回；候选里 updatedAt 在
      HOST_CONTEXT_FRESH_SECONDS 内的算"新鲜"，恰好 1 个新鲜 → 返回它；
      多个新鲜（或无新鲜但多候选）→ 返回 {"ambiguous": True, "candidateCount": n}
      且**不带 ownerSessionId**——并发主对话时绝不猜 owner，否则就是串会话；
      所有候选同 cwd 时仍带该 cwd（目录可安全复用）。
    - 缺失/损坏/非法 → {}（调用方据此不填充、不猜测）。"""
    try:
        data = json.loads((data_dir() / HOST_CONTEXT_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    sessions = _migrate_host_context(data).get("sessions") or {}
    if owner_session_id is not None:
        if not _valid_owner(owner_session_id):
            return {}
        rec = _clean_session_record(sessions.get(owner_session_id))
        return {"ownerSessionId": owner_session_id, **rec} if rec is not None else {}
    entries = []
    for sid, value in sessions.items():
        rec = _clean_session_record(value)
        if rec is None:
            continue
        entries.append((sid, rec, _updated_at(value)))
    if not entries:
        return {}
    if cwd_hint:
        hint = _norm_path(cwd_hint)
        if hint:
            matches = [item for item in entries
                       if isinstance(item[1].get("cwd"), str)
                       and _norm_path(item[1]["cwd"]) == hint]
            if matches:
                entries = matches
    if len(entries) == 1:
        sid, rec, _ = entries[0]
        return {"ownerSessionId": sid, **rec}
    now = time.time()
    fresh = [item for item in entries
             if item[2] and now - item[2] <= HOST_CONTEXT_FRESH_SECONDS]
    if len(fresh) == 1:
        sid, rec, _ = fresh[0]
        return {"ownerSessionId": sid, **rec}
    answer = {"ambiguous": True, "candidateCount": len(entries), "freshCount": len(fresh)}
    cwds = {item[1]["cwd"] for item in entries if isinstance(item[1].get("cwd"), str)}
    if len(cwds) == 1:
        answer["cwd"] = cwds.pop()
    return answer


def save_host_context(owner_session_id, cwd) -> None:
    """hook 侧按会话原子落盘宿主上下文（同会话重复触发只更新自身记录，不产生重复条目）。
    v2 结构 {"schema","sessions":{owner:{cwd,updatedAt}}}，LRU 上限
    HOST_CONTEXT_MAX_SESSIONS；非法输入静默忽略；旧文件读时自动迁移。
    多会话 hook 并发触发时 read-modify-write 必须
    持锁（与 session_access.update_allowed 同款 file_lock），否则后写覆盖先写、
    会话记录成片丢失——多项目×多会话并发是常态。"""
    from .storage import file_lock, write_json
    if not _valid_owner(owner_session_id):
        return
    path = data_dir() / HOST_CONTEXT_FILENAME
    try:
        with file_lock(path.with_suffix(".lock")):
            data: dict = {"sessions": {}}
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = _migrate_host_context(raw)
            except (OSError, ValueError):
                pass
            sessions = {sid: v for sid, v in (data.get("sessions") or {}).items()
                        if _clean_session_record(v) is not None and sid != owner_session_id}
            record: dict = {"updatedAt": time.time()}
            if isinstance(cwd, str) and cwd.strip() and Path(cwd).is_absolute():
                record["cwd"] = str(Path(cwd))
            sessions = {owner_session_id: record, **sessions}  # 写前置顶（LRU 新鲜序）
            if len(sessions) > HOST_CONTEXT_MAX_SESSIONS:
                sessions = dict(sorted(sessions.items(), key=lambda item: _updated_at(item[1]),
                                       reverse=True)[:HOST_CONTEXT_MAX_SESSIONS])
            write_json(path, {"schema": HOST_CONTEXT_SCHEMA, "sessions": sessions})
    except (OSError, ValueError) as exc:
        if sys.stderr is not None:
            print("guanjia: save_host_context failed: %s" % exc, file=sys.stderr)
        return
