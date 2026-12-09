"""Miaoshou (CatPaw) CLI backend via catpaw-cli server + isolated Passport profiles."""
from __future__ import annotations

from pathlib import Path

from . import miaoshou_account, miaoshou_login, miaoshou_session
from .backend_runtime import Backend, CatalogPolicy, ProfileSpec
from .dispatch_contract import DispatchReceipt, ExecutionProfile, not_sent_refusal
from .install_paths import windows_product_path

_CATPAW_CLI_REL = r"resources\app.asar.unpacked\node_modules\@catpaw\agent-sdk\bin\catpaw-cli.exe"
CATPAW_EXE = windows_product_path(
    "GUANJIA_MIAOSHOU_CLI",
    "CatPaw",
    _CATPAW_CLI_REL,
    registry_product="妙手",
    commands=("catpaw-cli",),
)
_PERMISSION = "unsafeBypassPermissions"
_PERMISSIONS = (("full", "unsafeBypassPermissions"), ("accept-edits", "acceptEdits"))


def _executable() -> str:
    try:
        return CATPAW_EXE.require()
    except OSError as exc:
        raise FileNotFoundError(f"CATPAW_EXE: {exc}") from exc


def _run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile,
         timeout_s: int | None) -> DispatchReceipt:
    return _dispatch(prompt, cwd, run_dir, profile, timeout_s, managed=False)


def _managed_run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile,
                 timeout_s: int | None) -> DispatchReceipt:
    return _dispatch(prompt, cwd, run_dir, profile, timeout_s, managed=True)


def _dispatch(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile,
              timeout_s: int | None, *, managed: bool) -> DispatchReceipt:
    try:
        executable = _executable()
    except FileNotFoundError as exc:
        return not_sent_refusal("E_BACKEND_UNAVAILABLE", error=str(exc))
    if not managed:
        profile = {k: v for k, v in profile.items() if k not in ("managedSession", "nativeSessionId")}
    return miaoshou_session.run(executable, prompt, Path(cwd), Path(run_dir), profile, timeout_s)


BACKENDS = {
    "miaoshou": Backend(
        _run,
        miaoshou_account.discover_models_for_pool,
        (),
        None,
        _PERMISSION,
        permission_options=_PERMISSIONS,
        display_name="妙手",
        aliases=(r"miaoshou", r"catpaw", r"妙手"),
        install_paths=(CATPAW_EXE,),
        stall_seconds=180,
        managed_run=_managed_run,
        managed_account_selection=True,
        native_accounts_only=True,
        profile_spec=ProfileSpec(
            ("miaoshou", "catpaw"),
            ("auth.json",),
            cleanup_folders=(
                ("logs", "log"),
                (".meituan-catpaw/logs", "log"),
                (".catpaw/logs", "log"),
                (".mtsso", "cache"),
                ("AppData", "cache"),
            ),
        ),
        catalog_policy=CatalogPolicy(cache_tag="v2", entitlements=True, offer_evidence="native_models"),
        project_rule_files=("AGENTS.md", "CLAUDE.md"),
        quota=miaoshou_account.quota,
        browser_login=miaoshou_login.browser_login(),
        temp_dir_prefixes=("ms-attempt-",),
    ),
}
