"""Codex CLI backend：通过 ``codex app-server`` 与隔离 CODEX_HOME 执行派工、续聊、纠偏与取消。"""
from __future__ import annotations

import hashlib
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from . import codex_app_server, codex_login
from .account_login import BrowserLogin, profile_directory, reported_failure
from .dispatch_contract import DispatchReceipt, ExecutionProfile, derive_facts, not_sent_refusal
from .backend_runtime import Backend, CatalogPolicy, ModelDiscovery, merge_attachments
from .install_paths import InstallPath

_DEFAULT = Path.home() / ".codex" / "plugins" / ".plugin-appserver" / "codex.exe"
_LOCAL = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
# Official install dirs precede PATH so stale global binaries cannot shadow managed builds.
CODEX_EXE = InstallPath(
    "GUANJIA_CODEX_EXE", str(_DEFAULT),
    candidates=(_DEFAULT,),
    candidate_globs=((_LOCAL / "OpenAI" / "Codex" / "bin", "*/codex.exe"),
                     (Path.home() / ".codex" / ".sandbox-bin", "codex.exe")),
    commands=("codex",))
_PERMISSION = "workspace-write"
_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
_PERMISSIONS = (("full", "完全访问"), ("accept-edits", "接受编辑"))


def _home(entry: dict) -> Path | None:
    reference = entry.get("nativeProfile")
    return profile_directory("codex", reference) if reference else None


def _credential_fingerprint(home: Path) -> str:
    """probe 拿不到登录邮箱时，退回使用 auth.json 摘要作续聊凭据指纹。"""
    digest = hashlib.sha256(b"codex-auth.json")
    try:
        digest.update((home / "auth.json").read_bytes())
    except OSError:
        digest.update(b"\x00MISSING")
    return digest.hexdigest()


def _executable() -> str:
    try:
        return CODEX_EXE.require()
    except OSError as exc:
        raise FileNotFoundError(f"CODEX_EXE: {exc}") from exc


def _effort_allowed(effort: str) -> dict | None:
    """思考档闸：product_default 与实测支持档位之外拒发。"""
    if effort not in ("product_default", *_EFFORTS):
        return not_sent_refusal("E_EFFORT_UNSUPPORTED")
    return None


def _gate(entry: dict, home: Path, probe: dict | None = None) -> dict | None:
    """派工预检：本地凭据 → probe（登录态/安装态）→ 账号身份摘要比对。
    任一不过一律 not_sent 拒发，绝不静默回落宿主登录态。managed 链路已做过
    probe 时经 probe 参数复用，避免同轮重复拉起 app-server。"""
    if not codex_login.has_credentials(home):
        return not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED")
    if probe is None:
        probe = codex_app_server.probe_static(_executable(), home)
    if not probe.get("ok"):
        code = ("E_BACKEND_UNAVAILABLE" if probe.get("status") == "install_missing"
                else "E_ACCOUNT_IDENTITY_UNVERIFIED")
        return not_sent_refusal(code)
    if probe.get("status") == "authentication_required":
        return not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED")
    email = probe.get("email")
    digest = (codex_login.identity_digest(email)
              if isinstance(email, str) and email.strip() else None)
    expected = entry.get("identityDigest")
    if expected and digest != expected:
        return not_sent_refusal("E_MANAGED_ACCOUNT_CHANGED")
    return None


def _finalize(result: dict, profile: ExecutionProfile, *, fingerprint: str | None = None,
              resume: bool = False) -> DispatchReceipt:
    """写入凭据指纹、argv 留证并推导三事实；managedCredentialFingerprint 优先存邮箱身份摘要。"""
    if fingerprint is not None:
        result["managedCredentialFingerprint"] = fingerprint
    sandbox = codex_app_server.sandbox_for(profile.get("access", "accept-edits"))
    result["argv_flags"] = {"approvalPolicy": "never", "sandbox": sandbox,
                            "model": profile["model"],
                            "effort": profile.get("effort", "product_default"),
                            "reusedConversation": resume, "adapter": "codex"}
    result["facts"] = derive_facts({**result, "requestedModel": profile["model"]})
    actual = (result.get("effectiveConfig") or {}).get("permissionMode")
    if actual and actual != sandbox:
        config = result["facts"]["config"]
        config["status"] = "mismatch"
        config["detail"] += f"；权限档请求 {sandbox}，客户端回读 {actual}"
    return result


