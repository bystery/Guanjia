"""Coordinate browser authorization launched and verified by CLI adapters."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import SplitResult, urlsplit

from . import accounts
from .process_identity import end_process
from .runtime_config import data_dir
from .storage import file_lock, write_json

_PROFILE_FIELDS = frozenset({
    "nativeProfile", "loginConfirmed", "identityDigest", "identityName", "nickname",
    "uid", "configSrc", "authSource", "nativeProvider", "nativeModel", "nativeAuthFamily",
})
_LOGIN_ERRORS = {
    "incompatible_version": "当前版本的登录配置无法识别",
    "link_unavailable": "未能生成授权链接",
    "authorization_denied": "厂商未完成授权",
    "authorization_failed": "厂商授权回执无法取得或核验",
    "identity_unverified": "无法确认 CLI 账号身份",
    "profile_save_failed": "授权完成，CLI 账号档案保存失败",
    "pool_save_failed": "授权已核验，账号池写入失败",
    "launch_failed": "无法启动厂商登录流程",
    "expired": "授权已超时",
}
_FAILURE_PREFIX = "GUANJIA_LOGIN_ERROR="


class LoginFailure(ValueError):
    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or _LOGIN_ERRORS[code])


def report_failure(code: str) -> None:
    print(_FAILURE_PREFIX + code, flush=True)


def reported_failure(output: str) -> LoginFailure | None:
    for line in reversed(output.splitlines()):
        code = line.strip().removeprefix(_FAILURE_PREFIX)
        if line.strip().startswith(_FAILURE_PREFIX) and code in _LOGIN_ERRORS:
            return LoginFailure(code)
    return None


_T = TypeVar("_T")


def run_login_process(runner: Callable[..., None], *args: object) -> None:
    """Execute a login runner in a subprocess and emit its LoginFailure code before exiting."""
    try:
        runner(*args)
    except LoginFailure as exc:
        report_failure(exc.code)
        raise SystemExit(1) from None


def retry_transient_http(fn: Callable[[], _T], *, attempts: int = 3, delay_s: float = 0.5) -> _T:
    """Retry a short HTTP call across transient network errors, timeouts, 408/429, and 5xx."""
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    for attempt in range(attempts):
        try:
            return fn()
        except (URLError, TimeoutError) as exc:
            if attempt == attempts - 1 or (isinstance(exc, HTTPError) and exc.code not in (408, 429) and exc.code < 500):
                raise
            time.sleep(delay_s)
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class BrowserLogin:
    launch: Callable[[Path], tuple[list[str], dict]]
    accept_url: Callable[[SplitResult], bool]
    confirm: Callable[[Path, str], dict | None]
    verify_profile_on_exit: bool = False
    failure_message: Callable[[str], LoginFailure | None] | None = None
    timeout_s: int = 600

    def link_from(self, line: str) -> str | None:
        for candidate in re.findall(r"https://[^\s<>\x1b]+", line):
            try:
                parsed = urlsplit(candidate)
            except ValueError:
                continue
            if parsed.scheme == "https" and self.accept_url(parsed):
                return candidate
        return None

    def verify(self, directory: Path, output: str, exit_code: int, had_link: bool) -> dict:
        if self.verify_profile_on_exit or (exit_code == 0 and had_link):
            if entry := self.confirm(directory, output):
                if isinstance(entry, dict) and entry.get("identityDigest"):
                    return entry
        if self.failure_message and (failure := self.failure_message(output)):
            raise failure
        if exit_code == 0 and (self.verify_profile_on_exit or had_link):
            raise LoginFailure("identity_unverified")
        raise LoginFailure("authorization_failed" if had_link else "link_unavailable")


class LoginNotFound(ValueError):
    pass


def profile_directory(backend: str, reference: str) -> Path:
    if not re.fullmatch(r"[a-z][a-z0-9_]*", backend) or not re.fullmatch(r"[a-f0-9]{32}", reference):
        raise ValueError("账号配置引用无效")
    root = (data_dir() / "native-accounts").resolve()
    path = root / backend / reference
    if path.resolve() != path:
        raise ValueError("账号目录不能指向其他位置")
    return path


def _enrollment_path(reference: str) -> Path:
    return data_dir() / "login-enrollments" / (reference + ".json")


def _clean_profile(backend: str, reference: str, directory: Path) -> None:
    try:
        if directory != profile_directory(backend, reference) or not directory.is_dir():
            return
        shutil.rmtree(directory)
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).warning("Failed to clean login profile %s: %s", directory, exc)


def _kill_process(process) -> None:
    """委托 process_identity.end_process 强杀进程树，保证 .bin 句柄与子进程完整释放。"""
    try:
        end_process(process)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logging.getLogger(__name__).warning("Failed to terminate login process: %s", exc)


def _abandon_profile(backend: str, directory: Path, process) -> None:
    """取消/失败收尾唯一入口：先杀树释放 .bin 句柄，再幂等删除档案目录。"""
    _kill_process(process)
    _clean_profile(backend, directory.name, directory)


def recoverable(reference=None):
    if reference is not None and not re.fullmatch(r"[a-f0-9]{32}", reference):
        return None
    paths = [_enrollment_path(reference)] if reference else list(
        _enrollment_path("").parent.glob("*.json"))
    for path in reversed(sorted(paths)):
        if not re.fullmatch(r"[a-f0-9]{32}", path.stem):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if record["entry"]["nativeProfile"] == path.stem:
                if profile_directory(record["backend"], path.stem).is_dir():
                    return path.stem, record
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return None


@dataclass(frozen=True)
class _VerifiedEnrollment:
    defaults: list
    entry: dict
    has_custom_nick: bool
    custom_nick: str


class LoginJobs:
    def __init__(self, defaults_for=None):
        self._jobs = {}
        self._lock = threading.Lock()
        self._defaults_for = defaults_for

    def _restore(self, reference=None):
        if not self._defaults_for or not (saved := recoverable(reference)):
            return None
        reference, record = saved
        if existing := self._jobs.get(reference):
            return reference, existing
        backend, entry = record["backend"], record["entry"]
        try:
            defaults = self._defaults_for(backend)
        except (KeyError, ValueError):
            return None
        if "hasCustomNickname" in record:
            has_custom_nick = bool(record.get("hasCustomNickname"))
            custom_nick = str(record.get("customNickname") or "")
        else:
            raw_nick = entry.get("nickname")
            custom_nick = raw_nick if isinstance(raw_nick, str) else ""
            has_custom_nick = bool(custom_nick.strip())
        job = {"backend": backend, "state": "save_failed",
               "phase": "saving", "errorCode": "pool_save_failed",
               "error": "授权已核验，等待保存", "retainUntil": time.monotonic() + 600,
               "verified": _VerifiedEnrollment(defaults, entry, has_custom_nick, custom_nick)}
        if provider := record.get("provider"):
            job["provider"] = provider
        try:
            if existing_saved := self._saved_account(backend, defaults, reference):
                saved_account, reconnected = existing_saved
                job.update(state="connected", phase="complete", account=saved_account, reconnected=reconnected)
                job.pop("verified", None)
                job.pop("error", None)
                job.pop("errorCode", None)
        except (OSError, ValueError):
            pass
        self._jobs[reference] = job
        return reference, job

    def start(self, backend, login, defaults, nickname, *, provider=None):
        with self._lock:
            self._jobs = {key: value for key, value in self._jobs.items()
                          if value["state"] == "pending" or value["retainUntil"] > time.monotonic()}
            for reference, job in self._jobs.items():
                if job["state"] != "pending":
                    continue
                if job["backend"] == backend and job.get("provider") == provider:
                    return self._public(reference, job)
                raise ValueError("当前已有进行中的登录请求，请先完成或取消")
            if restored := self._restore():
                reference, job = restored
                if not job.get("acknowledged"):
                    if job["backend"] == backend and job.get("provider") in (None, provider):
                        return self._public(reference, job)
                    raise ValueError("请先完成或取消上一次授权")
            reference = uuid.uuid4().hex
            directory = profile_directory(backend, reference)
            directory.mkdir(parents=True, exist_ok=False)
            job = {"backend": backend, "directory": directory,
                   **({"provider": provider} if provider else {})}
            try:
                command, env = login.launch(directory)
                process = subprocess.Popen(command, cwd=directory, env=env,
                                           stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                                           start_new_session=(os.name != "nt"),
                                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, ValueError):
                _clean_profile(backend, reference, directory)
                failure = LoginFailure("launch_failed")
                job.update(state="failed", phase="starting", errorCode=failure.code, error=str(failure),
                           retainUntil=time.monotonic() + 600)
                self._jobs[reference] = job
                return self._public(reference, job)
            timeout_s = max(60, int(getattr(login, "timeout_s", 600)))
            job.update(state="pending", phase="starting", process=process,
                       expiresAt=int((time.time() + timeout_s) * 1000))
            self._jobs[reference] = job
        threading.Thread(target=self._watch, args=(reference, job, login, defaults, nickname, directory, timeout_s),
                         daemon=True).start()
        return self.status(reference)

    @staticmethod
    def _public(reference, job):
        value = {"id": reference, **{key: job[key] for key in (
            "backend", "provider", "state", "phase", "loginUrl", "expiresAt", "account", "reconnected", "error", "errorCode") if key in job}}
        return value

    def _watch(self, reference, job, login, defaults, nickname, directory, timeout_s=600):
        process = job["process"]
        timer = threading.Timer(timeout_s, self._abort, args=(reference, job, "expired"))
        timer.daemon = True
        timer.start()
        try:
            output = deque(maxlen=500)
            with process.stdout:
                for line in process.stdout:
                    output.append(line[:8192])
                    if candidate := login.link_from(line[:8192]):
                        with self._lock:
                            if job["state"] == "pending":
                                job.setdefault("loginUrl", candidate)
                                job["phase"] = "awaiting_authorization"
            exit_code = process.wait()
            timer.cancel()
            with self._lock:
                if job["state"] != "pending":
                    return
                had_link = bool(job.pop("loginUrl", None))
                if login.verify_profile_on_exit or exit_code == 0 and had_link:
                    job["phase"] = "verifying"
            entry = login.verify(directory, "".join(output), exit_code, had_link)
            with self._lock:
                if job["state"] != "pending":
                    return
                job["phase"] = "saving"
                entry = {key: value for key, value in entry.items() if key in _PROFILE_FIELDS}
                entry.update(nativeProfile=reference, loginConfirmed=True, nickname=nickname)
                job["verified"] = _VerifiedEnrollment(
                    defaults, entry, bool(nickname and nickname.strip()), nickname or "",
                )
                job["_saving"] = True
            self._save(reference, job)
        except LoginFailure as exc:
            self._abort(reference, job, "expired" if exc.code == "expired" else "failed", failure=exc)
        except Exception:
            logging.getLogger(__name__).exception("Login verification failed: %s", reference)
            self._abort(reference, job, "failed", failure=LoginFailure("identity_unverified"))
        finally:
            timer.cancel()
            with self._lock:
                duplicate = job["state"] == "duplicate"
            if duplicate:
                _abandon_profile(job["backend"], directory, process)

    @staticmethod
    def _saved_account(backend, defaults, reference) -> tuple[str, bool] | None:
        for row in accounts.load_pool(backend, defaults, include_disabled=True):
            if row.get("nativeProfile") == reference:
                account_id = str(row["account"])
                return account_id, account_id != reference
        return None

    def _save(self, reference, job):
        state = None
        reconnected = False
        saved_account = reference
        try:
            with self._lock:
                verified = job["verified"]
                backend = job["backend"]
                record = {key: job[key] for key in ("backend", "provider") if key in job}
            try:
                with file_lock(_enrollment_path(reference).with_suffix(".lock")):
                    write_json(
                        _enrollment_path(reference),
                        {
                            **record,
                            "entry": verified.entry,
                            "hasCustomNickname": verified.has_custom_nick,
                            "customNickname": verified.custom_nick,
                        },
                    )
                    if existing_saved := self._saved_account(backend, verified.defaults, reference):
                        saved_account, reconnected = existing_saved
                    else:
                        saved_account, reconnected = accounts.upsert_login_account(
                            backend, verified.defaults, reference, verified.entry,
                            custom_nickname=verified.custom_nick if verified.has_custom_nick else "",
                        )
            except accounts.AccountAlreadyConnected:
                state = "duplicate"
                try:
                    _enrollment_path(reference).unlink(missing_ok=True)
                except OSError:
                    logging.getLogger(__name__).exception("Duplicate enrollment cleanup failed: %s", reference)
            except (OSError, ValueError, sqlite3.Error, RuntimeError):
                logging.getLogger(__name__).exception("Login enrollment failed: %s", reference)
                state = "save_failed"
            else:
                state = "connected"
        finally:
            with self._lock:
                job.pop("_saving", None)
                if state is not None:
                    job["retainUntil"] = time.monotonic() + 600
                    job["state"] = state
                    if state == "connected":
                        job.update(phase="complete", account=saved_account, reconnected=reconnected)
                        job.pop("error", None)
                        job.pop("errorCode", None)
                    if state != "save_failed":
                        job.pop("verified", None)
                    else:
                        failure = LoginFailure("pool_save_failed")
                        job.update(state="save_failed", phase="saving", error=str(failure), errorCode=failure.code)

    def retry_save(self, reference):
        with self._lock:
            restored = self._restore(reference)
            job = self._jobs.get(reference) or (restored[1] if restored else None)
            if not job:
                raise LoginNotFound("找不到此登录请求")
            if job["state"] not in ("save_failed", "connected"):
                raise ValueError("找不到待保存的账号")
            if job["state"] == "connected" or job.get("_saving"):
                return self._public(reference, job)
            job["_saving"] = True
        self._save(reference, job)
        with self._lock:
            duplicate = job["state"] == "duplicate"
            backend = job["backend"]
        if duplicate:
            _clean_profile(backend, reference, profile_directory(backend, reference))
        with self._lock:
            return self._public(reference, job)

    def _abort(self, reference, job, state, *, failure=None):
        process = None
        directory = None
        discard_enrollment = False
        verified = None
        backend = None
        with self._lock:
            if job.get("_saving"):
                return
            current_state = job["state"]
            if current_state == "pending":
                job["state"] = state
                if failure:
                    job.update(error=str(failure), errorCode=failure.code)
                job["retainUntil"] = time.monotonic() + 600
                job.pop("loginUrl", None)
                process = job["process"]
                directory = job.get("directory")
                backend = job["backend"]
            elif current_state == "save_failed" and state == "cancelled":
                job["state"] = "cancelled"
                job["retainUntil"] = time.monotonic() + 600
                job.pop("error", None)
                job.pop("errorCode", None)
                verified = job.pop("verified", None)
                backend = job["backend"]
                discard_enrollment = True
            else:
                return
        if discard_enrollment:
            try:
                with file_lock(_enrollment_path(reference).with_suffix(".lock")):
                    _enrollment_path(reference).unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).exception("Cancelled enrollment cleanup failed: %s", reference)
            already_in_pool = False
            if verified is not None:
                try:
                    already_in_pool = self._saved_account(backend, verified.defaults, reference) is not None
                except (OSError, ValueError):
                    already_in_pool = True
            if not already_in_pool:
                _clean_profile(backend, reference, profile_directory(backend, reference))
            return
        if directory is None:
            # 非 start 建档的 job 没有目录，只收进程。
            _kill_process(process)
        else:
            _abandon_profile(backend, directory, process)

    def active(self):
        with self._lock:
            for reference, job in reversed(self._jobs.items()):
                if job["state"] == "pending" or (not job.get("acknowledged") and job["retainUntil"] > time.monotonic()):
                    return self._public(reference, job)
            if restored := self._restore():
                reference, job = restored
                if not job.get("acknowledged"):
                    return self._public(reference, job)
        return None

    def acknowledge(self, reference):
        with self._lock:
            restored = self._restore(reference)
            job = self._jobs.get(reference) or (restored[1] if restored else None)
            if not job or job["state"] == "pending":
                raise ValueError("找不到已结束的登录请求")
            if job["state"] != "save_failed":
                _enrollment_path(reference).unlink(missing_ok=True)
            job["acknowledged"] = True
        return {"acknowledged": True}

    def idle(self):
        with self._lock:
            return all(job["state"] != "pending" and job["retainUntil"] < time.monotonic()
                       for job in self._jobs.values())

    def status(self, reference, *, cancel=False):
        with self._lock:
            restored = self._restore(reference)
            job = self._jobs.get(reference) or (restored[1] if restored else None)
        if job is None:
            raise LoginNotFound("找不到此登录请求")
        if cancel:
            self._abort(reference, job, "cancelled")
        with self._lock:
            return self._public(reference, job)

    def close(self):
        with self._lock:
            items = list(self._jobs.items())
        for reference, job in items:
            if job.get("state") == "pending":
                self._abort(reference, job, "cancelled")
