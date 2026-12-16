"""Read-only scan of this machine's official CLI logins, imported into Guanjia.

Every reader takes credentials only from the official client's default locations and
writes only into ``data_dir()/native-accounts/<backend>/<profile>`` plus ``account_pools``.
Credentials never appear in results, logs or exceptions: a result carries the account
reference, a display identity and provenance only.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import uuid
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

from . import accounts, db, fs_safety, queue_store
from .account_login import profile_directory
from .driver_exec import BRIDGES_DIR, NODE, hidden_console_kwargs
from .secrets import redact
from .codex_login import identity_fields as codex_identity_fields
from .runtime_config import data_dir
from .storage import file_lock, write_json
from .workbuddy_credentials import claims as workbuddy_claims, identity as workbuddy_identity
from .zcode_credentials import ZCODE_SECRET_ENV, ZCODE_SECRET_FILE, ensure_credential_secret, profile_file

CLI_BACKENDS = ("codex", "antigravity", "qoder", "qoder_cn", "qoderwork_cn",
                "workbuddy", "workbuddy_ai", "zcode", "miaoshou")

IMPORTED = "imported"
UPDATED = "updated"
ALREADY_CONNECTED = "already_connected"
NOT_FOUND = "not_found"
ERROR = "error"

# Modes reported to the caller.
#   copied: an independent copy of the source credential.
#   copied_external_refresh_only: an access-token snapshot with no refresh token; Guanjia must not
#     refresh it over HTTP, and the user must re-import or log in again after it expires.
#   rekeyed: decrypted with the machine key and sealed again under the profile's own secret.
MODE_COPIED = "copied"
MODE_EXTERNAL = "copied_external_refresh_only"
MODE_REKEYED = "rekeyed"

# Error codes, reported as ``"<code>: <detail>"`` in ``reason`` for status="error".
E_CORRUPT = "credential_corrupt"
E_UNREADABLE = "credential_unreadable"
E_INVALID = "credential_invalid"
E_CODEC = "codec_unavailable"
E_KEYSTORE = "keystore_unavailable"
E_BACKEND_MISSING = "backend_unavailable"

_ZCODE_KEYRING_SERVICE = "ZCode Credential Encryption"
_ZCODE_V2_PREFIX = "enc:v2:"
# The keyring stores a 32-byte key as 43 base64url characters.
_BASE64URL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
_ANTIGRAVITY_SOURCE = Path(".gemini/jetski-standalone-oauth-token")
_ANTIGRAVITY_TOKEN = Path(".gemini/antigravity-cli/antigravity-oauth-token")
_QODER_HOME = {"qoder": ".qoder", "qoder_cn": ".qoder-cn", "qoderwork_cn": ".qoderwork"}
# One CLI data dir (~/.codebuddy) serves both WorkBuddy products. A login belongs to a product
# when its token issuer sits on that product's site, as declared by workbuddy_login._service.
_WORKBUDDY_SITE = {"workbuddy": "www.workbuddy.cn", "workbuddy_ai": "www.workbuddy.ai"}


class ImportFailure(ValueError):
    """A backend's local credential could not be read or validated."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class _NotFound(Exception):
    """The official client has no stored login on this machine."""


def _result(backend: str, status: str, **fields) -> dict:
    return {"backend": backend, "status": status, "account": None, "identityName": None,
            "sourcePath": None, "mode": None, "reason": None, **fields}


def _home(home_dir: Path | None, env: dict[str, str] | None) -> Path:
    if home_dir is not None:
        return Path(home_dir)
    configured = (env or os.environ).get("USERPROFILE", "").strip()
    return Path(configured).expanduser() if configured else Path.home()


def _read_json(path: Path) -> dict:
    """Read a JSON object. A missing, unreadable or malformed file is an import failure."""
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ImportFailure(E_UNREADABLE, f"无法读取登录凭证 {path.name}：{type(exc).__name__}") from exc
    except ValueError as exc:
        raise ImportFailure(E_CORRUPT, f"登录凭证 {path.name} 不是合法 JSON") from exc
    if not isinstance(value, dict):
        raise ImportFailure(E_CORRUPT, f"登录凭证 {path.name} 必须是 JSON 对象")
    return value


def _jwt_claims(token: str) -> dict:
    """Decode a JWT payload to read the identity; it is never treated as proof of validity."""
    try:
        payload = token.split(".")[1]
        value = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, IndexError, TypeError) as exc:
        raise ImportFailure(E_INVALID, "登录令牌格式无效") from exc
    if not isinstance(value, dict):
        raise ImportFailure(E_INVALID, "登录令牌载荷必须是 JSON 对象")
    return value


