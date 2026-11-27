"""执行者授权（全局唯一）与按会话的 run 归属/账号偏好，供 MCP 服务与 runner 共用。"""
import hashlib
import json

from .runtime_config import data_dir, host_id
from .storage import file_lock, write_json

# 用户决策（0.7.6）：执行者授权不绑定会话，全局只存一份；GLOBAL_SCOPE 仅作
# 存储文件名/诊断回显，不再参与任何准入判定。
GLOBAL_SCOPE = "global"


def _path(scope: str):
    """按会话文件路径：只剩账号偏好与 run 归属用途，授权不走这里。"""
    return data_dir() / "session-access" / (hashlib.sha256(scope.encode()).hexdigest() + ".json")


def _global_path():
    return data_dir() / "session-access" / (GLOBAL_SCOPE + ".json")


def _read(scope: str) -> dict:
    try:
        data = json.loads(_path(scope).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("会话账号偏好无效")
    return data


def read_allowed() -> list[str] | None:
    """全局执行者授权清单；文件缺失 = None = 默认全部允许（勾选是可选收窄，不是门）。"""
    try:
        data = json.loads(_global_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or not isinstance(allowed := data.get("allowed"), list) \
            or any(not isinstance(item, str) for item in allowed):
        raise ValueError("执行者授权清单无效")
    return allowed


def update_allowed(allowed: list[str]) -> list[str]:
    path = _global_path()
    with file_lock(path.with_suffix(".lock")):
        allowed = sorted(set(allowed))
        write_json(path, {"allowed": allowed})
    return allowed


def denial(backend: str) -> str | None:
    # 保存过清单 → 按清单收窄；从未保存 → 全部允许。旧会话文件里的 "allowed"
    # 键不再被读取（残留授权的污染源自然失效），文件仍存账号偏好。
    allowed = read_allowed()
    return "E_SESSION_EXECUTOR_NOT_ALLOWED" if allowed is not None and backend not in allowed else None


def account_policy(scope: str | None, backend: str) -> dict:
    if scope is None:
        return {}
    policies = _read(scope).get("accounts", {})
    if not isinstance(policies, dict) or not isinstance(row := policies.get(backend, {}), dict):
        raise ValueError("会话账号偏好无效")
    if (set(row) - {"preferredAccount", "autoRotate"}
            or ("autoRotate" in row and type(row["autoRotate"]) is not bool)
            or (row.get("preferredAccount") is not None and not isinstance(row["preferredAccount"], str))):
        raise ValueError("会话账号偏好无效")
    return row


def update_account_policy(scope: str, backend: str, changes: dict | None) -> None:
    path = _path(scope)
    with file_lock(path.with_suffix(".lock")):
        data = _read(scope)
        policies = data.setdefault("accounts", {})
        if changes is None:
            policies.pop(backend, None)
        else:
            policies[backend] = {**policies.get(backend, {}), **changes}
        write_json(path, data)


def recorded_scope(record: dict) -> str | None:
    """Read current scope or the owner field written by older managed orders."""
    owner = record.get("ownerSessionId")
    scope = record.get("sessionScope")
    if owner is not None and (not isinstance(owner, str) or not owner.strip() or len(owner) > 200):
        raise ValueError("无效的任务归属")
    owner_scope = "owner:" + owner if owner is not None else None
    if scope is None:
        return owner_scope
    if (not isinstance(scope, str) or not scope.startswith(("owner:", "connection:"))
            or not scope.partition(":")[2].strip() or (owner_scope and scope != owner_scope)):
        raise ValueError("无效的任务归属")
    return scope


def owns(record: dict, scope: str | None) -> bool:
    try:
        saved = recorded_scope(record)
    except ValueError:
        return False
    if saved is None and host_id() != "standalone":
        return False
    return saved == scope
