"""ZCode credential storage and one-time legacy migration."""
from __future__ import annotations

import base64
import binascii
import ctypes
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

ZCODE_SECRET_FILE = ".credential-secret"
ZCODE_SECRET_ENV = "ZCODE_CREDENTIAL_SECRET"
ZCODE_KEYRING_SERVICE = "ZCode Credential Encryption"


def profile_file(home: Path, name: str) -> Path:
    return home / ".zcode" / "v2" / name


def _secret_file(home: Path) -> Path:
    return profile_file(home, ZCODE_SECRET_FILE)


def ensure_credential_secret(home: Path) -> str:
    """每个隔离账号独享 >=32 字节随机 secret（0o600），enc:v1: 凭据统一用它。"""
    path = _secret_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except OSError:
        existing = ""
    if len(existing) >= 32 and re.fullmatch(r"[A-Za-z0-9]+", existing):
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return existing
    value = secrets.token_hex(32)
    temporary = path.with_name(path.name + ".tmp." + str(os.getpid()))
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(value + "\n")
    os.replace(temporary, path)
    return value


def credential_secret_env(home: Path) -> dict:
    return {ZCODE_SECRET_ENV: ensure_credential_secret(home)}


def _cred_read(target: str) -> tuple[bytes, str] | None:
    """Windows CredReadW 读通用凭据；返回 (CredentialBlob, UserName)。"""
    if os.name != "nt":
        return None

    class _Credential(ctypes.Structure):
        _fields_ = [
            ("Flags", ctypes.c_ulong),
            ("Type", ctypes.c_ulong),
            ("TargetName", ctypes.c_wchar_p),
            ("Comment", ctypes.c_wchar_p),
            ("LastWritten", ctypes.c_ulong * 2),
            ("CredentialBlobSize", ctypes.c_ulong),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
            ("Persist", ctypes.c_ulong),
            ("AttributeCount", ctypes.c_ulong),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", ctypes.c_wchar_p),
            ("UserName", ctypes.c_wchar_p),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.CredReadW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
                                   ctypes.POINTER(ctypes.POINTER(_Credential))]
    advapi32.CredReadW.restype = ctypes.c_int
    advapi32.CredFree.argtypes = [ctypes.POINTER(_Credential)]
    pointer = ctypes.POINTER(_Credential)()
    if not advapi32.CredReadW(target, 1, 0, ctypes.byref(pointer)):
        return None
    try:
        credential = pointer.contents
        blob = ctypes.string_at(credential.CredentialBlob, credential.CredentialBlobSize)
        return blob, credential.UserName or ""
    finally:
        advapi32.CredFree(pointer)


def legacy_credential_key(credentials_path: Path) -> bytes | None:
    """取 ZCode 4.0.0 旧 OS keyring 的 32 字节 AES 密钥（账号=凭据路径 sha256 十六进制）。"""
    expected = hashlib.sha256(str(Path(credentials_path).resolve()).encode("utf-8")).hexdigest()
    for target in (expected + "." + ZCODE_KEYRING_SERVICE,
                   ZCODE_KEYRING_SERVICE + ":" + expected, ZCODE_KEYRING_SERVICE):
        record = _cred_read(target)
        if record is None:
            continue
        blob, account = record
        if account and account.casefold() not in (expected.casefold(), ""):
            continue
      # keyring _blob 在 Windows 上是 UTF-16LE 的 base64url 文本；先还原再解码。
        raw = blob.decode("utf-16-le", "replace").strip().encode("utf-8") if b"\x00" in blob else blob
        try:
            key = base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4))
        except (ValueError, binascii.Error):
            continue
        if len(key) == 32:
            return key
    return None


def decode_os_credential(value: str, os_key: bytes) -> str | None:
    """解 enc:v2:os:[<sha256(key)[:24]>:]<iv>.<tag>.<ciphertext>（AES-256-GCM）。
    旧 OS keyring 格式带密钥指纹前缀（hex，冒号分隔）；纯 iv.tag.ct 亦兼容。失败返回 None。"""
    prefix = "enc:v2:os:"
    if not isinstance(value, str) or not value.startswith(prefix) or len(os_key) != 32:
        return None
    body = value[len(prefix):]
    keyid, sep, payload = body.partition(":")
    if sep:
        if keyid != hashlib.sha256(os_key).hexdigest()[:24]:
            return None
        body = payload
    parts = body.split(".")
    if len(parts) != 3 or any(not re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in parts):
        return None
    try:
        iv, tag, ciphertext = (base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)) for part in parts)
    except (ValueError, binascii.Error):
        return None
    if len(iv) != 12 or len(tag) != 16:
        return None
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        return AESGCM(os_key).decrypt(iv, ciphertext + tag, None).decode("utf-8")
    except (InvalidTag, ValueError, UnicodeDecodeError):
        return None


def encode_isolated_credential(value: str, secret: str) -> str:
    """与 bridges/zcode_credentials.mjs:encodeCredential 同构：sha256(secret)+aes-256-gcm。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    iv = secrets.token_bytes(12)
    key = hashlib.sha256(secret.encode("utf-8")).digest()
    sealed = AESGCM(key).encrypt(iv, value.encode("utf-8"), None)
    return "enc:v1:" + ".".join(
        base64.urlsafe_b64encode(part).rstrip(b"=").decode("ascii")
        for part in (iv, sealed[-16:], sealed[:-16])
    )


def migrate_legacy_credential_store(legacy_dir: Path, isolated_home: Path,
                                    *, os_key: bytes | None = None) -> dict:
    """一次性迁移能力：enc:v2:os: 解密后用隔离 secret 重加密为 enc:v1:。
    主控迁移脚本调用；运行时绝不调用，也不写本机旧档。"""
    source = Path(legacy_dir) / "credentials.json"
    store = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(store, dict):
        raise ValueError("旧版 ZCode 凭据格式无效")
    key = os_key if os_key is not None else legacy_credential_key(source)
    if key is None:
        raise ValueError("无法读取旧版 ZCode OS 凭据密钥")
    secret = ensure_credential_secret(isolated_home)
    target = profile_file(isolated_home, "credentials.json")
    migrated = {}
    for name, value in store.items():
        if not isinstance(value, str):
            raise ValueError(f"旧版凭据 {name} 格式无效")
        if value.startswith("enc:v2:os:"):
            plain = decode_os_credential(value, key)
            if plain is None:
                raise ValueError(f"旧版凭据 {name} 解密失败")
            migrated[name] = encode_isolated_credential(plain, secret)
        else:
            migrated[name] = value
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(migrated, handle, ensure_ascii=False)
    os.chmod(target, 0o600)
    return {"credentials": str(target), "count": len(migrated)}