# --- codex -------------------------------------------------------------------

def _import_codex(home: Path, env: dict[str, str] | None, directory: Path) -> dict:
    """~/.codex/auth.json: ChatGPT login whose id_token carries the account email."""
    source = home / ".codex" / "auth.json"
    if not source.is_file():
        raise _NotFound
    auth = _read_json(source)
    tokens = auth.get("tokens")
    id_token = tokens.get("id_token") if isinstance(tokens, dict) else None
    if (auth.get("auth_mode") != "chatgpt" or not isinstance(id_token, str) or not id_token
            or not all(isinstance(tokens.get(key), str) and tokens[key] for key in ("access_token", "refresh_token"))):
        raise ImportFailure(E_INVALID, "Codex auth.json 不是已登录的 ChatGPT 凭证（auth_mode 非 chatgpt 或缺少令牌）")
    email = _jwt_claims(id_token).get("email")
    if not isinstance(email, str) or not email.strip():
        raise ImportFailure(E_INVALID, "Codex 登录身份缺少邮箱，无法建立账号绑定")
    shutil.copy2(source, directory / "auth.json")
    return {"source": str(source), "mode": MODE_COPIED, **codex_identity_fields(email)}


# --- antigravity -------------------------------------------------------------

def _import_antigravity(home: Path, env: dict[str, str] | None, directory: Path) -> dict:
    """~/.gemini/jetski-standalone-oauth-token: the desktop client's consumer OAuth record."""
    from . import antigravity_profile

    source = home / _ANTIGRAVITY_SOURCE
    if not source.is_file():
        raise _NotFound
    record = _read_json(source)
    digest = antigravity_profile.identity(record)
    if not digest:
        raise ImportFailure(E_INVALID, "Antigravity 登录凭证不是 consumer 登录或缺少 access/refresh token")
    target = directory / _ANTIGRAVITY_TOKEN
    write_json(target, record)
    target.chmod(0o600)
    antigravity_profile._enable_file_store(directory)
    return {"source": str(source), "mode": MODE_COPIED, "identityDigest": digest,
            "identityName": record["id_token_email"].strip()}


# --- qoder family ------------------------------------------------------------

def _qoder_codec(product: str) -> tuple[str | None, str | None]:
    """Resolve the installed product's credential codec: (embedded runtime, standalone WASM)."""
    from . import backend_qoder

    setting = {"qoder": backend_qoder.Q_RUNTIME, "qoder_cn": backend_qoder.QCN_RUNTIME,
               "qoderwork_cn": backend_qoder.QW_CLI}[product]
    try:
        executable = Path(setting.require())
    except OSError as exc:
        raise ImportFailure(E_BACKEND_MISSING, "未找到已安装的 Qoder CLI 运行时，无法校验本机凭证") from exc
    # QoderWork CN loads a standalone WASM codec beside the CLI; the other two embed it in the runtime.
    if product == "qoderwork_cn":
        # .../resources/bin/qoderclicn.exe -> .../resources/qoder-auth-wasm/qoder_auth_wasm_bg.wasm
        return None, str(executable.parents[1] / "qoder-auth-wasm" / "qoder_auth_wasm_bg.wasm")
    return str(executable), None


