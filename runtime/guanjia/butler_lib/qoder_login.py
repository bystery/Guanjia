"""Host-owned official Qoder login jobs and account profile references."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

AUTH_OVERRIDES = (
    "QODERCN_PERSONAL_ACCESS_TOKEN", "QODER_PERSONAL_ACCESS_TOKEN",
    "QODER_SDK_AUTH_PAYLOAD_FILE", "QODER_AGENT_SDK_ENTRYPOINT",
)

# 站点/环境覆写变量：宿主环境一旦携带就会劫持隔离子进程的 CLI 站点与环境选择，
# 一律显式剥离。依据国际版 qoder-worker-runtime.obf.mjs 对
# process.env 的直读证据：
#   QODERCLI_SITE    — 启动期站点选择（"cn"===env.QODERCLI_SITE?"cn":"global"，
#                      命中 cn 时按 QODERCN_CONFIG_DIR_NAME 解析配置目录）；
#   QODER_ENV        — 环境选择（daily/test/prod，n2() 直读，决定端点走向）；
#   QODER_SITES_ROOT — 站点资源根覆写（宿主非法值直接抛 SITES_ROOT_INVALID）。
SITE_OVERRIDES = ("QODERCLI_SITE", "QODER_ENV", "QODER_SITES_ROOT")


def _host_env() -> dict:
    return {key: value for key, value in os.environ.items()
            if key.upper() not in AUTH_OVERRIDES and key.upper() not in SITE_OVERRIDES}


def profile_env(directory: Path, product: str | None = None) -> dict:
    env = _host_env()
    env.update(QODERCN_CONFIG_DIR=str(directory), QODER_CONFIG_DIR=str(directory))
    if product == "qoder" and directory is not None:
        # 国际版 CLI 在 QODER_CONFIG_DIR 缺失的分支会回退 os.homedir()
        # 解析 ~/.qoder；Windows 上 Node os.homedir() 优先读 USERPROFILE，两侧同时注入。
        env["HOME"] = str(directory)
        env["USERPROFILE"] = str(directory)
    return env


def metadata_env(directory: Path | None = None, product: str | None = None) -> dict:
    base = profile_env(directory, product) if directory else _host_env()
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


def accept_url(url, product: str = "qoder_cn") -> bool:
    """登录回调 URL 校验：dashboard 域按产品区分（intl Qoder = qoder.com），
    授权端点路径 /device/selectAccounts 一致。缺省 qoder.cn 兼容既有调用。"""
    netloc = {"qoder": "qoder.com"}.get(product, "qoder.cn")
    return url.netloc == netloc and url.path == "/device/selectAccounts"
