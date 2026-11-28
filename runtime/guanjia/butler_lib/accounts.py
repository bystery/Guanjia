# -*- coding: utf-8 -*-
"""已授权账号池及按模型或额度组隔离的轮换账本。"""
from __future__ import annotations

import json
import math
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .dispatch_contract import QuotaDenial
from .runtime_config import data_dir
from .storage import file_lock, write_json

COOLING_HOURS = 24
CONSECUTIVE_FAILURES_TO_COOL = 2
QUOTA_STALE_HOURS = 24.0
# 观测证据参与派工拒单（preflight_account_gate）必须带 TTL——配额按小时/天
# 自恢复，"昨天耗尽"的过期观测不能把今天早上的派工全部挡在 E_QUOTA_PRECHECK
# 门外、要等人工刷新额度才放行（= 永久拒单死锁）。硬窗口（quotaScopes 的
# exhausted_until/rate_limited_until）自带恢复到期时间、有自愈语义，不需要 TTL；
# 观测证据没有到期字段，只能用观测年龄兜底（_quota_age_hours：observedAt 优先、
# 回退 checkedAt）。取 1 小时：过短会让新鲜耗尽
# 证据频繁过期放行、派工撞墙后才落硬窗口，过长则回到死锁。
QUOTA_OBSERVATION_BLOCK_TTL_HOURS = 1


class AccountAlreadyConnected(ValueError):
    pass


def _pool_path() -> Path:
    return data_dir() / "account-pools.json"


def _ledger_path() -> Path:
    return data_dir() / "account-ledger.json"


def _pool_key(backend: str) -> str:
    """账号池规范键：产品名（去 _cli 后缀），与统一队列/面板写路径同口径。"""
    return str(backend).removesuffix("_cli")