def _qoder_decrypt(config_dir: Path, runtime: str | None, wasm: str | None) -> dict | None:
    """Run the official CLI's own credential codec; the plaintext stays inside the Node process."""
    from . import qoder_login

    script = (
        "import { nativeAuth } from " + json.dumps((BRIDGES_DIR / "qoder_native_auth.mjs").as_uri()) + ";\n"
        "const [directory, runtime, wasm] = process.argv.slice(1);\n"
        "let auth = null;\n"
        "try { auth = nativeAuth(directory, runtime || undefined, wasm || undefined); }\n"
        "catch (error) { process.stderr.write(String(error.code || 'E_QODER_CREDENTIAL_CODEC')); process.exit(3); }\n"
        "// Only a shape summary and the identity leave this process, never a token.\n"
        "const pick = ['uid', 'user_id', 'id', 'username', 'name'];\n"
        "const out = auth && {\n"
        "  logged_in: Boolean(auth.security_oauth_token || auth.access_token),\n"
        "  has_refresh: typeof auth.refresh_token === 'string' && auth.refresh_token.length > 0,\n"
        "  identity: Object.fromEntries(pick.filter(k => ['string', 'number'].includes(typeof auth[k])\n"
        "    && String(auth[k]).trim()).map(k => [k, String(auth[k])])),\n"
        "  nested_user_id: auth.user && ['string', 'number'].includes(typeof auth.user.id) ? String(auth.user.id) : null,\n"
        "  display: typeof auth.name === 'string' && auth.name.trim() ? auth.name : null,\n"
        "};\n"
        "process.stdout.write(JSON.stringify(out === undefined ? null : out));\n"
    )
    argv = [NODE.require(), "--input-type=module", "-e", script, str(config_dir), runtime or "", wasm or ""]
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                              errors="replace", timeout=60, check=False, **hidden_console_kwargs())
    except FileNotFoundError as exc:
        raise ImportFailure(E_CODEC, "未找到 Node.js，无法运行 Qoder 凭据编解码器") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ImportFailure(E_CODEC, f"Qoder 凭据编解码器无法运行：{type(exc).__name__}") from exc
    if proc.returncode != 0:
        raise ImportFailure(E_CODEC, f"Qoder 凭据编解码器运行失败：{redact(proc.stderr)[-300:] or 'exit ' + str(proc.returncode)}")
    try:
        summary = json.loads(proc.stdout)
    except ValueError as exc:
        raise ImportFailure(E_CODEC, "Qoder 凭据编解码器返回了无法解析的结果") from exc
    if summary is None:
        raise ImportFailure(E_CORRUPT, "Qoder 本机凭据为空或无法通过官方编解码器解密")
    if not isinstance(summary, dict):
        raise ImportFailure(E_CODEC, "Qoder 凭据编解码器返回了未知结构")
    return summary


def _import_qoder(product: str, home: Path, env: dict[str, str] | None, directory: Path) -> dict:
    """~/.qoder*/.auth/{user,machine_id}: the CLI's file credential, sealed with machine_id."""
    source = home / _QODER_HOME[product] / ".auth"
    user, machine = source / "user", source / "machine_id"
    if not user.is_file() and not machine.is_file():
        raise _NotFound
    if not (user.is_file() and machine.is_file()):
        raise ImportFailure(E_INVALID, "Qoder 登录凭证不完整（.auth 下需同时有 user 与 machine_id）")
    runtime, wasm = _qoder_codec(product)
    summary = _qoder_decrypt(source, runtime, wasm)
    if summary is None:
        raise ImportFailure(E_INVALID, "Qoder 本机凭证不含可用的登录态或账号标识")
    from . import qoder_login

    identity = {**summary["identity"], "user": {"id": summary["nested_user_id"]}}
    values = qoder_login.identity_values(identity)
    if not summary["logged_in"] or not values:
        raise ImportFailure(E_INVALID, "Qoder 本机凭证不含可用的登录态或账号标识")
    stable = values[0]
    display = summary["display"] or stable
    (directory / ".auth").mkdir(parents=True)
    shutil.copy2(user, directory / ".auth" / "user")
    shutil.copy2(machine, directory / ".auth" / "machine_id")
    return {"source": str(source), "mode": MODE_COPIED, "uid": stable,
            "identityDigest": qoder_login.identity_digest(stable), "identityName": display}


# --- workbuddy (CN and AI share one CLI data dir) ----------------------------

def _import_workbuddy(product: str, home: Path, env: dict[str, str] | None, directory: Path) -> dict:
    """~/.codebuddy/settings.json -> env.CODEBUDDY_AUTH_TOKEN: the CLI's global login."""
    from . import backend_workbuddy

    source = home / ".codebuddy" / "settings.json"
    if not source.is_file():
        raise _NotFound
    settings = _read_json(source)
    env_block = settings.get("env")
    token = env_block.get("CODEBUDDY_AUTH_TOKEN") if isinstance(env_block, dict) else None
    domain = _WORKBUDDY_SITE[product]
    if token is None or token == "":
        raise _NotFound
    if not isinstance(token, str):
        raise ImportFailure(E_INVALID, "WorkBuddy 登录令牌类型无效")
    if not token.isascii() or any(char.isspace() for char in token):
        raise ImportFailure(E_INVALID, "WorkBuddy 登录令牌含非法字符")
    # One data dir serves both products: the token's issuer decides which product it belongs to.
    claims = _jwt_claims(token)
    issuer = claims.get("iss")
    if not isinstance(issuer, str) or urlsplit(issuer).hostname != domain:
        raise _NotFound
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        raise ImportFailure(E_INVALID, "WorkBuddy 登录令牌缺少账号标识（sub）")
    # The isolated profile needs the product's own model catalogue with the login token injected.
    cli = backend_workbuddy.WB_CLI if product == "workbuddy" else backend_workbuddy.WB_AI_CLI
    template = Path(cli.require()).parent.parent / "product.json"
    config = _read_json(template)
    authentication = config.get("authentication")
    if config.get("endpoint") != "https://" + domain or not isinstance(authentication, dict) \
            or not isinstance(authentication.get("attributes"), dict):
        raise ImportFailure(E_INVALID, "WorkBuddy CLI 的 product.json 与本产品站点不匹配")
    authentication["type"] = "custom-token"
    authentication["attributes"]["token"] = token
    write_json(directory / "product.json", config)
    # No refresh token is available in settings.json: this is a one-time snapshot, not live sync.
    write_json(directory / "auth.json", {"auth": {"accessToken": token, "domain": domain},
                                         "account": {"uid": subject}})
    return {"source": str(source), "mode": MODE_EXTERNAL, "configSrc": str(directory / "product.json"),
            "authSource": str(directory / "auth.json"), "uid": subject,
            "identityDigest": workbuddy_identity(token), "identityName": _workbuddy_display(token, subject),
            "externalRefreshOnly": True, "autoRefresh": False}


