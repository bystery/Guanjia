"""Isolated contracts for read-only imports of official CLI logins."""
from __future__ import annotations

import base64
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from butler_lib import accounts, backend_workbuddy, backends, local_import


SECRET = "isolated-access-token-do-not-leak"
REFRESH = "isolated-refresh-token-do-not-leak"
ZCODE_KEY = "A" * 43
SOURCE_PATHS = {
    "codex": ".codex/auth.json",
    "antigravity": ".gemini/jetski-standalone-oauth-token",
    "qoder": ".qoder/.auth",
    "qoder_cn": ".qoder-cn/.auth",
    "qoderwork_cn": ".qoderwork/.auth",
    "workbuddy": ".codebuddy/settings.json",
    "workbuddy_ai": ".codebuddy/settings.json",
    "zcode": ".zcode/v2/credentials.json",
    "miaoshou": ".meituan-catpaw/auth.json",
}
EXPECTED_MODES = {
    "codex": local_import.MODE_COPIED,
    "antigravity": local_import.MODE_COPIED,
    "qoder": local_import.MODE_COPIED,
    "qoder_cn": local_import.MODE_COPIED,
    "qoderwork_cn": local_import.MODE_COPIED,
    "workbuddy": local_import.MODE_EXTERNAL,
    "workbuddy_ai": local_import.MODE_EXTERNAL,
    "zcode": local_import.MODE_REKEYED,
    "miaoshou": local_import.MODE_COPIED,
}
RESULT_KEYS = {"backend", "status", "account", "identityName", "sourcePath", "mode", "reason"}


def _jwt(claims: dict) -> str:
    encode = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return encode({"alg": "none"}) + "." + encode(claims) + ".signature"


def _write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _seal_zcode(path: Path) -> None:
    """Produce the official enc:v2:os AES-256-GCM format with a disposable key."""
    script = r"""
import { createCipheriv, createHash } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';
const [path, keyringSecret] = process.argv.slice(1);
const key = Buffer.from(keyringSecret + '=', 'base64url');
const fingerprint = createHash('sha256').update(key).digest('hex').slice(0, 24);
const store = JSON.parse(readFileSync(path, 'utf8'));
const sealed = {};
for (const [name, value] of Object.entries(store)) {
  if (!name.endsWith('token')) { sealed[name] = value; continue; }
  const iv = Buffer.from('0123456789ab', 'hex');
  const cipher = createCipheriv('aes-256-gcm', key, iv);
  const ciphertext = Buffer.concat([cipher.update(value, 'utf8'), cipher.final()]);
  sealed[name] = `enc:v2:os:${fingerprint}:${iv.toString('base64url')}.${cipher.getAuthTag().toString('base64url')}.${ciphertext.toString('base64url')}`;
}
writeFileSync(path, JSON.stringify(sealed));
"""
    subprocess.run(["node", "--input-type=module", "-e", script, str(path), ZCODE_KEY], check=True, capture_output=True)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    data = tmp_path / "guanjia-data"
    home.mkdir()
    monkeypatch.setenv("GUANJIA_DATA_DIR", str(data))

    def forbidden_home(*args, **kwargs):
        pytest.fail("real home directory accessed")

    monkeypatch.setattr(Path, "home", forbidden_home)
    return SimpleNamespace(home=home, data=data, env={"USERPROFILE": str(home)})


