"""Host-owned official Qoder login jobs and account profile references."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

AUTH_OVERRIDES = (
    "QODERCN_PERSONAL_ACCESS_TOKEN", "QODER_PERSONAL_ACCESS_TOKEN",
    "QODER_SDK_AUTH_PAYLOAD_FILE", "QODER_AGENT_SDK_ENTRYPOINT",
)


def profile_env(directory: Path) -> dict:
    env = {key: value for key, value in os.environ.items() if key.upper() not in AUTH_OVERRIDES}
    return {**env, "QODERCN_CONFIG_DIR": str(directory), "QODER_CONFIG_DIR": str(directory)}


def metadata_env(directory: Path | None = None) -> dict:
    base = profile_env(directory) if directory else os.environ
    inherited_host = {
        "ELECTRON_RUN_AS_NODE", "NODE_PATH", "QODER_NODE_RUNTIME", "QODER_PLUGIN_ROOT",
        "QODER_PLUGIN_DATA", "QODER_PRODUCT_ID", "QODER_AGENT_SDK_DAEMON",
        "QODER_AGENT_SDK_ENTRYPOINT", "QODER_SDK_AUTH_PAYLOAD_FILE",
    }
    return {key: value for key, value in base.items() if key.upper() not in inherited_host}


def has_profile(directory: Path) -> bool:
    credential = directory / ".auth" / "user"
    return credential.is_file() and not credential.is_symlink() and credential.stat().st_size > 0


def identity_digest(identity: str) -> str:
    return hashlib.sha256(identity.strip().encode("utf-8")).hexdigest()


_IDENTITY_KEYS = ("uid", "user_id", "id", "username", "name")


def identity_values(identity) -> list[str]:
    """身份标识候选：CLI status 取稳定 uid 优先，兼容字符串与桌面快照 user.id 来源。"""
    if isinstance(identity, str):
        return [identity.strip()] if identity.strip() else []
    if not isinstance(identity, dict):
        return []
    values: list[str] = []
    for key in _IDENTITY_KEYS:
        value = identity.get(key)
        if isinstance(value, str) and value.strip() and value.strip() not in values:
            values.append(value.strip())
        elif isinstance(value, int) and str(value) not in values:
            values.append(str(value))
    user = identity.get("user")
    if isinstance(user, dict):
        value = user.get("id")
        if isinstance(value, (str, int)) and str(value).strip() and str(value).strip() not in values:
            values.append(str(value).strip())
    return values


def identity_digest_matches(expected, identity) -> bool:
    """按来源兼容比对：CLI 网页登录用稳定 uid/username，桌面快照用 user.id。"""
    if not isinstance(expected, str) or not expected:
        return False
    return any(identity_digest(value) == expected for value in identity_values(identity))


def accept_url(url) -> bool:
    return url.netloc == "qoder.cn" and url.path == "/device/selectAccounts"
