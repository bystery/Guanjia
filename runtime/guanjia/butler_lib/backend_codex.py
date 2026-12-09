"""Codex CLI backend：通过 ``codex app-server`` 与隔离 CODEX_HOME 执行派工、续聊、纠偏与取消。"""
from __future__ import annotations

import hashlib
import os
import sys
from datetime import datetime
from pathlib import Path

from . import codex_app_server, codex_login
from .account_login import BrowserLogin, profile_directory, reported_failure
from .dispatch_contract import DispatchReceipt, ExecutionProfile, not_sent_refusal
from .backend_runtime import Backend, CatalogPolicy, ModelDiscovery, ProfileSpec, attach_facts, discover_models
from .install_paths import InstallPath

_DEFAULT = Path.home() / ".codex" / "plugins" / ".plugin-appserver" / "codex.exe"
_LOCAL = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
# Official install dirs precede PATH so stale global binaries cannot shadow managed builds.
CODEX_EXE = InstallPath(
    "GUANJIA_CODEX_EXE", str(_DEFAULT),
    candidates=(_DEFAULT,),
    candidate_globs=((_LOCAL / "OpenAI" / "Codex" / "bin", "*/codex.exe"),
                     (Path.home() / ".codex" / ".sandbox-bin", "codex.exe")),
    msix_product=("OpenAI.Codex", "app/resources/codex.exe"),
    version_arg="--version",
    commands=("codex",))
_PERMISSION = "workspace-write"
_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
_PERMISSIONS = (("full", "完全访问"), ("accept-edits", "接受编辑"))


def _home(entry: dict) -> Path | None:
    reference = entry.get("nativeProfile")
    return profile_directory("codex", reference) if reference else None


def _credential_fingerprint(home: Path) -> str:
    digest = hashlib.sha256(b"codex-auth.json")
    digest.update((home / "auth.json").read_bytes())
    return digest.hexdigest()


def _executable() -> str:
    try:
        return CODEX_EXE.require()
    except OSError as exc:
        raise FileNotFoundError(f"CODEX_EXE: {exc}") from exc


def _effort_allowed(effort: str) -> dict | None:
    """思考档闸：仅放行 product_default 与支持的推理档位。"""
    if effort not in ("product_default", *_EFFORTS):
        return not_sent_refusal("E_EFFORT_UNSUPPORTED")
    return None


def _finalize(result: dict, profile: ExecutionProfile, *, fingerprint: str | None = None,
              resume: bool = False) -> DispatchReceipt:
    """写入凭据指纹、argv 留证并推导三事实；managedCredentialFingerprint 优先存邮箱身份摘要。"""
    sandbox = codex_app_server.sandbox_for(profile.get("access", "accept-edits"))
    result["argv_flags"] = {"approvalPolicy": "never", "sandbox": sandbox,
                            "model": profile["model"],
                            "effort": profile.get("effort", "product_default"),
                            "reusedConversation": resume, "adapter": "codex"}
    return attach_facts(result, requested_model=profile["model"], requested_permission=sandbox,
                        credential_fingerprint=fingerprint)


def _run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile,
         timeout_s: int | None) -> DispatchReceipt:
    return _dispatch(prompt, cwd, run_dir, profile, timeout_s, managed=False)


def _managed_run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile,
                 timeout_s: int | None) -> DispatchReceipt:
    return _dispatch(prompt, cwd, run_dir, profile, timeout_s, managed=True)


def _dispatch(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile,
              timeout_s: int | None, *, managed: bool) -> DispatchReceipt:
    entry = profile["accountEntry"]
    home = _home(entry)
    if home is None or not codex_login.has_credentials(home):
        return not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED")
    effort = profile.get("effort", "product_default")
    if error := _effort_allowed(effort):
        return error
    resume = profile.get("nativeSessionId") if managed else None
    try:
        executable = _executable()
    except FileNotFoundError as exc:
        return not_sent_refusal("E_BACKEND_UNAVAILABLE", error=str(exc))
    binding = None

    def authorize(account: dict) -> dict | None:
        nonlocal binding
        email = account.get("email")
        observed = codex_login.identity_digest(email) if isinstance(email, str) and email.strip() else None
        expected = entry.get("identityDigest")
        if expected and observed != expected:
            return not_sent_refusal("E_MANAGED_ACCOUNT_CHANGED", error="Codex 登录身份与隔离账号绑定不一致")
        if managed:
            binding = observed or _credential_fingerprint(home)
            if resume and profile.get("managedCredentialFingerprint") != binding:
                return not_sent_refusal("E_MANAGED_ACCOUNT_CHANGED", error="Codex 续聊身份发生变化")
        return None

    result = codex_app_server.drive_turn(
        executable, home, prompt=prompt, cwd=Path(cwd), run_dir=run_dir,
        model=profile["model"], effort=None if effort == "product_default" else effort,
        access=profile.get("access", "accept-edits"), timeout_s=timeout_s,
        thread_id=resume,
        authorize_account=authorize)
    return _finalize(result, profile, fingerprint=binding, resume=bool(resume))