def _run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile,
         timeout_s: int | None, *, attachments=None) -> DispatchReceipt:
    prompt, attachment_error = merge_attachments(prompt, attachments)
    if attachment_error:
        return attachment_error
    home = _home(profile["accountEntry"])
    if home is None:
        return not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED")
    if error := _effort_allowed(profile.get("effort", "product_default")):
        return error
    if error := _gate(profile["accountEntry"], home):
        return error
    try:
        executable = _executable()
    except FileNotFoundError as exc:
        return not_sent_refusal("E_BACKEND_UNAVAILABLE", error=str(exc))
    result = codex_app_server.drive_turn(
        executable, home, prompt=prompt, cwd=Path(cwd), run_dir=run_dir,
        model=profile["model"],
        effort=None if profile.get("effort", "product_default") == "product_default"
        else profile.get("effort"),
        access=profile.get("access", "accept-edits"), timeout_s=timeout_s,
        cancel_file=Path(run_dir) / "cancel-request.json")
    return _finalize(result, profile)


def _managed_run(prompt: str, cwd: Path, run_dir: Path, profile: ExecutionProfile,
                 timeout_s: int | None, *, attachments=None) -> DispatchReceipt:
    """原生会话恢复（thread/resume）；每轮以稳定身份绑定核验账号：优先登录邮箱
    摘要（token 续期/凭据更新不影响），probe 拿不到邮箱才回退 auth.json 指纹；
    绑定不一致仍 fail-closed 拒绝续聊。"""
    prompt, attachment_error = merge_attachments(prompt, attachments)
    if attachment_error:
        return attachment_error
    entry = profile["accountEntry"]
    home = _home(entry)
    if home is None:
        return not_sent_refusal("E_ACCOUNT_AUTH_REQUIRED")
    effort = profile.get("effort", "product_default")
    if error := _effort_allowed(effort):
        return error
    resume = profile.get("nativeSessionId")
    try:
        executable = _executable()
    except FileNotFoundError as exc:
        return not_sent_refusal("E_BACKEND_UNAVAILABLE", error=str(exc))
    # 绑定值：probe 的登录邮箱摘要优先（与 _gate 的身份口径同源）；邮箱不可得
    # （probe 失败/未登录/未返回 email）才回退 auth.json 指纹——上一轮若记录的
    # 是邮箱摘要，两者必不等，按下方绑定不一致 fail-closed。计算绑定须先有
    # probe，故可执行文件解析随之提前到比对之前。
    probe = codex_app_server.probe_static(executable, home)
    email = probe.get("email")
    binding = (codex_login.identity_digest(email)
               if isinstance(email, str) and email.strip()
               else _credential_fingerprint(home))
    if resume and profile.get("managedCredentialFingerprint") != binding:
        return not_sent_refusal(
            "E_MANAGED_ACCOUNT_CHANGED",
            error="续聊身份绑定与本轮订单不一致（账号轮换或邮箱不可得回退指纹变化）",
            managedCredentialFingerprint=binding)
    if error := _gate(entry, home, probe=probe):
        return error
    result = codex_app_server.drive_turn(
        executable, home, prompt=prompt, cwd=Path(cwd), run_dir=run_dir,
        model=profile["model"], effort=None if effort == "product_default" else effort,
        access=profile.get("access", "accept-edits"), timeout_s=timeout_s,
        thread_id=resume, cancel_file=Path(run_dir) / "cancel-request.json")
    return _finalize(result, profile, fingerprint=binding, resume=bool(resume))


def _models(pool: list) -> ModelDiscovery:
    def discover(entry):
        home = _home(entry)
        if home is None:
            return [], {"reason": "account_auth_required",
                        "error_code": "E_ACCOUNT_AUTH_REQUIRED"}
        try:
            return codex_app_server.list_models(_executable(), home)
        except FileNotFoundError as exc:
            return [], {"reason": "install", "error": str(exc)}

    rows, diagnostics = {}, []
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(discover, pool))
    for entry, (models, error) in zip(pool, results):
        if error:
            diagnostics.append(error)
        for model in models:
            row = rows.setdefault(model["id"], {"id": model["id"], "name": model["name"],
                                                "offers": []})
            row["offers"].append({"account": entry["account"], "creditMultiplier": None,
                                  "nativeId": model["id"], "selectable": model["enabled"],
                                  "isDefault": model["isDefault"],
                                  "efforts": model["efforts"], "evidence": "native_app_server"})
    for row in rows.values():
        row["selectable"] = any(offer["selectable"] for offer in row["offers"])
    return ModelDiscovery(list(rows.values()), sum(not models for models, _ in results),
                          "codex app-server 账号目录", diagnostics)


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
        steer_supported=True,
        native_accounts_only=True,
        catalog_policy=CatalogPolicy(offer_evidence="native_app_server"),
        quota=_quota,
        browser_login=_browser_login()),
}