def _workbuddy_display(token: str, subject: str) -> str:
    """Nickname when the token carries one, else the account subject (never the phone number)."""
    for key in ("nickname", "name", "email"):
        value = workbuddy_claims(token).get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return subject


# --- zcode -------------------------------------------------------------------

_ZCODE_IMPORT_SCRIPT = r"""
import { createDecipheriv, createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { encodeCredential } from './zcode_credentials.mjs';
const credentialsPath = process.argv[1];
// The keyring key arrives over stdin; the profile's ZCODE_CREDENTIAL_SECRET reseals the values.
const keyringSecret = JSON.parse(readFileSync(0, 'utf8')).keyringSecret;
const key = Buffer.from(keyringSecret + '=', 'base64url');
const fingerprint = createHash('sha256').update(key).digest('hex').slice(0, 24);
const store = JSON.parse(readFileSync(credentialsPath, 'utf8'));
const out = {};
for (const [name, value] of Object.entries(store)) {
  if (typeof value !== 'string') throw new Error('E_ZCODE_CREDENTIAL_VALUE');
  if (!value.startsWith('enc:v2:')) { out[name] = value; continue; }
  const [source, sealedFingerprint, sealed] = value.slice(7).split(':');
  if (source !== 'os' || sealedFingerprint !== fingerprint) throw new Error('E_ZCODE_CREDENTIAL_KEY');
  const [iv, tag, ciphertext] = sealed.split('.').map(part => Buffer.from(part, 'base64url'));
  const decipher = createDecipheriv('aes-256-gcm', key, iv);
  decipher.setAuthTag(tag);
  out[name] = encodeCredential(Buffer.concat([decipher.update(ciphertext), decipher.final()]).toString('utf8'));
}
process.stdout.write(JSON.stringify(out));
"""


def _zcode_keyring_secret(credentials_path: Path) -> str:
    """Read the credential-encryption key ZCode keeps in the Windows credential manager."""
    if os.name != "nt":
        raise ImportFailure(E_KEYSTORE, "ZCode 凭据库密钥仅支持从 Windows 凭据管理器读取")
    import ctypes
    import ctypes.wintypes as wintypes

    class _Credential(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                    ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                    ("UserName", wintypes.LPWSTR)]

    advapi = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.POINTER(ctypes.POINTER(_Credential))]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    # The keyring entry is keyed by the absolute credentials file, as written by zcode.cjs.
    target = hashlib.sha256(str(credentials_path.resolve()).encode()).hexdigest() + "." + _ZCODE_KEYRING_SERVICE
    pointer = ctypes.POINTER(_Credential)()
    if not advapi.CredReadW(target, 1, 0, ctypes.byref(pointer)):
        raise ImportFailure(E_KEYSTORE, f"Windows 凭据管理器中没有 ZCode 凭据加密密钥（CredReadW 错误 {ctypes.get_last_error()}）")
    try:
        blob = bytes(bytearray(pointer.contents.CredentialBlob[i] for i in range(pointer.contents.CredentialBlobSize)))
    finally:
        advapi.CredFree(pointer)
    try:
        secret = blob.decode("utf-16-le")
    except UnicodeDecodeError as exc:
        raise ImportFailure(E_KEYSTORE, "ZCode 凭据加密密钥编码无法识别") from exc
    if len(secret) != 43 or any(char not in _BASE64URL for char in secret):
        raise ImportFailure(E_KEYSTORE, "ZCode 凭据加密密钥格式无效")
    return secret


