"""Device sign-in for the two WorkBuddy products, using their own account service."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from .account_login import BrowserLogin, LoginFailure, report_failure, reported_failure
from .storage import write_json
from .workbuddy_credentials import NoRedirect, claims, identity, token_from_config


def _service(region):
    if region == "cn":
        return "www.codebuddy.cn", "www.workbuddy.cn", "workbuddy"
    if region == "global":
        return "www.workbuddy.ai", "www.workbuddy.ai", "workbuddy-ai"
    raise ValueError("Unknown WorkBuddy region")


def _allowed_link(region, url):
    return url.scheme == "https" and url.netloc == _service(region)[1] and url.path == "/login"


def _request(region, path, *, query, body=None, headers=None):
    host = _service(region)[0]
    request = Request(f"https://{host}/v2/plugin/{path}?{urlencode(query)}", data=body,
                      headers={"Content-Type": "application/json", "User-Agent": "WorkBuddy/5.8.3",
                               "X-CodeBuddy-Request": "1", **(headers or {})})
    with build_opener(NoRedirect()).open(request, timeout=8) as response:
        return json.loads(response.read(1_000_000))


def _validated_session(region, state, data):
    host = _service(region)[1]
    token = data.get("accessToken")
    if (not isinstance(token, str) or not token.isascii() or not token
            or any(char.isspace() for char in token) or data.get("domain") != host):
        raise ValueError("WorkBuddy authentication response did not match the requested product")
    for attempt in range(3):
        try:
            profile = _request(region, "login/account", query={"state": state},
                               headers={"Authorization": "Bearer " + token, "X-Domain": host})
            break
        except (URLError, TimeoutError) as exc:
            if attempt == 2 or (isinstance(exc, HTTPError) and exc.code not in (408, 429) and exc.code < 500):
                raise
            time.sleep(1)
    account = profile.get("data") or {}
    uid = account.get("uid")
    if (profile.get("code") not in (0, 200) or account.get("domain") not in (None, "", host)
            or not isinstance(uid, str) or not uid.isascii() or not uid.isprintable() or not uid.strip()
            or not claims(token).get("sub") or not claims(token).get("iss")):
        raise ValueError("WorkBuddy could not confirm the account")
    return token, uid


def run(region: str, directory: Path, template: Path) -> None:
    try:
        config = json.loads(template.read_text(encoding="utf-8-sig"))
        if (config["endpoint"] != "https://" + _service(region)[1]
                or not isinstance(config["authentication"]["attributes"], dict)):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise LoginFailure("incompatible_version") from None
    try:
        initial = _request(region, "auth/state", query={"platform": _service(region)[2]}, body=b"{}")
        payload = initial["data"]
        state, link = payload["state"], payload["authUrl"]
        if (initial.get("code") not in (0, 200) or not isinstance(state, str) or not state
                or not isinstance(link, str) or not _allowed_link(region, urlsplit(link))):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise LoginFailure("link_unavailable") from None
    print(link, flush=True)
    until = time.monotonic() + 540
    while time.monotonic() < until:
        time.sleep(2)
        try:
            response = _request(region, "auth/token", query={"state": state})
        except HTTPError as exc:
            if exc.code not in (408, 429) and exc.code < 500:
                code = "authorization_denied" if exc.code in (401, 403) else "authorization_failed"
                raise LoginFailure(code) from None
            continue
        except (URLError, TimeoutError):
            continue
        if not isinstance(response, dict):
            raise LoginFailure("authorization_failed")
        if response.get("code") == 11217:
            continue
        if response.get("code") not in (0, 200) or not isinstance(response.get("data"), dict):
            raise LoginFailure("authorization_failed")
        data = response["data"]
        try:
            token, uid = _validated_session(region, state, data)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise LoginFailure("identity_unverified") from None
        auth = config["authentication"]
        auth["type"] = "custom-token"
        auth["attributes"]["token"] = token
        try:
            write_json(directory / "auth.json", {"auth": {key: data[key] for key in (
                "accessToken", "refreshToken", "domain") if key in data}, "account": {"uid": uid}})
            write_json(directory / "product.json", config)
        except OSError:
            raise LoginFailure("profile_save_failed") from None
        return
    raise LoginFailure("expired")


def _run_process(region: str, directory: Path, template: Path) -> None:
    try:
        run(region, directory, template)
    except LoginFailure as exc:
        report_failure(exc.code)
        raise SystemExit(1) from None


def browser_login(region, cli):
    def launch(directory):
        directory.chmod(0o700)
        template = Path(cli.require()).parent.parent / "product.json"
        root = str(Path(__file__).resolve().parents[1])
        entry = (
            "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
            "from butler_lib.workbuddy_login import _run_process; "
            "_run_process(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))"
        )
        return [sys.executable, "-u", "-c", entry, root, region, str(directory), str(template)], dict(os.environ)

    def confirm(directory, _output):
        source, config = directory / "auth.json", directory / "product.json"
        saved = json.loads(source.read_text(encoding="utf-8"))
        token = token_from_config(config.read_bytes())
        uid = saved["account"]["uid"]
        if token and token == saved["auth"].get("accessToken") and uid:
            return {"configSrc": str(config), "authSource": str(source), "uid": uid,
                    "identityDigest": identity(token)}
        return None

    return BrowserLogin(launch, lambda url: _allowed_link(region, url), confirm,
                        failure_message=reported_failure)