def _models(pool: list) -> ModelDiscovery:
    def discover(entry):
        home = _home(entry)
        if home is None:
            return [], True, {"reason": "account_auth_required", "error_code": "E_ACCOUNT_AUTH_REQUIRED"}
        try:
            models, diagnostic = codex_app_server.list_models(_executable(), home)
        except FileNotFoundError as exc:
            return [], True, {"reason": "install", "error": str(exc)}
        offers = [(model["id"], model["name"],
                   {"account": entry["account"], "creditMultiplier": None, "nativeId": model["id"],
                    "selectable": model["enabled"], "isDefault": model["isDefault"],
                    "efforts": model["efforts"], "evidence": "native_app_server"}) for model in models]
        return offers, not models, diagnostic

    return discover_models(pool, discover, "codex app-server 账号目录")


def _limit_rows(rate_limits: dict) -> tuple:
    """account/rateLimits/read → 台账 limits 行（primary/secondary 窗口）。
    usedPercent → remainingPercent；resetsAt(epoch s) → ISO 时间；exhausted 只认
    usage-limit 类 reachedType（rate_limit_reached 属临时限流，不是耗尽）。"""
    reached = str(rate_limits.get("rateLimitReachedType") or "")
    exhausted = "usage" in reached.casefold()
    limits = []
    for window in ("primary", "secondary"):
        row = rate_limits.get(window)
        if not isinstance(row, dict) or type(row.get("usedPercent")) not in (int, float):
            continue
        remaining = round(max(0.0, 100.0 - float(row["usedPercent"])), 2)
        reset = row.get("resetsAt")
        next_reset = None
        if type(reset) in (int, float) and reset > 0:
            try:
                next_reset = datetime.fromtimestamp(reset).astimezone().isoformat(
                    timespec="seconds")
            except (OSError, OverflowError, ValueError):
                next_reset = None
        limits.append({"label": window, "remainingPercent": remaining,
                       "nextResetAt": next_reset})
    return limits, exhausted


def _quota(entry: dict) -> dict:
    """额度探测：隔离账号 probe → 面板即时展示的观测形状（不落盘）。"""
    home = _home(entry)
    if home is None:
        return {"status": "identity_unknown", "reason": "account_auth_required",
                "error_code": "E_ACCOUNT_AUTH_REQUIRED"}
    if not codex_login.has_credentials(home):
        return {"status": "authentication_required", "reason": "credential_missing"}
    try:
        probe = codex_app_server.probe_static(_executable(), home)
    except FileNotFoundError as exc:
        return {"status": "unknown", "reason": "install", "error": str(exc)}
    if not probe.get("ok"):
        return {"status": "unknown", "reason": "cli", "error": probe.get("reason")}
    if probe.get("status") == "authentication_required":
        return {"status": "authentication_required", "reason": "requiresOpenaiAuth"}
    email = probe.get("email")
    digest = (codex_login.identity_digest(email)
              if isinstance(email, str) and email.strip() else None)
    if entry.get("identityDigest") and digest != entry.get("identityDigest"):
        return {"status": "identity_unknown", "reason": "identity_mismatch"}
    limits, exhausted = _limit_rows(probe.get("rateLimits") or {})
    return {"status": "observed", "exhausted": exhausted, "limits": limits}


def _browser_login() -> BrowserLogin:
    def launch(directory: Path):
        root = str(Path(__file__).resolve().parents[1])
        entry = ("import sys; sys.path.insert(0, sys.argv[1]); "
                 "from butler_lib.codex_login import run; run(sys.argv[2], sys.argv[3])")
        return ([sys.executable, "-u", "-c", entry, root, CODEX_EXE.require(), str(directory)],
                codex_app_server.env_for(directory))

    def confirm(directory: Path, _output: str) -> dict | None:
        try:
            probe = codex_app_server.probe_static(CODEX_EXE.value(), directory)
        except FileNotFoundError:
            return None
        email = probe.get("email")
        if probe.get("status") == "authenticated" and isinstance(email, str) and email.strip():
            return codex_login.identity_fields(email)
        return None

    return BrowserLogin(launch, codex_login.accept_url, confirm,
                        verify_profile_on_exit=True, failure_message=reported_failure)


BACKENDS = {
    "codex": Backend(
        _run, _models, (), None, _PERMISSION,
        permission_options=_PERMISSIONS,
        display_name="Codex",
        aliases=(r"codex",),
        install_paths=(CODEX_EXE,),
        stall_seconds=180,
        managed_run=_managed_run,
        managed_account_selection=True,
        managed_efforts=_EFFORTS,
        native_accounts_only=True,
        profile_spec=ProfileSpec(
            ("codex",),
            ("auth.json",),
            cleanup_folders=(("logs", "log"), ("cache", "cache"), ("plugins/cache", "plugin-cache"), ("tmp", "tmp")),
        ),
        catalog_policy=CatalogPolicy(offer_evidence="native_app_server"),
        quota=_quota,
        browser_login=_browser_login()),
}