_ZCODE_V2_OS = _ZCODE_V2_PREFIX + "os:"
_ZCODE_OAUTH_FAMILIES = ("bigmodel", "zai", "zai_cn")
# A login writes an empty personal overlay, so the desktop user's own providers are never imported.
_ZCODE_EMPTY_PROVIDER_CONFIG = {"schemaVersion": 1, "config": {
    "providerConfigRules": {"providerRules": []},
    "modelConfigRules": {"providerModelRules": [], "manualProviderModelRules": []},
}}


def _zcode_sealed_values(store: dict) -> list[str]:
    values = list(store.values())
    if any(not isinstance(value, str) for value in values):
        raise ImportFailure(E_CORRUPT, "ZCode credentials.json 含非字符串条目")
    # Values sealed with a managed secret, or by an older format, cannot be opened here.
    foreign = [value for value in values if value.startswith("enc:") and not value.startswith(_ZCODE_V2_OS)]
    if foreign:
        raise ImportFailure(E_KEYSTORE, "ZCode 凭据不是由系统凭据库加密（enc:v2:os），无法离线读取")
    return [value for value in values if value.startswith(_ZCODE_V2_OS)]


def _import_zcode(home: Path, env: dict[str, str] | None, directory: Path) -> dict:
    """~/.zcode/v2/credentials.json: values sealed with a key kept in the OS credential store."""
    from .backend_zcode import canonical_provider, ensure_isolated_telemetry

    source = profile_file(home, "credentials.json")
    if not source.is_file():
        raise _NotFound
    store = _zcode_json_object(_zcode_read(source, "credentials.json"))
    if not store:
        raise ImportFailure(E_CORRUPT, "ZCode credentials.json 必须是非空 JSON 对象")
    machine_key = _zcode_keyring_secret(source) if _zcode_sealed_values(store) else None
    try:
        profile_secret = ensure_credential_secret(directory)
    except (OSError, ValueError) as exc:
        raise ImportFailure(E_INVALID, f"无法为 ZCode 隔离档案生成凭据密钥：{redact(str(exc))}") from exc
    seed = _zcode_rekey(source, machine_key, profile_secret)
    family = seed.get("oauth:active_provider")
    family = family if family in _ZCODE_OAUTH_FAMILIES else None
    user = _zcode_json_object(seed.get(f"oauth:{family}:user_info")) if family else {}
    identity = user.get("user_id") or user.get("id")
    if not (isinstance(seed.get("zcodejwttoken"), str) and seed["zcodejwttoken"]
            and isinstance(identity, str) and identity):
        raise ImportFailure(E_INVALID, "ZCode 本机凭证缺少登录态（zcodejwttoken）或账号标识（oauth user_info）")
    # The native model catalogue follows the login; the personal provider overlay does not.
    for name in ("config.json", "onboarding-record.json"):
        origin = profile_file(home, name)
        if origin.is_file():
            shutil.copy2(origin, profile_file(directory, name))
    write_json(profile_file(directory, "provider_config.json"), _ZCODE_EMPTY_PROVIDER_CONFIG)
    write_json(profile_file(directory, "credentials.json"), seed)
    ensure_isolated_telemetry(directory)
    config_path = profile_file(directory, "config.json")
    config = _zcode_json_object(_zcode_read(config_path, "config.json")) if config_path.is_file() else {}
    fields = {"source": str(source), "mode": MODE_REKEYED if machine_key else MODE_COPIED, "uid": identity,
              # Same digest as drivers/zcode_quota.mjs storeIdentityDigest.
              "identityDigest": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
              "identityName": user.get("name") or user.get("email") or identity}
    if family:
        fields["nativeAuthFamily"] = "zai" if family == "zai_cn" else family
    provider, model = canonical_provider(config.get("nativeProvider")), config.get("nativeModel")
    if isinstance(provider, str) and provider and isinstance(model, str) and model:
        fields.update(nativeProvider=provider, nativeModel=model)
    return fields


def _zcode_read(path: Path, name: str):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ImportFailure(E_UNREADABLE, f"无法读取 ZCode {name}：{type(exc).__name__}") from exc
    except ValueError as exc:
        raise ImportFailure(E_CORRUPT, f"ZCode {name} 不是合法 JSON") from exc