def _make_source(backend: str, isolated, tmp_path, monkeypatch) -> list[Path]:
    home = isolated.home
    uid = f"user-{backend}"
    token = _jwt({"email": f"{backend}@example.test", "sub": uid})
    if backend == "codex":
        source = home / SOURCE_PATHS[backend]
        _write(source, {"auth_mode": "chatgpt", "tokens": {
            "access_token": SECRET, "refresh_token": REFRESH, "id_token": token}})
        return [source]
    if backend == "antigravity":
        source = home / SOURCE_PATHS[backend]
        _write(source, {"auth_method": "consumer", "id_token_email": f" {backend}@example.test ",
                        "token": {"access_token": SECRET, "refresh_token": REFRESH}})
        return [source]
    if backend in ("qoder", "qoder_cn", "qoderwork_cn"):
        source = home / SOURCE_PATHS[backend]
        _write(source / "user", {"security_oauth_token": SECRET, "refresh_token": REFRESH})
        (source / "machine_id").write_text("disposable-machine-id", encoding="utf-8")
        summary = {"logged_in": True, "has_refresh": True, "identity": {"uid": uid},
                   "nested_user_id": None, "display": f"Qoder {backend}"}
        monkeypatch.setattr(local_import, "_qoder_codec", lambda product: (None, None))
        monkeypatch.setattr(local_import, "_qoder_decrypt", lambda *args: summary)
        return [source / "user", source / "machine_id"]
    if backend in ("workbuddy", "workbuddy_ai"):
        domain = "www.workbuddy.cn" if backend == "workbuddy" else "www.workbuddy.ai"
        source = home / SOURCE_PATHS[backend]
        _write(source, {"env": {"CODEBUDDY_AUTH_TOKEN": _jwt({
            "iss": "https://" + domain, "sub": uid, "iat": 1, "nickname": f"User {backend}"})}})
        cli = tmp_path / "cli" / "resources" / "bin" / "workbuddy.exe"
        template = cli.parent.parent / "product.json"
        _write(template, {"endpoint": "https://" + domain, "authentication": {
            "type": "oauth", "attributes": {"clientId": "disposable-client"}}})
        setting = "WB_CLI" if backend == "workbuddy" else "WB_AI_CLI"
        monkeypatch.setattr(backend_workbuddy, setting, SimpleNamespace(require=lambda: str(cli)))
        return [source, template]
    if backend == "zcode":
        source = home / SOURCE_PATHS[backend]
        _write(source, {
            "zcodejwttoken": SECRET,
            "oauth:active_provider": "zai_cn",
            "oauth:zai_cn:user_info": json.dumps({"user_id": uid, "name": "ZCode Tester"}),
        })
        _write(source.with_name("config.json"), {"nativeProvider": "zai", "nativeModel": "glm-5"})
        _seal_zcode(source)
        monkeypatch.setattr(local_import, "_zcode_keyring_secret", lambda path: ZCODE_KEY)
        return [source, source.with_name("config.json")]
    if backend == "miaoshou":
        source = home / SOURCE_PATHS[backend]
        _write(source, {"auth": {"accessToken": SECRET},
                        "account": {"uid": uid, "name": "ignored", "userName": "Miaoshou Tester"}})
        return [source]
    raise AssertionError(backend)


def _snapshot(paths: list[Path]) -> dict:
    return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}


def _assert_no_secrets(value) -> None:
    text = json.dumps(value, ensure_ascii=False)
    for secret in (SECRET, REFRESH, ZCODE_KEY, "disposable-machine-id"):
        assert secret not in text


@pytest.mark.parametrize("backend", local_import.CLI_BACKENDS)
def test_first_import_and_repeat_are_read_only_and_idempotent(backend, isolated, tmp_path, monkeypatch):
    sources = _make_source(backend, isolated, tmp_path, monkeypatch)
    before = _snapshot(sources)

    first = local_import.import_backend(backend, home_dir=isolated.home, env=isolated.env)
    assert set(first) == RESULT_KEYS
    assert first["backend"] == backend
    assert first["status"] == "imported"
    assert first["reason"] is None
    assert first["mode"] == EXPECTED_MODES[backend]
    assert first["sourcePath"] == str(isolated.home / SOURCE_PATHS[backend])
    assert first["identityName"]
    assert _snapshot(sources) == before

    pool = accounts.load_pool(backend, backends.get_backend(backend).default_pool())
    assert len(pool) == 1
    entry = pool[0]
    assert entry["account"] == first["account"]
    assert entry["identityName"] == first["identityName"]
    assert entry["identityDigest"]
    assert entry["loginConfirmed"] is True
    assert accounts.credential_ok(backend, entry)
    native = isolated.data / "native-accounts" / backend / first["account"]
    assert native.is_dir()
    assert not list(native.parent.glob(".stage-*"))

    second = local_import.import_backend(backend, home_dir=isolated.home, env=isolated.env)
    assert second["reason"] is None, second["reason"]
    assert second["status"] == "already_connected"
    assert second["account"] == first["account"]
    assert second["mode"] == first["mode"]
    assert accounts.load_pool(backend, backends.get_backend(backend).default_pool()) == pool
    assert list(native.parent.iterdir()) == [native]
    assert _snapshot(sources) == before
    _assert_no_secrets(first)
    _assert_no_secrets(second)

    if backend == "codex":
        assert (native / "auth.json").read_bytes() == sources[0].read_bytes()
    elif backend == "antigravity":
        assert (native / ".gemini/antigravity-cli/antigravity-oauth-token").is_file()
        assert (native / ".gemini/antigravity-cli/cache/antigravity-keyring-unavailable").stat().st_mtime > time.time() + 9 * 365 * 86400
    elif backend.startswith("qoder"):
        assert (native / ".auth/user").read_bytes() == sources[0].read_bytes()
    elif backend in ("workbuddy", "workbuddy_ai"):
        product = json.loads((native / "product.json").read_text(encoding="utf-8"))
        assert product["authentication"]["type"] == "custom-token"
        assert product["authentication"]["attributes"]["token"] not in json.dumps(first)
        assert accounts.http_refresh_allowed(entry) is False
    elif backend == "zcode":
        seed = json.loads((native / ".zcode/v2/credentials.json").read_text(encoding="utf-8"))
        assert seed["zcodejwttoken"].startswith("enc:")
        assert seed["zcodejwttoken"] != json.loads(sources[0].read_text())["zcodejwttoken"]
        assert entry["nativeAuthFamily"] == "zai"
        assert entry["nativeProvider"] == "zai"
        assert entry["nativeModel"] == "glm-5"
    elif backend == "miaoshou":
        assert json.loads((native / "auth.json").read_text())["account"]["userName"] == "Miaoshou Tester"