def _read_pools() -> dict:
    try:
        state = json.loads(_pool_path().read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise ValueError("账号池必须是 JSON 对象")
    # 池键归一（读侧迁移）：历史数据曾以 *_cli 形态写池（如 codex_cli），而统一
    # 队列/面板按产品名读池——产品键缺失时把别名键原地迁移为产品键（写路径随后
    # 持久化归一结果）；产品键已在则以产品键为准，别名键弃用不合并（防重复账号）。
    for key in [k for k in state if isinstance(k, str) and k.endswith("_cli")]:
        product = key.removesuffix("_cli")
        if product and product not in state:
            state[product] = state.pop(key)
    return state


def native_account_dir(backend: str, native_profile: str) -> Path:
    """隔离账号的规范根目录（单一事实源：data_dir() + backend + nativeProfile）。

    账号池里的凭据路径一律从这里派生；任何随池携带的本机绝对路径只作向后兼容
    校验，不再被写回，避免把带用户名的路径固化进 account-pools.json。"""
    return data_dir() / "native-accounts" / backend / native_profile


# 随账号池携带的凭据路径键 -> 隔离目录内的规范文件名。仅 nativeProfile 账号
# 参与规范化；缺省条目（无隔离档案）不带本机路径，原样保留供旧池读取。
_NATIVE_CREDENTIAL_FILES = (("configSrc", "product.json"), ("authSource", "auth.json"))


def _normalize_entry(backend: str, entry: dict) -> dict:
    """把隔离账号的凭据路径重定位到 data_dir() 规范根目录。

    旧版池条目可能带 ``C:\\Users\\<name>\\...`` 之类的绝对路径：读取时只取
    文件名判断角色（向后兼容校验），写入的一律是按 nativeProfile 现算的
    规范路径；无法识别角色的本机绝对路径直接剥离，杜绝默认主机回落。"""
    row = dict(entry)
    profile = row.get("nativeProfile")
    if not isinstance(profile, str) or not profile.strip():
        return row
    root = native_account_dir(backend, profile.strip())
    for key, filename in _NATIVE_CREDENTIAL_FILES:
        value = row.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        if Path(value).name == filename:
            row[key] = str(root / filename)
        else:
            row.pop(key, None)
    row.pop("seedSrc", None)  # 迁移期本机播种源不属于隔离运行态，绝不持久化
    return row


def _pool_entries(state: dict, backend: str, defaults: list | None) -> list:
    # 回填必须用调用方提供的 default_pool()；native_accounts_only 后端该方法返回
    # []（主控契约），此处绝不自行伪造 {"account": "default"} 默认主机通道。
    canonical = _pool_key(backend)
    items = state.get(canonical, defaults if defaults is not None else [])
    if not isinstance(items, list):
        raise ValueError(f"{backend} 的账号池必须是列表")
    entries = []
    names = set()
    for item in items:
        entry = {"account": item.strip()} if isinstance(item, str) else item
        name = entry.get("account") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError(f"{backend} 的账号标识无效或重复")
        if "enabled" in entry and type(entry["enabled"]) is not bool:
            raise ValueError(f"{backend} 的账号启用状态必须为布尔值")
        names.add(name)
        entries.append(_normalize_entry(canonical, dict(entry)))
    return entries


def native_pool_gate(backend: str, pool: list) -> str | None:
    """派工预检（Fail-Fast）：native_accounts_only 后端无有效隔离账号时返回
    E_ACCOUNT_AUTH_REQUIRED，空池绝不回落到可读取本机桌面凭据的默认通道。"""
    if not pool:
        from .backends import get_backend  # 晚绑定避循环导入（同 preflight_account_gate）
        if get_backend(backend).native_accounts_only:
            return "E_ACCOUNT_AUTH_REQUIRED"
    return None


def load_pool(backend: str, default_entries: list | None = None, *, include_disabled: bool = False) -> list:
    entries = _pool_entries(_read_pools(), backend, default_entries)
    return entries if include_disabled else [entry for entry in entries if entry.get("enabled") is not False]


def save_account(backend: str, defaults: list, account: str, changes: dict, *, add=False) -> None:
    path = _pool_path()
    with file_lock(path.with_suffix(".lock")):
        state = _read_pools()
        pool = _pool_entries(state, backend, defaults)
        entry = next((row for row in pool if row["account"] == account), None)
        if add:
            digest = changes.get("identityDigest")
            uid = changes.get("uid")
            if entry is not None or any((digest and row.get("identityDigest") == digest)
                                        or (uid and row.get("uid") == uid) for row in pool):
                raise AccountAlreadyConnected("该账号已在账号池中")
            pool.append(_normalize_entry(backend, {"account": account, **changes}))
        elif entry is not None:
            entry.update(changes)
        else:
            raise ValueError("账号不存在")
        state[_pool_key(backend)] = pool
        write_json(path, state)


def remove_account(backend: str, defaults: list, account: str) -> None:
    path = _pool_path()
    with file_lock(path.with_suffix(".lock")):
        state = _read_pools()
        pool = _pool_entries(state, backend, defaults)
        entry = next((row for row in pool if row["account"] == account), None)
        if not entry or entry.get("enabled") is not False:
            raise ValueError("请先停用该账号，再从账号池移除")
        state[_pool_key(backend)] = [row for row in pool if row is not entry]
        write_json(path, state)


class AccountLedgerInvalid(ValueError):
    def __init__(self):
        super().__init__(
            "E_ACCOUNT_LEDGER_INVALID：额度台账损坏或不可读（%s）。原文件保留未改动；"
            "请修复或删除该文件后，打开管家设置刷新额度重建台账" % _ledger_path())


def load_ledger() -> dict:
    try:
        raw = json.loads(_ledger_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise AccountLedgerInvalid() from exc
    raise AccountLedgerInvalid()


def save_ledger(ledger: dict) -> None:
    write_json(_ledger_path(), ledger, indent=1)


@contextmanager
def _edit_ledger():
    with file_lock(_ledger_path().with_suffix(".lock")):
        ledger = load_ledger()
        yield ledger
        save_ledger(ledger)


def _now() -> float:
    return time.time()


def _state(ledger: dict, backend: str, scope: str) -> dict:
  # 旧版整产品级失败记录无法归属到具体模型或额度组，保留但不继承进按 scope 隔离的状态。
    return ledger.setdefault("quotaScopes", {}).setdefault(backend, {}).setdefault(scope, {})


def _account_state(state: dict, name: str) -> dict:
    return state.setdefault("accounts", {}).setdefault(name, {})


def quota_scope(model: str, pool: list) -> str:
    """只有池中所有启用成员都明确配置同组时才合并，缺省按原生模型 ID。"""
    groups = set()
    for entry in pool:
        mapping = entry.get("quotaGroups")
        group = mapping.get(model) if isinstance(mapping, dict) else None
        groups.add(group if isinstance(group, str) and group.strip() else None)
    if len(groups) == 1 and (group := next(iter(groups))):
        return f"group:{group}"
    return f"model:{model}"


def _until(state: dict) -> float:
    return max(float(state.get("exhausted_until") or 0), float(state.get("rate_limited_until") or 0))


_ROTATION_LOCK = threading.Lock()
# 同分轮转游标落盘（data_dir()/rotation-cursor.json）：选号只发生在每次派工
# 新起的 runner 子进程（mcp_dispatch_runner / workflow runner），常驻 MCP
# 从不选号——进程内存游标随子进程退出蒸发，"最久未服务者优先"跨派工永不
# 生效（同池空闲连派会重复选中同一账号）。落盘 + file_lock 与
# selected-account.json 同模式；读侧文件形状不对（served 非对象等）与写失败
# 同口径降级——游标只是排序信号而非安全边界，让它炸掉派工反而制造假故障。
_ROTATION_STATE = "rotation-cursor.json"


def _read_served(backend: str) -> dict[str, int]:
    try:
        raw = json.loads((data_dir() / _ROTATION_STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    served = raw.get("served") if isinstance(raw.get("served"), dict) else {}
    pool_served = served.get(backend) if isinstance(served.get(backend), dict) else {}
    return {str(name): int(tick) for name, tick in pool_served.items()
            if isinstance(tick, int) and not isinstance(tick, bool)}


def advance_rotation(backend: str, account: str) -> None:
    """记录一次同分轮转消费：per-(backend, account) tick 落盘，available_accounts
    据此在同分账号间"最久未服务者优先"。file_lock 串行化跨进程读改写；
    threading.Lock 只管本进程内多线程（maxParallel>1）下整段读改写的原子性。
    选中同一账号的残余竞态仍靠选号后立即写 selected-account.json 收口：
    对方进程的下一次在飞扫描即可看到该占用。"""
    with _ROTATION_LOCK:
        path = data_dir() / _ROTATION_STATE
        try:
            with file_lock(path.with_suffix(".lock")):
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        raw = {}
                except (OSError, ValueError):
                    raw = {}
                ticks = raw.get("ticks") if isinstance(raw.get("ticks"), dict) else {}
                served = raw.get("served") if isinstance(raw.get("served"), dict) else {}
                pool_served = served.get(backend) if isinstance(served.get(backend), dict) else {}
                tick = ticks.get(backend) + 1 if isinstance(ticks.get(backend), int) and not isinstance(ticks.get(backend), bool) else 1
                ticks[backend] = tick
                pool_served[str(account)] = tick
                served[backend] = pool_served
                write_json(path, {"schema": "butler-rotation/1", "ticks": ticks, "served": served})
        except OSError:
            pass


def quota_risk(ledger: dict, backend: str, account: str, model: str | None, scope: str) -> float:
    """账号在本次模型 label 下的额度风险 = 1 − 匹配额度桶的最小剩余比例
    （0=额度充足，1=耗尽；升序排=额度足者靠前）。观测明确 exhausted=True
    直接记 1（即便 limits 空/模型名不匹配）；无观测/无匹配 bucket（如该
    模型无 bucket）记 0——缺证据不惩罚（与额度充足者同分，交给轮转游标）；
    观测可能陈旧（quotaStale），只作排序信号，不作硬门，更不是安全边界。"""
    quota = ledger.get("quota_observations", {}).get(backend, {}).get(account)
    if not isinstance(quota, dict) or not model or quota.get("scope") not in (None, scope):
        return 0.0
    if quota.get("exhausted") is True:
      # 观测明确耗尽即最高风险——即便 limits 为空或模型名对不上（观测可能
      # 只记了总闸）；"缺证据不惩罚"只适用于无证据，耗尽证据优先。
        return 1.0
    fractions = [float(row["remainingPercent"]) / 100.0 for row in quota.get("limits", [])
                 if isinstance(row, dict) and isinstance(row.get("label"), str)
                 and row["label"].casefold() == str(model).casefold()
                 and type(row.get("remainingPercent")) in (int, float)]
    return 1.0 - min(fractions) if fractions else 0.0


def available_accounts(pool: list, ledger: dict, backend: str, scope: str, *,
                       model: str | None = None, in_flight: dict | None = None) -> list:
    """派发均摊排序：(在飞 run 数升序, 额度风险升序, 轮转游标)。

    in_flight 为 {账号: 非终态 run 数}，由调用方按 observation.in_flight_counts
    的判定语义（order 与 selected-account.json 双源归属 + 终态/僵尸排除）
    统计后传入（本模块保持纯查询，不扫 runs 根），缺省按 0；
    额度风险见 quota_risk，无观测记 0 不惩罚；轮转游标取 advance_rotation
    记录的同分消费序（最久未服务者优先），只影响前两键同分账号的相对顺序。"""
    state = _state(ledger, backend, scope)
    now = _now()
    flight = in_flight or {}
    served = _read_served(backend)

    def rank(entry: dict) -> tuple:
        name = str(entry["account"])
        return (flight.get(name, 0), quota_risk(ledger, backend, name, model, scope),
                served.get(name, 0))

    return sorted([e for e in pool
                   if _until(_account_state(state, str(e["account"]))) <= now], key=rank)


def cooling_until(ledger: dict, backend: str, scope: str) -> float | None:
    until = float(_state(ledger, backend, scope).get("cooling_until") or 0)
    return until if until > _now() else None


def pool_cooling_until(ledger: dict, backend: str, scope: str, pool: list) -> float | None:
    until = cooling_until(ledger, backend, scope)
    if until is None:
        return None
    recorded = _state(ledger, backend, scope).get("cooling_accounts")
    if isinstance(recorded, list) and any(str(entry["account"]) not in recorded for entry in pool):
        return None
    return until


def record_success(backend: str, scope: str, account: str) -> None:
    with _edit_ledger() as ledger:
        state = _state(ledger, backend, scope)
        st = _account_state(state, account)
        st.clear()
        st["last_success"] = _now()
        state.pop("cooling_until", None)
        state.pop("cooling_accounts", None)


# 台账只认上游 summary 明确给出的两个窗口；其他取值丢弃 period 键保留整行，避免把
# 猜测出来的周期当证据回放给面板。
QUOTA_PERIODS = ("5h", "weekly")


def _limit_row(row: dict, label: str, percent, reset) -> dict:
    item = {"label": label, "remainingPercent": percent, "nextResetAt": reset}
    group = row.get("group")
    if isinstance(group, str) and 0 < len(group) <= 120:
        item["group"] = group
    if row.get("period") in QUOTA_PERIODS:
        item["period"] = row["period"]
    if row.get("notApplicable") is True:
        item["notApplicable"] = True
    return item


def record_quota_observation(backend: str, account: str, value: dict, *, scope: str | None = None) -> dict:
    statuses = ("observed", "authenticated", "authentication_required", "unsupported", "identity_unknown", "no_plan")
    status = value.get("status")
    observation = {"status": status if status in statuses else "unknown", "checkedAt": format_time(_now())}
    if value.get("reason") in ("credential_missing", "identity_mismatch", "authentication", "install",
                              "codec", "network", "timeout", "http", "response_format", "cli", "version_unknown"):
        observation["reason"] = value["reason"]
    if type(value.get("httpStatus")) is int and 100 <= value["httpStatus"] < 600:
        observation["httpStatus"] = value["httpStatus"]
    if type(value.get("proxy")) is bool:
        observation["proxy"] = value["proxy"]
    if scope:
        observation["scope"] = scope
    if type(value.get("exhausted")) is bool:
        observation["exhausted"] = value["exhausted"]
    for key in ("remainingCredits", "remainingQuota"):
        amount = value.get(key)
        if type(amount) in (int, float) and math.isfinite(amount):
            observation[key] = amount
    if isinstance(value.get("creditBuckets"), list):
        observation["creditBuckets"] = [
            {"label": row["label"], "remainingCredits": row["remainingCredits"]}
            for row in value["creditBuckets"][:20] if isinstance(row, dict)
            and isinstance(row.get("label"), str) and 0 < len(row["label"]) <= 120
            and type(row.get("remainingCredits")) in (int, float)
            and math.isfinite(row["remainingCredits"]) and row["remainingCredits"] >= 0]
    for key in ("observedAt", "nextResetAt"):
        stamp = value.get(key)
        if isinstance(stamp, str):
            try:
                observation[key] = datetime.fromisoformat(stamp.replace("Z", "+00:00")).isoformat()
            except ValueError:
                pass
    limits = value.get("limits")
    if isinstance(limits, list):
        observation["limits"] = []
        for row in limits[:100]:
            if not isinstance(row, dict):
                continue
            label, percent = row.get("label"), row.get("remainingPercent")
            if (not isinstance(label, str) or not label or len(label) > 120
                    or type(percent) not in (int, float) or not 0 <= percent <= 100):
                continue
            reset = row.get("nextResetAt")
            if isinstance(reset, str):
                try:
                    reset = datetime.fromisoformat(reset.replace("Z", "+00:00")).isoformat()
                except ValueError:
                    reset = None
            else:
                reset = None
            observation["limits"].append(_limit_row(row, label, percent, reset))
    if isinstance(value.get("plans"), list):
        observation["plans"] = [
            {"name": row["name"], "kind": row["kind"], "expiresAt": _quota_date(row.get("expiresAt")),
             "models": _quota_models(row.get("models"))}
            for row in value["plans"][:30] if isinstance(row, dict) and isinstance(row.get("name"), str)
            and 0 < len(row["name"]) <= 120 and row.get("kind") in ("daily_card", "subscription")]
    if isinstance(value.get("planBuckets"), list):
        observation["planBuckets"] = [
            {"label": row["label"], "unit": row["unit"], "remaining": row["remaining"],
             "expiresAt": _quota_date(row.get("expiresAt")), "models": _quota_models(row.get("models"))}
            for row in value["planBuckets"][:100] if isinstance(row, dict)
            and isinstance(row.get("label"), str) and 0 < len(row["label"]) <= 120
            and isinstance(row.get("unit"), str) and len(row["unit"]) <= 24 and "remaining" in row
            and (row["remaining"] is None or (type(row["remaining"]) in (int, float)
                 and math.isfinite(row["remaining"]) and row["remaining"] >= 0))]
    with _edit_ledger() as ledger:
        ledger.setdefault("quota_observations", {}).setdefault(backend, {})[account] = observation
    return observation


def _quota_date(value):
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
        except ValueError:
            pass
    return None


def _quota_models(value):
    return [model for model in value[:100] if isinstance(model, str) and 0 < len(model) <= 120] if isinstance(value, list) else []


def _retry_time(denial: QuotaDenial, now: float, window_hours: float) -> tuple:
    value = denial.retry_at
    if isinstance(value, str):
        try:
            retry_at = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            if retry_at > now:
                return retry_at, "provider"
        except (ValueError, OverflowError, OSError):
            pass
    retry_after = denial.retry_after_seconds
    if isinstance(retry_after, (int, float)) and 0 < retry_after < float("inf"):
        return now + retry_after, "provider"
    return now + window_hours * 3600, "configured_window"


def record_quota_exhausted(backend: str, scope: str, entry: dict, pool: list,
                           denial: QuotaDenial, *, model: str | None = None,
                           default_hours: float = 24) -> dict:
    """每账号在一次可复查窗口最多计入一次确定的额度拒绝。"""
    with _edit_ledger() as ledger:
        state = _state(ledger, backend, scope)
        now = _now()
        previous_cooling = state.get("cooling_until")
        if previous_cooling and float(previous_cooling) <= now:
            state.pop("cooling_until")
            state.pop("cooling_accounts", None)
            for item in state.get("accounts", {}).values():
                item["consecutive_failures"] = 0
        st = _account_state(state, str(entry["account"]))
        if denial.kind == "rate_limit":
            try:
                seconds = float(entry.get("rateLimitRetrySeconds", 60))
            except (TypeError, ValueError):
                seconds = 60
            if not 0 < seconds < float("inf"):
                seconds = 60
            until, source = _retry_time(denial, now, seconds / 3600)
            until = max(until, float(st.get("rate_limited_until") or 0))
            st.update(rate_limited_until=until, retry_source=source, last_confirmed=now)
            st["last_denial"] = {"account": str(entry["account"]), "model": model, "scope": scope,
                                 "errorCode": denial.error_code, "kind": "rate_limit",
                                 "rawError": denial.raw_error, "recordedAt": format_time(now)}
            return {"retryAt": format_time(until), "retrySource": source,
                    "kind": "rate_limit", "consecutiveFailures": int(st.get("consecutive_failures") or 0),
                    "coolingUntil": format_time(state.get("cooling_until"))}
        if float(st.get("exhausted_until") or 0) <= now:
            try:
                hours = float(entry.get("windowHours") or default_hours)
            except (TypeError, ValueError):
                hours = default_hours
            if not 0 < hours < float("inf"):
                hours = default_hours
            until, source = _retry_time(denial, now, hours)
            st.update(exhausted_until=until, retry_source=source, last_confirmed=now,
                      consecutive_failures=int(st.get("consecutive_failures") or 0) + 1)
  # last_denial 仅作留证字段，不参与冷却判定（consecutive_failures/cooling_until）。
            st["last_denial"] = {"account": str(entry["account"]), "model": model, "scope": scope,
                                 "errorCode": denial.error_code,
                                 "rawError": denial.raw_error,
                                 "recordedAt": format_time(now)}
        names = {str(e["account"]) for e in pool}
        if state.get("cooling_accounts") and names.difference(state["cooling_accounts"]):
            state.pop("cooling_until", None)
            state.pop("cooling_accounts", None)
        if (not state.get("cooling_until") and names and all(
                int(_account_state(state, name).get("consecutive_failures") or 0)
                >= CONSECUTIVE_FAILURES_TO_COOL for name in names)):
            state["cooling_until"] = now + COOLING_HOURS * 3600
            state["cooling_accounts"] = sorted(names)
        return {"retryAt": format_time(_until(st)), "retrySource": st.get("retry_source"),
                "consecutiveFailures": int(st.get("consecutive_failures") or 0),
                "coolingUntil": format_time(state.get("cooling_until"))}


def format_time(moment: float | None) -> str | None:
    return datetime.fromtimestamp(moment).astimezone().isoformat(timespec="seconds") if moment else None


def exhausted_retry_at(ledger: dict, backend: str, scope: str, pool: list) -> str | None:
    state = _state(ledger, backend, scope)
    now = _now()
    active = [_until(_account_state(state, str(e["account"]))) for e in pool]
    return format_time(min((until for until in active if until > now), default=None))


def _quota_age_hours(quota: dict, now: float) -> float | None:
    """观测年龄与面板同源取时间戳（observedAt 优先，回退 checkedAt）；
    解析不出确切时间就返回 None，不用推测值冒充观测新鲜度。"""
    stamp = quota.get("observedAt") or quota.get("checkedAt")
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.astimezone()
        epoch = moment.timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return max(0.0, (now - epoch) / 3600)


def status_summary(ledger: dict, backend: str, scope: str, pool: list) -> list:
    state = _state(ledger, backend, scope)
    now = _now()
    out = []
    for entry in pool:
        name = str(entry["account"])
        st = _account_state(state, name)
        until = _until(st)
        quota = ledger.get("quota_observations", {}).get(backend, {}).get(name)
        if quota and quota.get("scope") not in (None, scope):
            quota = None
        row = {"account": name,
                    "nickname": entry.get("nickname") or name,
                    "note": entry.get("note") or "",
                    "enabled": entry.get("enabled") is not False,
                    "source": ("desktop_snapshot" if entry.get("authSource") == "desktop_snapshot" else
                               "browser" if entry.get("nativeProfile") else "configured"),
                    "loginStatus": ("observed" if quota and quota.get("status") in ("observed", "authenticated") else
                                    "authentication_required" if quota and quota.get("status") == "authentication_required" else
                                    "browser_confirmed" if entry.get("loginConfirmed") else
                                    "previously_used" if st.get("last_success") else "unverified"),
                    "quota": quota,
                    "consecutiveFailures": int(st.get("consecutive_failures") or 0),
                    "exhaustedUntil": format_time(until) if until > now else None,
                    "rateLimitedUntil": format_time(st.get("rate_limited_until"))
                    if float(st.get("rate_limited_until") or 0) > now else None,
                    "retrySource": st.get("retry_source"),
                    "lastSuccess": format_time(st.get("last_success"))}
  # 陈旧观测自带年龄与陈旧标记供面板警示；二者不构成硬门——额度观测仅作
  # 轮换排序信号（available_accounts 的额度风险位），不是安全边界。
        age = _quota_age_hours(quota, now) if quota is not None else None
        if age is not None:
            row["quotaAgeHours"] = round(age, 1)
            row["quotaStale"] = age > QUOTA_STALE_HOURS
        out.append(row)
    return out


def preflight_account_gate(backend: str, pool: list, model: str | None = None) -> dict:
    """派发前账号级额度预检（纯读：不写台账、不发网络请求、不新增观测）。

    完全复用现有台账结构与语义：quotaScopes 各 scope 的 exhausted/rate_limited
    未到期窗口（available_accounts 的硬排除口径）+ quota_observations 的
    exhausted 观测（quota_risk 记 1.0 的同一证据）。

    跨模型误杀防护：额度按 scope（model:<原生ID> 或 group:<组>）记账，
    model:A 耗尽不代表 model:B 不可用。传 model 时（dispatch 用订单模型）只把
    **匹配 scope** 的硬窗口计入拒单；model 缺省（网页执行者/未指定模型）时无法
    归因 scope，硬窗口一律只降级为 warn 不拒单。观测证据同理：quota.scope 为
    None（总闸观测）适用任何模型；带 scope 的观测只在匹配目标 scope 时参与
    判定（与 quota_risk 的匹配口径一致）。

    - ok：无启用账号 / 无台账 / 网页执行者（reply_only 无账号级额度硬门语义）/
      无人有耗尽证据——如实说明依据；
    - blocked：全部启用账号都有**匹配 scope** 的耗尽证据（本轮派发必然无可用
      账号）——detail 带各账号状态与建议：换执行者 / 等恢复 / 打开管家设置
      刷新额度；
    - warn：部分账号有耗尽证据，或存在无法归因 scope 的硬窗口——点名并说明
      轮转会避开它们。

    返回 {"state": "ok"|"warn"|"blocked", "detail": 中文一句话,
          "accounts": [{account, exhausted, exhaustedUntil?, quotaWindowExhausted?,
                        quotaObservedExhausted, quotaObservationStale?,
                        quotaStatus?, quotaAgeHours?, quotaStale?, reason}, ...]}。
    台账损坏抛 AccountLedgerInvalid（E_ACCOUNT_LEDGER_INVALID，与 rotation 的
    load_ledger 同口径 fail-fast）；backend 未注册抛 KeyError。观测证据参与拒单
    必须带 TTL（QUOTA_OBSERVATION_BLOCK_TTL_HOURS=1）：exhausted 观测只在新鲜
    （观测年龄 ≤ TTL）时计入 exhausted，过龄观测行内如实标注"观测已过时
    （N 小时前），不参与拒单"且不计入——配额按小时/天自恢复，昨天的耗尽观测
    不能把今天的派工永久拒在门外（语义自检：昨天耗尽+今天派工 → 放行）；硬窗口
    exhaustedUntil 自带恢复时间，不受 TTL 影响。全部启用账号只剩过龄观测时
    state 回 warn（不拒单），detail 建议打开管家设置刷新额度后重派
    （部分过龄部分新鲜按新鲜判定，正常 warn/blocked）。"""
    if not pool:
        return {"state": "ok", "detail": "无启用账号，无账号级额度可预检（依据：账号池为空）",
                "accounts": []}
    from .backends import get_backend  # 晚绑定避循环导入（同 executor_policy._normalize）
    if get_backend(backend).reply_only:
        return {"state": "ok",
                "detail": "网页执行者无账号级额度硬门语义（额度观测仅作展示），预检不拦截",
                "accounts": []}
    ledger = load_ledger()  # 无台账 → {}；损坏 → AccountLedgerInvalid
    now = _now()
    scopes = ledger.get("quotaScopes", {}).get(backend, {})
    observations = ledger.get("quota_observations", {}).get(backend, {})
  # 目标 scope（跨模型误杀防护）——model 缺省时 None 表示"无法归因"，
  # 硬窗口不可断言本轮无账号，只能 warn。
    target_scope = quota_scope(model, pool) if model else None
    rows = []
    stale_rows = []
    unattributed_windows = []
    for entry in pool:
        name = str(entry["account"])
        windows = []
        for scope, state in scopes.items():
            if not isinstance(state, dict):
                continue
            until = _until(_account_state(state, name))
            if until <= now:
                continue
            if target_scope is None or scope != target_scope:
                unattributed_windows.append((name, scope, until))
                continue
            windows.append((scope, until))
        quota = observations.get(name)
        age = _quota_age_hours(quota, now) if isinstance(quota, dict) else None
        observed_exhausted = isinstance(quota, dict) and quota.get("exhausted") is True
      # 观测证据带 TTL：只在新鲜（年龄 ≤ TTL）时参与拒单。年龄解析不出
      # （时间戳缺失/损坏/旧版记录）按过龄处理——纯读预检宁可放行（派工撞墙后
      # 会落带恢复时间的硬窗口自愈），不能拿新鲜度不明的证据永久拒单。
      # scope 匹配：None=总闸观测适用任何模型；带 scope 只匹配目标 scope。
        scope_matched = (quota.get("scope") in (None, target_scope)
                         if isinstance(quota, dict) and target_scope
                         else isinstance(quota, dict) and quota.get("scope") is None)
        observed = (observed_exhausted and scope_matched
                    and age is not None and age <= QUOTA_OBSERVATION_BLOCK_TTL_HOURS)
        row = {"account": name,
               "exhausted": bool(windows or observed),
               "quotaWindowExhausted": bool(windows),
               "quotaObservedExhausted": bool(observed_exhausted)}
        if windows:
            row["exhaustedUntil"] = format_time(max(until for _, until in windows))
            row["reason"] = "额度窗口未到期（%s，预计 %s 恢复），轮转会避开该账号" % (
                "、".join(sorted(scope for scope, _ in windows)),
                format_time(max(until for _, until in windows)))
        elif observed:
            row["reason"] = "面板观测已耗尽（轮转按最高额度风险避开，刷新额度可复核）"
        elif observed_exhausted:
            row["quotaObservationStale"] = True
            row["reason"] = ("面板观测曾耗尽，但观测已过时（%s），不参与拒单（刷新额度可复核）"
                             % ("%.1f 小时前" % age if age is not None else "时间戳缺失"))
            stale_rows.append(row)
        elif name in {n for n, _, _ in unattributed_windows}:
            row["reason"] = "存在额度硬窗口，但 scope 与本轮模型不匹配或模型未指定——不参与拒单"
        else:
            row["reason"] = "无耗尽记录"
        if isinstance(quota, dict):
            if quota.get("status"):
                row["quotaStatus"] = quota["status"]
            if age is not None:
                row["quotaAgeHours"] = round(age, 1)
                row["quotaStale"] = age > QUOTA_STALE_HOURS
        rows.append(row)
    dry = [row for row in rows if row["exhausted"]]
    if not dry:
        warn_bits = []
        if unattributed_windows:
            seen = {}
            for name, scope, until in unattributed_windows:
                seen.setdefault((scope, until), []).append(name)
            detail_windows = "；".join(
                "scope=%s（%s，预计 %s 恢复）" % (scope, "、".join(names), format_time(until))
                for (scope, until), names in sorted(seen.items()))
            warn_bits.append("存在与本轮模型不匹配（或未指定模型）的额度硬窗口，不拒单但轮转"
                             "可用账号可能受限：%s" % detail_windows)
        if stale_rows:
            ages = [row["quotaAgeHours"] for row in stale_rows
                    if row.get("quotaAgeHours") is not None]
            warn_bits.append("额度耗尽观测已过时（%s，%s），建议打开管家设置"
                             "刷新额度后重派"
                             % ("、".join(row["account"] for row in stale_rows),
                                ("最长 %.1f 小时前" % max(ages)) if ages else "时间戳缺失"))
        if warn_bits:
            return {"state": "warn",
                    "detail": "可派发，但需注意：" + "；".join(warn_bits),
                    "accounts": rows}
        if not ledger:
            return {"state": "ok",
                    "detail": "尚无额度台账（文件不存在），无额度证据可预检，派发不因此受阻",
                    "accounts": rows}
        return {"state": "ok",
                "detail": "全部 %d 个启用账号均无额度耗尽记录，可正常派发" % len(rows),
                "accounts": rows}
    names = "、".join(row["account"] for row in dry)
    if len(dry) == len(rows):
        return {"state": "blocked",
                "detail": ("全部 %d 个启用账号额度均已耗尽（%s），本轮派发无可用账号——"
                           "建议换用其他已授权执行者、等待额度恢复，或打开管家设置刷新额度"
                           % (len(rows), names)),
                "accounts": rows}
    return {"state": "warn",
            "detail": ("部分账号额度已耗尽（%s），轮转会避开它们并优先其余 %d 个账号"
                       % (names, len(rows) - len(dry))),
            "accounts": rows}