def _zcode_json_object(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if raw is None or raw == "":
        return {}
    if not isinstance(raw, str):
        raise ImportFailure(E_CORRUPT, "ZCode 凭据条目必须是 JSON 对象或 JSON 字符串")
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ImportFailure(E_CORRUPT, "ZCode 凭据中的 oauth user_info 不是合法 JSON") from exc
    if not isinstance(value, dict):
        raise ImportFailure(E_CORRUPT, "ZCode 凭据中的 oauth user_info 必须是 JSON 对象")
    return value


def _zcode_rekey(source: Path, machine_key: str | None, profile_secret: str) -> dict:
    """Decrypt OS-sealed values and reseal them under the profile's own secret."""
    script = _ZCODE_IMPORT_SCRIPT.replace("'./zcode_credentials.mjs'",
                                          json.dumps((BRIDGES_DIR / "zcode_credentials.mjs").as_uri()))
    if machine_key is None:
        return _zcode_json_object(_zcode_read(source, "credentials.json"))
    # The keyring key travels over stdin, never on a command line other processes can list.
    argv = [NODE.require(), "--input-type=module", "-e", script, str(source)]
    env = {**os.environ, ZCODE_SECRET_ENV: profile_secret}
    try:
        proc = subprocess.run(argv, input=json.dumps({"keyringSecret": machine_key}), stdin=None,
                              capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                              check=False, env=env, **hidden_console_kwargs())
    except FileNotFoundError as exc:
        raise ImportFailure(E_CODEC, "未找到 Node.js，无法运行 ZCode 凭据编解码器") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ImportFailure(E_CODEC, f"ZCode 凭据编解码器无法运行：{type(exc).__name__}") from exc
    if proc.returncode != 0:
        detail = redact(proc.stderr)[-300:]
        code = E_KEYSTORE if "E_ZCODE_CREDENTIAL_KEY" in proc.stderr else E_CODEC
        raise ImportFailure(code, f"ZCode 凭据编解码失败：{detail or 'exit ' + str(proc.returncode)}")
    try:
        seed = json.loads(proc.stdout)
    except ValueError as exc:
        raise ImportFailure(E_CODEC, "ZCode 凭据编解码器返回了无法解析的结果") from exc
    if not isinstance(seed, dict):
        raise ImportFailure(E_CODEC, "ZCode 凭据编解码器返回了未知结构")
    return seed


# --- miaoshou ----------------------------------------------------------------

def _import_miaoshou(home: Path, env: dict[str, str] | None, directory: Path) -> dict:
    """~/.meituan-catpaw/auth.json: the CatPaw CLI's passport login."""
    from .miaoshou_login import identity_digest as miaoshou_identity_digest
    from .miaoshou_login import token_from_credentials, uid_from_credentials

    source = home / ".meituan-catpaw" / "auth.json"
    if not source.is_file():
        raise _NotFound
    record = _read_json(source)
    token, uid = token_from_credentials(record), uid_from_credentials(record)
    if not token or not uid:
        raise ImportFailure(E_INVALID, "妙手登录凭证缺少 accessToken 或账号 uid")
    account = record.get("account")
    if not isinstance(account, dict):
        raise ImportFailure(E_INVALID, "妙手登录凭证缺少 account 记录")
    display = next((account[key].strip() for key in ("userName", "name", "loginName")
                    if isinstance(account.get(key), str) and account[key].strip()), "")
    write_json(directory / "auth.json", {"auth": {"accessToken": token},
                                         "account": {"uid": uid, "userName": display or uid}})
    (directory / "auth.json").chmod(0o600)
    return {"source": str(source), "mode": MODE_COPIED, "authSource": str(directory / "auth.json"),
            "uid": uid, "identityDigest": miaoshou_identity_digest(uid),
            "identityName": display or f"妙手 {uid}"}



# --- orchestration -----------------------------------------------------------

_IMPORTERS = {
    "codex": _import_codex,
    "antigravity": _import_antigravity,
    "qoder": _import_qoder,
    "qoder_cn": _import_qoder,
    "qoderwork_cn": _import_qoder,
    "workbuddy": _import_workbuddy,
    "workbuddy_ai": _import_workbuddy,
    "zcode": _import_zcode,
    "miaoshou": _import_miaoshou,
}
# Fields a reader may hand back that belong in the pool entry besides the identity itself.
_ENTRY_FIELDS = ("configSrc", "authSource", "uid", "nativeProvider", "nativeModel", "nativeAuthFamily",
                 "externalRefreshOnly", "autoRefresh")
# A stage is never a 32-hex profile reference, so the orphan GC cannot mistake it for an account.
_STAGE_PREFIX = ".stage-"


def _existing_account(backend: str, fields: dict) -> str | None:
    """Return the pool account already bound to this identity, reading every entry once."""
    from .backends import get_backend

    digest, uid = fields.get("identityDigest"), fields.get("uid")
    for row in accounts.load_pool(backend, get_backend(backend).default_pool(), include_disabled=True):
        if (digest and row.get("identityDigest") == digest) or (uid and row.get("uid") == uid):
            return str(row["account"])
    return None


def _run_importer(backend: str, directory: Path, home: Path, env: dict[str, str] | None) -> dict:
    importer = _IMPORTERS[backend]
    if backend in ("qoder", "qoder_cn", "qoderwork_cn", "workbuddy", "workbuddy_ai"):
        return importer(backend, home, env, directory)
    return importer(home, env, directory)


def _discard(directory: Path) -> None:
    fs_safety.rmtree_force(directory)


def _directory_files(directory: Path) -> dict[str, bytes]:
    """Snapshot only the files produced by an importer, not native session history."""
    return {path.relative_to(directory).as_posix(): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()}


def _zcode_plaintext(path: Path, secret: str) -> dict:
    """Decrypt enc:v1 values for comparison; plaintext never leaves this process."""
    script = r"""
import { readFileSync } from 'node:fs';
import { readCredential } from './zcode_credentials.mjs';
const store = JSON.parse(readFileSync(process.argv[1], 'utf8'));
const plaintext = {};
for (const [name, value] of Object.entries(store)) {
  plaintext[name] = value.startsWith('enc:v1:') ? readCredential(value) : value;
}
process.stdout.write(JSON.stringify(plaintext));
"""
    script = script.replace("'./zcode_credentials.mjs'",
                            json.dumps((BRIDGES_DIR / "zcode_credentials.mjs").as_uri()))
    try:
        proc = subprocess.run([NODE.require(), "--input-type=module", "-e", script, str(path)],
                              capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                              check=False, env={**os.environ, ZCODE_SECRET_ENV: secret},
                              **hidden_console_kwargs())
    except (OSError, subprocess.SubprocessError) as exc:
        raise ImportFailure(E_CODEC, f"ZCode 凭据比较失败：{type(exc).__name__}") from exc
    if proc.returncode != 0:
        raise ImportFailure(E_CODEC, f"ZCode 凭据比较失败：{redact(proc.stderr)[-300:]}")
    try:
        value = json.loads(proc.stdout)
    except ValueError as exc:
        raise ImportFailure(E_CODEC, "ZCode 凭据比较返回了无法解析的结果") from exc
    if not isinstance(value, dict):
        raise ImportFailure(E_CODEC, "ZCode 凭据比较返回了未知结构")
    return value


def _credentials_changed(backend: str, staged: Path, profile: Path) -> bool:
    staged_files = _directory_files(staged)
    current_files = _directory_files(profile)
    if backend != "zcode":
        return staged_files != {name: current_files.get(name) for name in staged_files}
    staged_secret = ensure_credential_secret(staged)
    current_secret = ensure_credential_secret(profile)
    credential_file = profile_file(staged, "credentials.json").relative_to(staged).as_posix()
    if credential_file not in staged_files or credential_file not in current_files:
        raise ImportFailure(E_CORRUPT, "ZCode 隔离档案缺少 credentials.json，无法比较凭证")
    if _zcode_plaintext(profile_file(staged, "credentials.json"), staged_secret) \
            != _zcode_plaintext(profile_file(profile, "credentials.json"), current_secret):
        return True
    # The profile secret and device identity are regenerated for every stage, not source credentials.
    generated = {profile_file(staged, name).relative_to(staged).as_posix()
                 for name in (ZCODE_SECRET_FILE, ZCODE_SECRET_FILE + ".lock", "telemetry-state.json")}
    return any(current_files.get(name) != content
               for name, content in staged_files.items() if name != credential_file and name not in generated)


def _update_profile(backend: str, staged: Path, profile: Path, account: str,
                    native_profile: str, fields: dict) -> None:
    """Swap in refreshed credentials and update the existing pool row, rolling back on failure."""
    from .backends import get_backend

    lock_path = data_dir() / "locks" / f"import-{backend}-{native_profile}.lock"
    with file_lock(lock_path):
        with db.connect() as conn:
            if queue_store.account_in_flight(conn, backend, account) > 0:
                raise ImportFailure("account_in_flight", "该账号当前有正在运行的任务，请稍后再更新凭证")
        accounts._carry_over_sessions(backend, profile, staged)
        backup = profile.with_name(".backup-" + uuid.uuid4().hex)
        os.replace(profile, backup)
        try:
            os.replace(staged, profile)
        except OSError:
            os.replace(backup, profile)
            raise
        try:
            entry = {key: fields[key] for key in _ENTRY_FIELDS if key in fields}
            accounts.save_account(backend, get_backend(backend).default_pool(), account,
                                  {**entry, "account": account, "nativeProfile": native_profile,
                                   "loginConfirmed": True, "identityDigest": fields["identityDigest"],
                                   "identityName": fields["identityName"],
                                   "nickname": fields["identityName"]},
                                  reset_state=True)
        except Exception:
            fs_safety.rmtree_force(profile)
            os.replace(backup, profile)
            raise
        fs_safety.rmtree_force(backup)


def import_backend(backend: str, *, home_dir: Path | None = None,
                   env: dict[str, str] | None = None) -> dict:
    """Import this machine's login for one CLI backend. Never raises for a backend-level problem."""
    if backend not in CLI_BACKENDS:
        raise ValueError(f"未知执行者: {backend!r}")
    home = _home(home_dir, env)
    owned = None
    root_created = False
    try:
        from .backends import get_backend

        reference = uuid.uuid4().hex
        profile = profile_directory(backend, reference)
        root = profile.parent
        root_created = not root.is_dir()
        owned = profile.with_name(_STAGE_PREFIX + reference)
        owned.mkdir(parents=True)
        fields = _run_importer(backend, owned, home, env)
        existing = _existing_account(backend, fields)
        if existing is not None:
            current = next(row for row in accounts.load_pool(
                backend, get_backend(backend).default_pool(), include_disabled=True)
                if row["account"] == existing)
            native_profile = current.get("nativeProfile")
            if not isinstance(native_profile, str) or not native_profile:
                raise ImportFailure(E_UNREADABLE, "同身份账号缺少隔离档案标识，无法更新凭证")
            profile = accounts.native_account_dir(backend, native_profile)
            if not profile.is_dir():
                raise ImportFailure(E_UNREADABLE, "同身份账号的隔离档案不存在，无法更新凭证")
            if _credentials_changed(backend, owned, profile):
                _update_profile(backend, owned, profile, existing, native_profile, fields)
                owned = None
                result = _result(backend, UPDATED, account=existing, **_public(fields))
            else:
                result = _result(backend, ALREADY_CONNECTED, account=existing, **_public(fields))
        else:
            os.replace(owned, profile)
            owned = profile
            entry = {key: fields[key] for key in _ENTRY_FIELDS if key in fields}
            try:
                accounts.save_account(backend, get_backend(backend).default_pool(), reference,
                                      {**entry, "nativeProfile": reference, "loginConfirmed": True,
                                       "identityDigest": fields["identityDigest"],
                                       "identityName": fields["identityName"],
                                       "nickname": fields["identityName"]}, add=True)
            except accounts.AccountAlreadyConnected:
                result = _result(backend, ALREADY_CONNECTED,
                                 account=_existing_account(backend, fields), **_public(fields))
            else:
                owned = None
                result = _result(backend, IMPORTED, account=reference, **_public(fields))
    except _NotFound:
        result = _result(backend, NOT_FOUND, reason="本机未发现该 CLI 的登录凭证")
    except ImportFailure as exc:
        result = _result(backend, ERROR, reason=f"{exc.code}: {exc}")
    except Exception as exc:  # one backend must never block the others
        result = _result(backend, ERROR, reason=f"{type(exc).__name__}: {redact(str(exc))}")

    if result["status"] == IMPORTED:
        return result
    if owned is not None and owned.exists():
        try:
            _discard(owned)
        except OSError as exc:
            return _result(backend, ERROR, reason=f"credential_cleanup_failed: {redact(str(exc))}")
    if root_created:
        try:
            root.rmdir()
        except OSError as exc:
            return _result(backend, ERROR, reason=f"credential_cleanup_failed: {redact(str(exc))}")
    return result


def _public(fields: dict) -> dict:
    """The shareable part of a reader's result: provenance and display identity only."""
    return {"identityName": fields["identityName"], "sourcePath": fields["source"], "mode": fields["mode"]}


def import_all(*, backends: Iterable[str] | None = None, home_dir: Path | None = None,
               env: dict[str, str] | None = None) -> dict:
    """Import every requested backend; each one reports its own outcome."""
    summary = {"imported": [], "updated": [], "alreadyConnected": [], "notFound": [], "errors": [], "results": []}
    for backend in CLI_BACKENDS if backends is None else backends:
        result = import_backend(backend, home_dir=home_dir, env=env)
        summary["results"].append(result)
        key = {IMPORTED: "imported", UPDATED: "updated", ALREADY_CONNECTED: "alreadyConnected",
               NOT_FOUND: "notFound", ERROR: "errors"}[result["status"]]
        summary[key].append(result["backend"])
    return summary