def _refresh_source(backend: str, isolated, tmp_path, monkeypatch) -> str:
    """Rotate source credentials while preserving the account identity."""
    token = SECRET + "-refreshed"
    uid = f"user-{backend}"
    if backend == "codex":
        _write(isolated.home / SOURCE_PATHS[backend], {"auth_mode": "chatgpt", "tokens": {
            "access_token": token, "refresh_token": REFRESH + "-refreshed",
            "id_token": _jwt({"email": f"{backend}@example.test", "sub": uid})}})
    elif backend == "antigravity":
        _write(isolated.home / SOURCE_PATHS[backend], {"auth_method": "consumer",
               "id_token_email": f" {backend}@example.test ",
               "token": {"access_token": token, "refresh_token": REFRESH + "-refreshed"}})
    elif backend.startswith("qoder"):
        _write(isolated.home / SOURCE_PATHS[backend] / "user", {
            "security_oauth_token": token, "refresh_token": REFRESH + "-refreshed"})
    elif backend in ("workbuddy", "workbuddy_ai"):
        domain = "www.workbuddy.cn" if backend == "workbuddy" else "www.workbuddy.ai"
        token = _jwt({"iss": "https://" + domain, "sub": uid, "iat": 2, "nickname": f"User {backend}"})
        _write(isolated.home / SOURCE_PATHS[backend], {"env": {"CODEBUDDY_AUTH_TOKEN": token}})
    elif backend == "zcode":
        source = isolated.home / SOURCE_PATHS[backend]
        _write(source, {"zcodejwttoken": token, "oauth:active_provider": "zai_cn",
                        "oauth:zai_cn:user_info": json.dumps({"user_id": uid, "name": "ZCode Tester"})})
        _seal_zcode(source)
    elif backend == "miaoshou":
        _write(isolated.home / SOURCE_PATHS[backend], {"auth": {"accessToken": token},
               "account": {"uid": uid, "userName": "Miaoshou Tester"}})
    else:
        raise AssertionError(backend)
    return token


