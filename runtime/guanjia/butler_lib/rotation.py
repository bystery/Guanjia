"""Dispatch against the enabled account pool while preserving request identity."""
import os
import time
from pathlib import Path

from . import accounts, catalog, dispatch_contract as contract, executor_policy, managed_cli, observation, recipes, session_access
from .backends import REGISTRY
from .backend_runtime import redact
from .storage import file_lock, now_iso, write_json

_ACCOUNT_REFUSALS = frozenset({"E_ACCOUNT_AUTH_REQUIRED", "E_ACCOUNT_MODEL_UNAVAILABLE"})
# 选号临界区（跨进程）：读在飞→过滤硬闸→选号→写预留必须原子，锁文件放在
# runs 根而非单个 run 目录——选号竞争是全池级别的。
_SELECTION_LOCK = "account-selection.lock"
_RESERVATION_FILE = "account-reservation.json"
DEFAULT_MAX_ACCOUNT_IN_FLIGHT = 2


def _valid_in_flight_limit(value) -> int | None:
    """环境变量与持久配置共用的取值规则：0=不限、正整数=显式上限；
    bool/负数/非整数/无法解析一律 None（回落到缺省或下一优先级）。"""
    return value if type(value) is int and value >= 0 else None


def _max_account_in_flight(policy: dict) -> int:
    """单账号在飞硬上限（0=不限）：环境变量优先于执行者设置，便于不改账号池
    就全局放行/收紧；非法值回落缺省，绝不因配置笔误把派工永久卡死。"""
    raw = os.environ.get("GUANJIA_MAX_ACCOUNT_IN_FLIGHT", "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = None
        if (limit := _valid_in_flight_limit(value)) is not None:
            return limit
    # 持久配置与 env 同规则：0 必须原样透传为"不限"，不能再按 >=1 判成非法
    # 而回落到 DEFAULT_MAX_ACCOUNT_IN_FLIGHT。
    limit = _valid_in_flight_limit(policy.get("maxAccountInFlight"))
    return limit if limit is not None else DEFAULT_MAX_ACCOUNT_IN_FLIGHT


# 预留写失败的可定位回执字段与在飞统计影响说明：照实报出，不把失败伪装成成功。
_RESERVATION_WRITE_ERROR = "E_ACCOUNT_RESERVATION_WRITE"
_RESERVATION_IMPACT = ("预留是选号到 selected-account.json 落盘之间的唯一在飞凭据；"
                       "写失败后该窗口内本账号在飞数按 0 计，并发派工可能重复选中同一账号"
                       "（单账号硬闸在该窗口内可能失效），selected-account.json 落盘后由它兜底。"
                       "本次派工不因此中断，也不代表账号未被占用。")


def _reserve_account(run_dir: Path, backend: str, account: str) -> str | None:
    """写账号预留（契约字段）：dispatch 期间它是唯一在飞凭据，并发的下一次
    选号在锁内读到即让位。写失败照实返回可定位错误（不阻断派工，也不伪造
    成功），由派工回执带出，与 selected-account.json 同一降级口径。"""
    reservation = {"account": account, "backend": backend, "runId": run_dir.name,
                   "pid": os.getpid(), "at": time.time(), "selectedAt": now_iso()}
    try:
        write_json(run_dir / _RESERVATION_FILE, reservation)
    except OSError as exc:
        return "%s: %s" % (_RESERVATION_WRITE_ERROR, redact(f"{type(exc).__name__}: {exc}"))
    return None


def _release_account(run_dir: Path) -> None:
    """尝试结束即删预留（finally 调用）：残留的旧预留会占住账号水位，直到
    observation 的 600 秒新鲜窗过期——必须由写侧在每次 dispatch 收尾时清掉。"""
    try:
        (run_dir / _RESERVATION_FILE).unlink(missing_ok=True)
    except OSError:
        pass


def _self_marker(run_dir: Path, backend: str) -> str | None:
    """本 run 上一轮尝试写下的归属账号（order 优先、selected-account 兜底）。

    本次选号尚未发出任何请求，自身不算在飞；但观察侧会按这条旧标记把本 run
    计入水位（同 run 换号/换模型重试时），硬闸判定前需扣除，否则自己把自己
    挡在门外。终态证据已落盘时观察侧本就不计自身，不再扣。"""
    if (run_dir / "chain-result.json").is_file() or (run_dir / "receipt.json").is_file():
        return None
    order = managed_cli.read(run_dir / "order.json")
    if order.get("backend") not in (None, backend):
        return None
    account = order.get("account") or order.get("managedAccount")
    if not isinstance(account, str) or not account:
        account = managed_cli.read(run_dir / "selected-account.json").get("account")
    return account if isinstance(account, str) and account else None


def _model_denial_fields(policy: dict, model) -> dict:
  # 白名单拒绝（E_MODEL_NOT_ALLOWED）回执带出路：人读 error + 结构化
  # allowedModels/requestedModel，主对话无需再查设置即可改派（有效模型名）
  # 或让用户调整允许名单。只附字段，不改变 executor_policy.denies 的判定语义。
    allow = policy.get("allowedModels")
    listed = "、".join(str(m) for m in allow) if isinstance(allow, list) and allow else "未配置"
    fields = {"error": "模型 %s 不在该执行者的允许名单内（允许的模型：%s）" % (model, listed),
              "requestedModel": model}
    if isinstance(allow, list):
        fields["allowedModels"] = list(allow)
    return fields


def _in_flight(runs_root: Path, backend: str, names: list[str]) -> dict:
  # 各候选账号在 runs 根下的非终态 run 数。判定语义与 observation.account_in_flight
  # 共用同一实现 observation.in_flight_counts（双源归属：order 的 account|
  # managedAccount 或 run_dir/selected-account.json——自动均摊派工时 order 无
  # 账号字段，账号是 runner 现选的，只有选号即时落盘的标记能撑起并发下的
  # 在飞统计；终态/僵尸排除口径见该函数；limit 为成本护栏；扫不到/读不动
  # 按 0 计——查询辅助而非安全边界，不阻断派发），单次遍历同时统计全部
  # 候选账号：逐账号调用会按池大小成倍重复扫盘，真实 ~1000 run 目录下
  # 超出选号热路径预算。
    return observation.in_flight_counts(runs_root, backend, names)


def _record_selected(run_dir: Path, account: str) -> None:
  # 选号即时落盘：自动均摊派工的 order.json 没有 account 字段，receipt 要等
  # 任务结束才写——不在此刻落盘，并发派多个任务时所有账号在飞恒 0，均摊
  # 退化（0.7.6 均摊在真实并发下失效的根因）。写失败按旧口径降级、不阻断
  # 派发：标记只是在飞统计的写侧辅助而非安全边界，让它炸掉派工反而会制造
  # "崩溃 run 占住账号"的饥饿。
    path = run_dir / "selected-account.json"
    try:
        with file_lock(path.with_suffix(".lock")):
            write_json(path, {"account": account, "selectedAt": now_iso()})
    except OSError:
        pass


def run(backend: str, route: str, prompt: str, cwd: Path, run_dir: Path,
        options: dict, timeout_s: int | None = None) -> dict:
    try:
        ordered = (() if REGISTRY[route].reply_only else
                   executor_policy.ordered_models(executor_policy.read(backend))
                   if not (options.get("model") or options.get("nativeSessionId")) else ())
    except (OSError, ValueError):
        ordered = ()
    if not ordered:
        return _run_model(backend, route, prompt, cwd, run_dir, options, timeout_s)
    attempts = []
    for model in ordered:
        receipt = _run_model(backend, route, prompt, cwd, run_dir, {**options, "model": model}, timeout_s)
        attempts.append(receipt)
        if (contract.dispatch_state(receipt) != contract.NOT_SENT
                or receipt.get("error_code") not in (contract.QUOTA_EXHAUSTED, contract.MODEL_COOLING,
                                                     "E_ACCOUNT_MODEL_UNAVAILABLE")):
            break
    return {**receipt, "modelAttempts": attempts}


def _run_model(backend: str, route: str, prompt: str, cwd: Path, run_dir: Path,
               options: dict, timeout_s: int | None = None) -> dict:
    if error := session_access.denial(backend):
        return {"backend": backend, "accepted": False, "ok": False,
                "dispatchState": contract.NOT_SENT, "error_code": error}
    try:
        policy = {**executor_policy.read(backend), **session_access.account_policy(options.get("sessionScope"), backend)}
        adapter = REGISTRY[route]
        access = executor_policy.execution_access(policy, options.get("access"))
        if adapter.reply_only:
            # Previously saved web-model policies must not block the default web route.
            # Explicit unsupported requests were rejected by validate_options.
            model, effort, context = adapter.default_model, None, None
            policy_error = "E_EXECUTOR_DISABLED" if policy.get("enabled") is False else None
        else:
            model, legacy_effort = adapter.parse_model(options.get("model") or policy.get("defaultModel") or adapter.default_model)
            model = executor_policy.canonical_model(policy, model)
            preferences = executor_policy.model_options(policy, model)
          # effort/contextWindow 显式传参（含 ""/0 等非法值）一律进下方校验闸
          # 拒单（与 validate_options 入口闸及 -1 的既有拒单口径一致）；仅未传
          # （None）才落 legacy/prefs 缺省链——falsy 判断会把显式非法值无声吞掉。
            effort = options.get("effort")
            if effort is None:
                effort = legacy_effort or preferences.get("effort")
            context = options.get("contextWindow")
            if context is None:
                context = preferences.get("contextWindow")
            policy_error = executor_policy.denies(policy, model)
        if not policy_error and effort not in (None, "product_default", *adapter.managed_efforts):
            policy_error = "E_EFFORT_UNSUPPORTED"
        if not policy_error and context is not None and (not adapter.can_set_context or type(context) is not int or context <= 0):
            policy_error = "E_CONTEXT_WINDOW_UNSUPPORTED"
    except (OSError, ValueError):
        policy_error = "E_EXECUTOR_POLICY_INVALID"
    if policy_error:
        receipt = {"backend": backend, "accepted": False, "ok": False,
                   "dispatchState": contract.NOT_SENT, "error_code": policy_error}
        if policy_error == "E_MODEL_NOT_ALLOWED":
            receipt.update(_model_denial_fields(policy, model))
        return receipt

    try:
        pool = recipes.account_pool(backend)
    except (OSError, ValueError):
        return {"backend": backend, "accepted": False, "ok": False,
                "dispatchState": contract.NOT_SENT, "error_code": "E_ACCOUNT_POOL_INVALID",
                "error": "无法读取账号池，请检查本机账号配置"}
  # 账号隔离预检先于环境可用性：native_accounts_only 空池一律显式拒发，
  # 不回落 default 主机通道，也不被可用性探针的错误文案掩盖。
    if auth_error := accounts.native_pool_gate(backend, pool):
        return {"backend": backend, "accepted": False, "ok": False,
                "dispatchState": contract.NOT_SENT, "error_code": auth_error,
                "error": "未配置有效隔离账号，请先在设置面板完成网页登录后再派工"}
    availability = recipes.check_availability(route)
    if not availability.get("available"):
        return {"backend": backend, "accepted": False, "ok": False,
                "error_code": contract.BACKEND_UNAVAILABLE, "error": availability.get("reason"),
                "dispatchState": contract.NOT_SENT}
    options = {**options, "model": model, "access": access, **({"effort": effort} if effort else {}),
               **({"contextWindow": context} if context else {})}
  # managed 会话身份 pin 仅适用于 managed CLI 续聊；reply_only 网页的
  # nativeSessionId 是会话 URL（conversationId），不是账号身份，无需 managedAccount。
    managed_identity = bool(options.get("nativeSessionId")) and not adapter.reply_only
    pinned = options.get("managedAccount") if managed_identity else options.get("account")
    if managed_identity and not pinned:
        return {"backend": backend, "accepted": False, "ok": False,
                "dispatchState": contract.NOT_SENT, "error_code": "E_MANAGED_IDENTITY_UNVERIFIED"}
    preferred = policy.get("preferredAccount")
  # 均摊模式（autoRotate 缺省/true）：preferredAccount 不再置顶，整池按
  # 在飞数→额度风险→轮转游标选号；preferredAccount 只在 autoRotate=False 时生效。
    rotate = pinned is None and policy.get("autoRotate") is not False
    scope = accounts.quota_scope(model, pool)
    if pinned:
        candidates_pool = [entry for entry in pool if entry["account"] == pinned]
    elif policy.get("autoRotate") is False:
        candidates_pool = [entry for entry in pool if entry["account"] == preferred] if preferred else pool[:1]
    else:
        candidates_pool = pool
    attempts = []
    tried = set()
    reservation_error = None
    offers = catalog.account_model_offers(backend, model)
    status = {"backend": backend, "accepted": False, "ok": False,
              "dispatchState": contract.NOT_SENT, "requestedModel": model, "quotaScope": scope}
    if not candidates_pool and (pinned or (preferred and policy.get("autoRotate") is False)):
        return {**status, "error_code": "E_ACCOUNT_UNAVAILABLE", "account": pinned or preferred,
                "error": "指定账号不存在或已停用"}
    while True:
        if options.get("managedSession") and (run_dir / "cancel-request.json").is_file():
            return {**status, "dispatchState": contract.CANCELLED,
                    "error_code": "E_CANCELLED_BEFORE_SEND", "accountAttempts": attempts}
        if attempts:
            if error := session_access.denial(backend):
                return {**status, "error_code": error, "accountAttempts": attempts}
            try:
                current_policy = {**executor_policy.read(backend),
                                  **session_access.account_policy(options.get("sessionScope"), backend)}
                error = ("E_EXECUTOR_DISABLED" if current_policy.get("enabled") is False else None) if adapter.reply_only else executor_policy.denies(current_policy, model)
                active = {entry["account"]: entry for entry in recipes.account_pool(backend)}
            except (OSError, ValueError):
                return {**status, "error_code": "E_ACCOUNT_SETTINGS_INVALID", "accountAttempts": attempts}
            if error:
                receipt = {**status, "error_code": error, "accountAttempts": attempts}
                if error == "E_MODEL_NOT_ALLOWED":
                    receipt.update(_model_denial_fields(current_policy, model))
                return receipt
            candidates_pool = [active[entry["account"]] for entry in candidates_pool if entry["account"] in active]
            if current_policy.get("autoRotate") is False:
                candidates_pool = [entry for entry in candidates_pool if entry["account"] in tried]
        try:
            ledger = accounts.load_ledger()
        except accounts.AccountLedgerInvalid as exc:
            return {**status, "error_code": str(exc), "accountAttempts": attempts}
        cooling = accounts.pool_cooling_until(ledger, backend, scope, candidates_pool)
        if cooling:
            return {**status, "error_code": contract.MODEL_COOLING, "error": "模型或共享额度组冷却中",
                    "coolingUntil": accounts.format_time(cooling), "accountAttempts": attempts}
        untried = [str(entry["account"]) for entry in candidates_pool
                   if str(entry["account"]) not in tried]
        limit = _max_account_in_flight(policy)
      # 读在飞→过滤硬闸→选号→写预留必须在一个锁窗口内完成：同秒并发的两个
      # 进程若各自先读快照再落盘，会齐刷刷选中同一账号；锁内写入的预留是
      # 后续选择能看到的最新占用。锁只包选号，dispatch 在锁外执行。
        with file_lock(run_dir.parent / _SELECTION_LOCK):
            counts = (_in_flight(run_dir.parent, backend, untried)
                      if limit or len(untried) > 1 else {})
            self_account = _self_marker(run_dir, backend)
            if self_account in counts:
                counts[self_account] = max(0, counts[self_account] - 1)
            candidates = [entry for entry in accounts.available_accounts(
                              candidates_pool, ledger, backend, scope, model=model,
                              in_flight=counts if len(untried) > 1 else {})
                          if str(entry["account"]) not in tried]
            if offers:
                candidates.sort(key=lambda entry: offers.get(entry["account"], {}).get("selectable") is not True)
            blocked = ({str(entry["account"]) for entry in candidates
                        if counts.get(str(entry["account"]), 0) >= limit}
                       if limit else set())
            if blocked:
                candidates = [entry for entry in candidates
                              if str(entry["account"]) not in blocked]
            if not candidates:
                if blocked:
                    load = {name: counts.get(name, 0) for name in untried}
                    return {**status, "error_code": "E_ACCOUNT_CONCURRENCY",
                            **({"account": pinned} if pinned else {}),
                            "error": ("单账号并发已达上限（maxAccountInFlight=%d）：%s。"
                                      "请等现有任务结束后重派，或在执行者设置调大 "
                                      "maxAccountInFlight（环境变量 "
                                      "GUANJIA_MAX_ACCOUNT_IN_FLIGHT，0=不限），"
                                      "也可显式指定其他账号"
                                      % (limit, "、".join("%s 在飞 %d" % (name, load[name])
                                                          for name in sorted(load)))),
                            "accountLoad": load, "accountAttempts": attempts}
                refusal_codes = {item.get("error_code") for item in attempts}
              # 无隔离账号的 native-only 后端不用旧的 E_NO_ENABLED_ACCOUNTS 文案——
              # 统一走账号隔离拒码（_ACCOUNT_REFUSALS 已含），不暗示可回落默认主机。
                reason = (contract.QUOTA_EXHAUSTED if candidates_pool else
                          ("E_ACCOUNT_AUTH_REQUIRED" if adapter.native_accounts_only
                           else "E_NO_ENABLED_ACCOUNTS"))
                if refusal_codes and refusal_codes <= _ACCOUNT_REFUSALS:
                    reason = ("E_ACCOUNT_AUTH_REQUIRED" if "E_ACCOUNT_AUTH_REQUIRED" in refusal_codes
                              else "E_ACCOUNT_MODEL_UNAVAILABLE")
                detail = next((item.get("error") for item in reversed(attempts)
                               if item.get("error_code") == reason and item.get("error")), None)
                return {**status, "error_code": reason, **({"detail": redact(detail)} if detail else {}),
                        "error": "当前模型无可用账号" if pool else "没有启用的账号",
                        "retryAt": accounts.exhausted_retry_at(ledger, backend, scope, candidates_pool),
                        "accountAttempts": attempts}

            entry = candidates[0]
            name = str(entry["account"])
            tried.add(name)
            reservation_error = _reserve_account(run_dir, backend, name)
        try:
            if rotate:
                accounts.advance_rotation(backend, name)
            profile = recipes.execution_profile(backend, options, account=entry)
            offer = offers.get(name, {})
            if (not options.get("nativeSessionId")
                    and (offer.get("selectable") is False
                         or context and offer.get("contextWindows") and context not in offer["contextWindows"]
                         or effort not in (None, "product_default") and offer.get("efforts") and effort not in offer["efforts"])):
                attempts.append({**status, "account": name, "error_code": "E_ACCOUNT_MODEL_UNAVAILABLE",
                                 "error": offer.get("dispatchReason")})
                continue
            if offer.get("nativeId"):
                profile["model"] = offer["nativeId"]
          # 选号到此已定（pinned/粘滞/均摊三路径同汇于此）：派发前即时落盘归属，
          # 并发派工与 runner 崩溃场景下在飞统计才能认到该账号。offer 检查失败的
          # 候选未发出任何请求，不该占在飞位，故放在检查之后。预留在 dispatch
          # 期间是唯一在飞凭据，收尾统一在 finally 删除；selected-account.json
          # 保持原样（已发送后的兜底归属），不双写。
            _record_selected(run_dir, name)
            try:
                attachments = options.get("attachments")
                receipt = recipes.dispatch(route, prompt, cwd, run_dir, profile, timeout_s,
                                           **({"attachments": attachments} if attachments else {}))
            except (OSError, ValueError, TypeError) as exc:
                receipt = {"accepted": False, "error": redact(f"{type(exc).__name__}: {exc}")}
            accepted = receipt.get("accepted") is True
            state = contract.dispatch_state(receipt)
            attempts.append({**receipt, "account": name})
            if state == contract.NOT_SENT and receipt.get("error_code") in _ACCOUNT_REFUSALS:
                continue
            if denial := contract.QuotaDenial.from_receipt(receipt, include_observed=True):
                try:
                    attempts[-1]["quotaMarked"] = accounts.record_quota_exhausted(
                        backend, scope, entry, pool, denial, model=model,
                        default_hours=REGISTRY[route].quota_window_hours)
                except (OSError, ValueError, OverflowError):
                    receipt = {**receipt, "quotaLedgerError": "E_ACCOUNT_LEDGER_WRITE"}
                    if state == contract.NOT_SENT:
                        receipt["error_code"] = "E_ACCOUNT_LEDGER_WRITE"
                else:
                    if state == contract.NOT_SENT:
                        continue
            if accepted:
                try:
                    accounts.record_success(backend, scope, name)
                except (OSError, ValueError, OverflowError):
                    receipt = {**receipt, "quotaLedgerError": "E_ACCOUNT_LEDGER_WRITE"}
            effective_model, effective_effort = contract.effective_model_and_effort(receipt)
            return {**receipt, **status, "ok": accepted, "accepted": accepted,
                    "dispatchState": state, "account": name,
                    "requestedEffort": profile["effort"],
                    "effectiveModel": effective_model,
                    "effectiveEffort": effective_effort,
                    "accountAttempts": attempts,
                    **({"reservationError": reservation_error,
                        "reservationImpact": _RESERVATION_IMPACT} if reservation_error else {})}
        finally:
            _release_account(run_dir)