@pytest.mark.parametrize("backend", local_import.CLI_BACKENDS)
def test_same_identity_refresh_updates_in_place_then_is_idempotent(
        backend, isolated, tmp_path, monkeypatch):
    _make_source(backend, isolated, tmp_path, monkeypatch)
    first = local_import.import_backend(backend, home_dir=isolated.home, env=isolated.env)
    assert first["status"] == "imported"
    native = isolated.data / "native-accounts" / backend / first["account"]
    token = _refresh_source(backend, isolated, tmp_path, monkeypatch)
    before = _snapshot([native / path.relative_to(native)
                        for path in native.rglob("*") if path.is_file()])

    second = local_import.import_backend(backend, home_dir=isolated.home, env=isolated.env)
    assert second["status"] == "updated"
    assert second["account"] == first["account"]
    pool = accounts.load_pool(backend, backends.get_backend(backend).default_pool())
    assert len(pool) == 1
    assert pool[0]["account"] == first["account"]
    assert pool[0]["nativeProfile"] == first["account"]
    assert list(native.parent.iterdir()) == [native]
    if backend == "codex":
        assert json.loads((native / "auth.json").read_text())["tokens"]["access_token"] == token
    elif backend == "antigravity":
        assert json.loads((native / ".gemini/antigravity-cli/antigravity-oauth-token").read_text())["token"]["access_token"] == token
    elif backend.startswith("qoder"):
        assert json.loads((native / ".auth/user").read_text())["security_oauth_token"] == token
    elif backend in ("workbuddy", "workbuddy_ai"):
        assert json.loads((native / "auth.json").read_text())["auth"]["accessToken"] == token
        product = json.loads((native / "product.json").read_text())
        assert product["authentication"]["attributes"]["token"] == token
        assert accounts.http_refresh_allowed(pool[0]) is False
    elif backend == "zcode":
        current = json.loads((native / ".zcode/v2/credentials.json").read_text())
        assert current["zcodejwttoken"] != token
        assert current["zcodejwttoken"] != before[native / ".zcode/v2/credentials.json"][0].decode()
    elif backend == "miaoshou":
        assert json.loads((native / "auth.json").read_text())["auth"]["accessToken"] == token
    assert _snapshot(list(before)) != before

    third = local_import.import_backend(backend, home_dir=isolated.home, env=isolated.env)
    assert third["status"] == "already_connected"
    assert third["account"] == first["account"]
    assert accounts.load_pool(backend, backends.get_backend(backend).default_pool()) == pool
    assert list(native.parent.iterdir()) == [native]
    _assert_no_secrets(second)
    _assert_no_secrets(third)


@pytest.mark.parametrize("backend", ("codex", "workbuddy", "workbuddy_ai"))
def test_refresh_write_failure_rolls_back_profile_and_cleans_stage(
        backend, isolated, tmp_path, monkeypatch):
    _make_source(backend, isolated, tmp_path, monkeypatch)
    first = local_import.import_backend(backend, home_dir=isolated.home, env=isolated.env)
    native = isolated.data / "native-accounts" / backend / first["account"]
    before = {path.relative_to(native).as_posix(): path.read_bytes()
              for path in native.rglob("*") if path.is_file()}
    pool = accounts.load_pool(backend, backends.get_backend(backend).default_pool())
    _refresh_source(backend, isolated, tmp_path, monkeypatch)

    def fail(*args, **kwargs):
        raise OSError(f"write failed: access_token={SECRET}-refreshed")

    monkeypatch.setattr(accounts, "save_account", fail)
    result = local_import.import_backend(backend, home_dir=isolated.home, env=isolated.env)
    assert result["status"] == "error"
    assert result["account"] is None
    assert "OSError" in result["reason"]
    assert "[REDACTED]" in result["reason"]
    _assert_no_secrets(result)
    assert {path.relative_to(native).as_posix(): path.read_bytes()
            for path in native.rglob("*") if path.is_file()} == before
    assert accounts.load_pool(backend, backends.get_backend(backend).default_pool()) == pool
    assert list(native.parent.iterdir()) == [native]


@pytest.mark.parametrize("backend", local_import.CLI_BACKENDS)
def test_missing_credentials_leave_no_backend_directory(backend, isolated):
    result = local_import.import_backend(backend, home_dir=isolated.home, env=isolated.env)
    assert result["status"] == "not_found"
    assert result["account"] is None
    assert result["reason"]
    assert not (isolated.data / "native-accounts" / backend).exists()


@pytest.mark.parametrize("backend", local_import.CLI_BACKENDS)
def test_corrupt_credentials_return_error_and_clean_stage(backend, isolated, tmp_path, monkeypatch):
    sources = _make_source(backend, isolated, tmp_path, monkeypatch)
    if backend.startswith("qoder"):
        sources[1].unlink()
    else:
        sources[0].write_text("{broken json", encoding="utf-8")
    result = local_import.import_backend(backend, home_dir=isolated.home, env=isolated.env)
    assert result["status"] == "error"
    assert result["reason"].startswith(("credential_corrupt:", "credential_invalid:"))
    assert result["account"] is None
    assert not (isolated.data / "native-accounts" / backend).exists()
    assert accounts.load_pool(backend, backends.get_backend(backend).default_pool()) == []
    _assert_no_secrets(result)


def test_qoder_existing_but_undecryptable_credentials_are_errors(isolated, tmp_path, monkeypatch):
    sources = _make_source("qoder", isolated, tmp_path, monkeypatch)
    monkeypatch.setattr(local_import, "_qoder_decrypt", lambda *args: None)
    result = local_import.import_backend("qoder", home_dir=isolated.home, env=isolated.env)
    assert result["status"] == "error"
    assert result["reason"].startswith("credential_invalid:")
    assert not (isolated.data / "native-accounts/qoder").exists()
    _assert_no_secrets(result)
    assert all(path.is_file() for path in sources)


def test_workbuddy_malformed_token_is_error_not_missing(isolated, tmp_path, monkeypatch):
    source = _make_source("workbuddy", isolated, tmp_path, monkeypatch)[0]
    _write(source, {"env": {"CODEBUDDY_AUTH_TOKEN": SECRET}})
    result = local_import.import_backend("workbuddy", home_dir=isolated.home, env=isolated.env)
    assert result["status"] == "error"
    assert result["reason"].startswith("credential_invalid:")
    assert not (isolated.data / "native-accounts/workbuddy").exists()
    _assert_no_secrets(result)


def test_zcode_plaintext_credentials_are_copied_without_keyring(isolated):
    source = isolated.home / SOURCE_PATHS["zcode"]
    _write(source, {"zcodejwttoken": SECRET, "oauth:active_provider": "bigmodel",
                    "oauth:bigmodel:user_info": json.dumps({"user_id": "plain-user"})})
    result = local_import.import_backend("zcode", home_dir=isolated.home, env=isolated.env)
    assert result["status"] == "imported"
    assert result["mode"] == "copied"
    native = isolated.data / "native-accounts/zcode" / result["account"] / ".zcode/v2/credentials.json"
    assert json.loads(native.read_text()) == json.loads(source.read_text())
    _assert_no_secrets(result)


def test_pool_failure_removes_promoted_profile_and_redacts_reason(isolated, tmp_path, monkeypatch):
    _make_source("codex", isolated, tmp_path, monkeypatch)

    def fail(*args, **kwargs):
        raise OSError(f"write failed: access_token={SECRET}")

    monkeypatch.setattr(accounts, "save_account", fail)
    result = local_import.import_backend("codex", home_dir=isolated.home, env=isolated.env)
    assert result["status"] == "error"
    assert "OSError" in result["reason"]
    assert "[REDACTED]" in result["reason"]
    _assert_no_secrets(result)
    assert not (isolated.data / "native-accounts/codex").exists()


def test_import_all_reports_each_backend_independently(isolated, tmp_path, monkeypatch):
    _make_source("codex", isolated, tmp_path, monkeypatch)
    _make_source("miaoshou", isolated, tmp_path, monkeypatch)
    summary = local_import.import_all(home_dir=isolated.home, env=isolated.env)
    assert set(summary) == {"imported", "updated", "alreadyConnected", "notFound", "errors", "results"}
    assert summary["imported"] == ["codex", "miaoshou"]
    assert summary["updated"] == []
    assert summary["notFound"] == [name for name in local_import.CLI_BACKENDS
                                   if name not in ("codex", "miaoshou")]
    assert summary["alreadyConnected"] == []
    assert summary["errors"] == []
    assert [row["backend"] for row in summary["results"]] == list(local_import.CLI_BACKENDS)


def test_import_all_reports_updated_separately(isolated, tmp_path, monkeypatch):
    _make_source("codex", isolated, tmp_path, monkeypatch)
    local_import.import_all(home_dir=isolated.home, env=isolated.env)
    _refresh_source("codex", isolated, tmp_path, monkeypatch)
    summary = local_import.import_all(backends=["codex"], home_dir=isolated.home, env=isolated.env)
    assert summary["updated"] == ["codex"]
    assert summary["imported"] == []
    assert summary["alreadyConnected"] == []
    assert summary["errors"] == []
    assert summary["results"][0]["status"] == "updated"


def test_unknown_backend_fails_fast(isolated):
    with pytest.raises(ValueError, match="未知执行者"):
        local_import.import_backend("unknown", home_dir=isolated.home, env=isolated.env)
